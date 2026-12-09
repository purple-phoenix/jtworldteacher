import argparse
import json
import os
import pty
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import align_local_track as aligner
import prepare_peak_mind_kit as kit

SCRIPTS = Path(__file__).resolve().parents[1]
SPACE_ID = "1PeakMindTest"
URL = f"https://x.com/i/spaces/{SPACE_ID}"


def probe_duration(path: Path) -> float:
    result = subprocess.run(
        ["/opt/homebrew/bin/ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True, timeout=30,
    )
    return float(result.stdout)


# Reset terminal/session signals in the child before exec so an inherited
# SIG_IGN from a background shell cannot make bash ignore its signal traps.
_PTY_LAUNCHER = (
    "import fcntl, os, signal, sys, termios\n"
    "fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
    "os.tcsetpgrp(0, os.getpgrp())\n"
    "for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM, signal.SIGQUIT):\n"
    "    signal.signal(sig, signal.SIG_DFL)\n"
    "os.execv(sys.argv[1], sys.argv[1:])\n"
)


def _pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _has_exited(proc: subprocess.Popen) -> bool:
    if proc.returncode is not None:
        return True
    try:
        info = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        return True
    return info is not None


def _in_session(pid: int, sid: int) -> bool:
    try:
        return os.getsid(pid) == sid
    except (ProcessLookupError, PermissionError, OSError):
        return False


def _session_member_pids(sid: int, *, scan_timeout: float = 1.0) -> set[int] | None:
    my_pid = os.getpid()
    try:
        my_sid = os.getsid(0)
    except OSError:
        return None
    if sid == my_sid:
        return set()
    try:
        result = subprocess.run(
            ["/bin/ps", "-axo", "pid="],
            capture_output=True, text=True, timeout=max(0.1, scan_timeout), check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    members: set[int] = set()
    for line in result.stdout.splitlines():
        raw = line.strip()
        if not raw:
            continue
        try:
            pid = int(raw)
        except ValueError:
            continue
        if pid != my_pid and _in_session(pid, sid):
            members.add(pid)
    return members


def _signal_session(sid: int, sig: signal.Signals, members: set[int] | None) -> None:
    # Re-verify session membership before each kill so an exited PID cannot be
    # signaled after reuse.
    try:
        os.killpg(sid, sig)
    except (ProcessLookupError, PermissionError):
        pass
    for pid in members or ():
        if _in_session(pid, sid):
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass


def _sentinel_closed(sentinel_r: int | None) -> bool:
    if sentinel_r is None:
        return True
    ready, _, _ = select.select([sentinel_r], [], [], 0.0)
    if not ready:
        return False
    try:
        return os.read(sentinel_r, 1) == b""
    except OSError:
        return True


def _confirm_clean_session(
    proc: subprocess.Popen,
    sid: int,
    sentinel_r: int | None,
    *,
    scan_timeout: float,
) -> tuple[bool, bool, set[int] | None, int]:
    # Require two consecutive clean scans (exited + sentinel EOF + empty ps
    # session) so a single fork-and-exit snapshot miss cannot pass cleanup even
    # when a descendant closes the inherited sentinel FD.
    clean_checks = 0
    exited = False
    sentinel_done = False
    members: set[int] | None = None
    for _ in range(2):
        members = _session_member_pids(sid, scan_timeout=scan_timeout)
        exited = _has_exited(proc)
        sentinel_done = _sentinel_closed(sentinel_r)
        if exited and sentinel_done and members == set():
            clean_checks += 1
        else:
            return exited, sentinel_done, members, 0
    return exited, sentinel_done, members, clean_checks


def _terminate_session(
    proc: subprocess.Popen,
    *,
    sentinel_r: int | None = None,
    grace_seconds: float = 1.0,
    kill_timeout: float = 2.0,
) -> None:
    if proc.returncode is not None:
        return
    sid = proc.pid
    # Keep proc unreaped until session cleanup finishes so the kernel cannot
    # reuse sid as a new PID or session ID while signaling surviving descendants
    # (including children placed in separate process groups via set -m).
    exited, sentinel_done, members, clean_checks = _confirm_clean_session(
        proc,
        sid,
        sentinel_r,
        scan_timeout=min(1.0, max(grace_seconds, kill_timeout)),
    )
    known_members: set[int] = set(members or ())

    if clean_checks < 2:
        _signal_session(sid, signal.SIGTERM, known_members)
        grace_deadline = time.monotonic() + grace_seconds
        clean_checks = 0
        while True:
            remaining = grace_deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.05 if clean_checks == 0 else 0.01, remaining))
            remaining = grace_deadline - time.monotonic()
            if remaining <= 0:
                break
            members = _session_member_pids(sid, scan_timeout=min(1.0, remaining))
            if members is not None:
                known_members.update(members)
            known_members = {pid for pid in known_members if _in_session(pid, sid)}
            exited = _has_exited(proc)
            sentinel_done = _sentinel_closed(sentinel_r)
            if exited and sentinel_done and members == set():
                clean_checks += 1
                if clean_checks >= 2:
                    break
            else:
                clean_checks = 0
                if known_members:
                    _signal_session(sid, signal.SIGTERM, known_members)

        if clean_checks < 2:
            kill_deadline = time.monotonic() + kill_timeout
            clean_checks = 0
            while True:
                if clean_checks == 0:
                    known_members = {pid for pid in known_members if _in_session(pid, sid)}
                    _signal_session(sid, signal.SIGKILL, known_members)
                remaining = kill_deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.05 if clean_checks == 0 else 0.01, remaining))
                remaining = kill_deadline - time.monotonic()
                if remaining <= 0:
                    break
                members = _session_member_pids(sid, scan_timeout=min(1.0, remaining))
                if members is not None:
                    known_members.update(members)
                known_members = {pid for pid in known_members if _in_session(pid, sid)}
                exited = _has_exited(proc)
                sentinel_done = _sentinel_closed(sentinel_r)
                if exited and sentinel_done and members == set():
                    clean_checks += 1
                    if clean_checks >= 2:
                        break
                else:
                    clean_checks = 0

    reap_error: str | None = None
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        reap_error = f"child pid {sid} did not reap within 2.0s"

    if reap_error is not None:
        raise RuntimeError(f"Session cleanup failed for pid {sid}: {reap_error}")
    if not exited:
        raise RuntimeError(f"Session cleanup failed for pid {sid}: child did not exit")
    if members is None:
        raise RuntimeError(
            f"Session cleanup could not be verified for pid {sid}: process scan failed"
        )
    if members:
        raise RuntimeError(
            f"Session cleanup left surviving processes in session {sid}: {sorted(members)}"
        )
    if not sentinel_done:
        raise RuntimeError(
            f"Session cleanup could not confirm descendant exit for pid {sid}: sentinel pipe still open"
        )
    if clean_checks < 2:
        raise RuntimeError(
            f"Session cleanup could not be verified for pid {sid}: "
            f"only {clean_checks} clean scan(s) before deadline"
        )


def _run_bounded(
    command: list[str],
    *,
    timeout: float = 60.0,
    cleanup_grace: float = 1.0,
    kill_timeout: float = 2.0,
    max_output_bytes: int = 256 * 1024,
) -> subprocess.CompletedProcess[str]:
    # Manage pipes and waiting explicitly instead of `with Popen(...)`, whose
    # __exit__ calls wait() with no timeout.
    sentinel_r, sentinel_w = os.pipe()
    proc: subprocess.Popen | None = None
    try:
        try:
            proc = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
                pass_fds=(sentinel_w,),
            )
        finally:
            os.close(sentinel_w)

        assert proc.stdout is not None and proc.stderr is not None
        stdout_fd = proc.stdout.fileno()
        stderr_fd = proc.stderr.fileno()
        streams = {stdout_fd: bytearray(), stderr_fd: bytearray()}
        open_fds = {stdout_fd, stderr_fd}
        deadline = time.monotonic() + timeout
        cleaned_up = False

        def append_capped(fd: int, chunk: bytes) -> None:
            room = max_output_bytes - len(streams[fd])
            if room > 0:
                streams[fd].extend(chunk[:room])

        try:
            while not _has_exited(proc):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(
                        command,
                        timeout,
                        output=streams[stdout_fd].decode(errors="replace"),
                        stderr=streams[stderr_fd].decode(errors="replace"),
                    )
                if open_fds:
                    ready, _, _ = select.select(list(open_fds), [], [], min(0.1, remaining))
                    for fd in ready:
                        chunk = os.read(fd, 4096)
                        if not chunk:
                            open_fds.remove(fd)
                        else:
                            append_capped(fd, chunk)
                else:
                    time.sleep(min(0.05, remaining))

            # Drain output written just before exit, bounded by both time and
            # bytes so a noisy descendant holding a pipe open cannot stall or
            # exhaust memory before session cleanup kills it.
            drain_deadline = time.monotonic() + 0.5
            drained_bytes = 0
            max_drain_bytes = min(64 * 1024, max_output_bytes)
            while open_fds and drained_bytes < max_drain_bytes:
                remaining = drain_deadline - time.monotonic()
                if remaining <= 0:
                    break
                ready, _, _ = select.select(list(open_fds), [], [], min(0.05, remaining))
                if not ready:
                    break
                for fd in ready:
                    chunk = os.read(fd, min(4096, max_drain_bytes - drained_bytes))
                    if not chunk:
                        open_fds.remove(fd)
                    else:
                        append_capped(fd, chunk)
                        drained_bytes += len(chunk)
                    if drained_bytes >= max_drain_bytes:
                        break

            cleaned_up = True
            _terminate_session(
                proc,
                sentinel_r=sentinel_r,
                grace_seconds=cleanup_grace,
                kill_timeout=kill_timeout,
            )
            return subprocess.CompletedProcess(
                command,
                proc.returncode,
                streams[stdout_fd].decode(errors="replace"),
                streams[stderr_fd].decode(errors="replace"),
            )
        finally:
            try:
                if not cleaned_up:
                    _terminate_session(
                        proc,
                        sentinel_r=sentinel_r,
                        grace_seconds=cleanup_grace,
                        kill_timeout=kill_timeout,
                    )
            finally:
                proc.stdout.close()
                proc.stderr.close()
    finally:
        os.close(sentinel_r)


def run_in_pty(
    command: list[str],
    stop,
    *,
    ready_text: str | None = None,
    start_timeout: float = 10.0,
    run_seconds: float = 0.0,
    stop_timeout: float = 15.0,
    cleanup_grace: float = 1.0,
    kill_timeout: float = 2.0,
    max_output_bytes: int = 256 * 1024,
) -> tuple[int, str]:
    # Spawn via Popen + openpty instead of pty.fork() to avoid multi-threaded
    # fork deprecation warnings during unittest discovery while keeping a real
    # controlling terminal for Ctrl-C and SIGHUP.
    master_fd, slave_fd = pty.openpty()
    try:
        sentinel_r, sentinel_w = os.pipe()
    except BaseException:
        os.close(master_fd)
        os.close(slave_fd)
        raise

    proc: subprocess.Popen | None = None
    cleaned_up = False
    output = bytearray()
    ready_bytes = ready_text.encode() if ready_text is not None else None
    ready_seen = ready_bytes is None
    ready_tail = b""
    eof = False

    def read_chunk(timeout: float) -> int:
        nonlocal eof, ready_seen, ready_tail
        if eof:
            return 0
        ready, _, _ = select.select([master_fd], [], [], max(0.0, timeout))
        if not ready:
            return 0
        try:
            chunk = os.read(master_fd, 4096)
        except OSError:
            eof = True
            return 0
        if not chunk:
            # macOS returns b"" at PTY slave EOF rather than raising EIO.
            eof = True
            return 0
        room = max_output_bytes - len(output)
        if room > 0:
            output.extend(chunk[:room])
        if not ready_seen and ready_bytes is not None:
            window = ready_tail + chunk
            if ready_bytes in window:
                ready_seen = True
                ready_tail = b""
            else:
                keep = max(0, len(ready_bytes) - 1)
                ready_tail = window[-keep:] if keep else b""
        return len(chunk)

    def drain_remaining(max_seconds: float = 0.5, max_bytes: int = 64 * 1024) -> None:
        drain_deadline = time.monotonic() + max_seconds
        drained = 0
        while not eof and drained < max_bytes:
            remaining = drain_deadline - time.monotonic()
            if remaining <= 0:
                break
            n = read_chunk(min(0.05, remaining))
            if n == 0:
                break
            drained += n

    try:
        try:
            proc = subprocess.Popen(
                [sys.executable, "-c", _PTY_LAUNCHER, *command],
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                start_new_session=True,
                close_fds=True,
                pass_fds=(sentinel_w,),
            )
        finally:
            os.close(slave_fd)
            os.close(sentinel_w)

        if ready_bytes is not None:
            start_deadline = time.monotonic() + start_timeout
            while not ready_seen:
                remaining = start_deadline - time.monotonic()
                if remaining <= 0:
                    break
                if read_chunk(min(0.1, remaining)) == 0:
                    if _has_exited(proc):
                        drain_remaining()
                        break
                    if eof:
                        time.sleep(min(0.05, remaining))
            if not ready_seen:
                text = output.decode(errors="replace")
                if _has_exited(proc):
                    cleaned_up = True
                    _terminate_session(
                        proc,
                        sentinel_r=sentinel_r,
                        grace_seconds=cleanup_grace,
                        kill_timeout=kill_timeout,
                    )
                    raise RuntimeError(
                        f"Terminal child exited with code {proc.returncode} before printing "
                        f"{ready_text!r}; output: {text!r}"
                    )
                raise TimeoutError(
                    f"Terminal child pid {proc.pid} did not print {ready_text!r} within "
                    f"{start_timeout:.1f}s; output: {text!r}"
                )

        if run_seconds > 0:
            run_deadline = time.monotonic() + run_seconds
            while True:
                remaining = run_deadline - time.monotonic()
                if remaining <= 0:
                    break
                if read_chunk(min(0.1, remaining)) == 0:
                    if _has_exited(proc):
                        drain_remaining()
                        break
                    if eof:
                        time.sleep(min(0.05, remaining))

        if not _has_exited(proc):
            stop(proc.pid, master_fd)

            stop_deadline = time.monotonic() + stop_timeout
            while not _has_exited(proc):
                remaining = stop_deadline - time.monotonic()
                if remaining <= 0:
                    break
                if read_chunk(min(0.1, remaining)) == 0 and eof:
                    time.sleep(min(0.05, remaining))

            if not _has_exited(proc):
                text = output.decode(errors="replace")
                raise TimeoutError(
                    f"Terminal child pid {proc.pid} did not exit within {stop_timeout:.1f}s "
                    f"after stop; output: {text!r}"
                )

        drain_remaining()
        cleaned_up = True
        _terminate_session(
            proc,
            sentinel_r=sentinel_r,
            grace_seconds=cleanup_grace,
            kill_timeout=kill_timeout,
        )
        return proc.returncode, output.decode(errors="replace")
    finally:
        try:
            if proc is not None and not cleaned_up:
                _terminate_session(
                    proc,
                    sentinel_r=sentinel_r,
                    grace_seconds=cleanup_grace,
                    kill_timeout=kill_timeout,
                )
        finally:
            os.close(master_fd)
            os.close(sentinel_r)


class RecorderTests(unittest.TestCase):
    def test_records_and_copies_with_a_verified_hash(self):
        # The real microphone is replaced by ffmpeg's tone generator; the
        # finalize, verify and copy path is the same one Matt's run uses.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            result = _run_bounded(
                [str(SCRIPTS / "record_local_mic.sh"), "--test-source", "sine=frequency=440:duration=3",
                 "--out-root", str(root / "local"), "--destination", str(root / "mini")],
                timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Wear headphones", result.stdout)
            self.assertIn("SHA-256 verified", result.stdout)
            saved = sorted((root / "local").glob("*/matt-*.flac"))
            copied = sorted((root / "mini").glob("*/matt-*.flac"))
            self.assertEqual(len(saved), 1)
            self.assertEqual([p.name for p in copied], [saved[0].name])
            self.assertEqual(copied[0].read_bytes(), saved[0].read_bytes())
            self.assertAlmostEqual(probe_duration(saved[0]), 3, delta=0.2)

    def run_in_terminal(self, root: Path, stop, *, stop_timeout: float = 15.0) -> tuple[int, str]:
        # A real pseudo-terminal, so Ctrl-C goes to the foreground process
        # group exactly as it does in Terminal.app.
        script = str(SCRIPTS / "record_local_mic.sh")
        return run_in_pty(
            [script, "--test-source", "sine=frequency=440:duration=60",
             "--out-root", str(root / "local"), "--destination", str(root / "mini")],
            stop,
            ready_text="Wear headphones",
            run_seconds=2.5,
            stop_timeout=stop_timeout,
        )

    def check_saved_and_copied(self, root: Path, code: int, output: str):
        self.assertEqual(code, 0, output)
        self.assertIn("SHA-256 verified", output)
        saved = sorted((root / "local").glob("*/matt-*.flac"))
        self.assertEqual(len(saved), 1, output)
        self.assertGreater(probe_duration(saved[0]), 1.5)
        copied = root / "mini" / saved[0].parent.name / saved[0].name
        self.assertEqual(copied.read_bytes(), saved[0].read_bytes())

    def test_ctrl_c_in_a_terminal_finishes_and_copies_the_recording(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            code, output = self.run_in_terminal(root, lambda _pid, fd: os.write(fd, b"\x03"))
            self.assertNotIn("Immediate exit requested", output)
            self.check_saved_and_copied(root, code, output)

    def test_closing_the_terminal_window_still_saves_the_recording(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            code, output = self.run_in_terminal(root, lambda pid, _fd: os.kill(pid, signal.SIGHUP))
            self.check_saved_and_copied(root, code, output)

    def test_terminal_harness_restores_ignored_signals_before_exec(self):
        cases = [
            (
                "SIGHUP",
                signal.SIGHUP,
                'trap "echo CAUGHT_HUP; kill \\$spid 2>/dev/null || true; wait \\$spid 2>/dev/null || true; exit 0" HUP; '
                '/bin/sleep 30 & spid=$!; echo READY; wait "$spid"',
                lambda pid, _fd: os.kill(pid, signal.SIGHUP),
                "CAUGHT_HUP",
            ),
            (
                "SIGINT",
                signal.SIGINT,
                'trap "echo CAUGHT_INT; kill \\$spid 2>/dev/null || true; wait \\$spid 2>/dev/null || true; exit 0" INT; '
                '/bin/sleep 30 & spid=$!; echo READY; wait "$spid"',
                lambda _pid, fd: os.write(fd, b"\x03"),
                "CAUGHT_INT",
            ),
        ]
        for label, sig, script, stop, expected in cases:
            with self.subTest(signal=label):
                previous = signal.signal(sig, signal.SIG_IGN)
                try:
                    code, output = run_in_pty(
                        ["/bin/bash", "-c", script],
                        stop,
                        ready_text="READY",
                        stop_timeout=5.0,
                    )
                finally:
                    signal.signal(sig, previous)
                self.assertEqual(code, 0, output)
                self.assertIn(expected, output)

    def test_terminal_harness_fails_clearly_and_cleans_up_unresponsive_child(self):
        with tempfile.TemporaryDirectory() as folder:
            pid_file = Path(folder) / "grandchild.pid"
            script = (
                'trap "" HUP TERM; '
                'set -m; '
                '/bin/sleep 60 & '
                'child_pid=$!; '
                'printf "%s\\n" "$child_pid" > "$1"; '
                'echo READY; '
                'wait "$child_pid"'
            )
            started = time.monotonic()
            with self.assertRaisesRegex(TimeoutError, r"did not exit within 0\.4s.*READY") as ctx:
                run_in_pty(
                    ["/bin/bash", "-c", script, "_", str(pid_file)],
                    lambda pid, _fd: os.kill(pid, signal.SIGHUP),
                    ready_text="READY",
                    stop_timeout=0.4,
                    cleanup_grace=0.3,
                )
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 5.0, f"bounded cleanup took too long ({elapsed:.2f}s): {ctx.exception}")
            grandchild_pid = int(pid_file.read_text().strip())
            self.assertFalse(_pid_exists(grandchild_pid), f"grandchild pid {grandchild_pid} still alive")

    def test_terminal_harness_cleans_up_separate_group_child_after_shell_exits(self):
        script = (
            'trap "" TERM; '
            'set -m; '
            '/bin/sleep 60 >/dev/null 2>&1 & '
            'child_pid=$!; '
            'printf "%s\\n" "$child_pid" > "$1"; '
            'echo READY; '
            'exit 0'
        )
        with tempfile.TemporaryDirectory() as folder:
            pty_pid_file = Path(folder) / "pty-grandchild.pid"
            stop_called = False

            def should_not_stop(_pid, _fd):
                nonlocal stop_called
                stop_called = True

            started = time.monotonic()
            code, output = run_in_pty(
                ["/bin/bash", "-c", script, "_", str(pty_pid_file)],
                should_not_stop,
                ready_text="READY",
                run_seconds=0.3,
                stop_timeout=1.0,
                cleanup_grace=0.3,
            )
            elapsed = time.monotonic() - started
            self.assertEqual(code, 0, output)
            self.assertFalse(stop_called, "stop should not run after an early-exiting child")
            self.assertLess(elapsed, 5.0, f"bounded cleanup took too long ({elapsed:.2f}s)")
            pty_grandchild = int(pty_pid_file.read_text().strip())
            self.assertFalse(_pid_exists(pty_grandchild), f"pty grandchild pid {pty_grandchild} still alive")

            bounded_pid_file = Path(folder) / "bounded-grandchild.pid"
            started = time.monotonic()
            result = _run_bounded(
                ["/bin/bash", "-c", script, "_", str(bounded_pid_file)],
                timeout=5.0,
                cleanup_grace=0.3,
            )
            elapsed = time.monotonic() - started
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertLess(elapsed, 5.0, f"bounded cleanup took too long ({elapsed:.2f}s)")
            bounded_grandchild = int(bounded_pid_file.read_text().strip())
            self.assertFalse(_pid_exists(bounded_grandchild), f"bounded grandchild pid {bounded_grandchild} still alive")

            # Also verify _run_bounded drains stdout and stderr when the child
            # writes and exits right after select() returns empty.
            real_select = select.select
            first_pipe_select = True

            def select_misses_first_write(rlist, wlist, xlist, timeout=None):
                nonlocal first_pipe_select
                if first_pipe_select and len(rlist) == 2:
                    first_pipe_select = False
                    time.sleep(0.15)
                    return [], [], []
                return real_select(rlist, wlist, xlist, timeout)

            with mock.patch.object(select, "select", side_effect=select_misses_first_write):
                drained = _run_bounded(
                    ["/bin/bash", "-c", "printf 'OUT_OK\\n'; printf 'ERR_OK\\n' >&2"],
                    timeout=5.0,
                )
            self.assertEqual(drained.returncode, 0)
            self.assertEqual(drained.stdout, "OUT_OK\n")
            self.assertEqual(drained.stderr, "ERR_OK\n")

            # Also verify a noisy separate-group descendant flooding stdout
            # after the shell exits cannot stall or exhaust memory before cleanup.
            noisy_pid_file = Path(folder) / "noisy-grandchild.pid"
            noisy_script = (
                'trap "" TERM; '
                'set -m; '
                '/usr/bin/yes & '
                'child_pid=$!; '
                'printf "%s\\n" "$child_pid" > "$1"; '
                'exit 0'
            )
            started = time.monotonic()
            noisy_result = _run_bounded(
                ["/bin/bash", "-c", noisy_script, "_", str(noisy_pid_file)],
                timeout=5.0,
                cleanup_grace=0.2,
                max_output_bytes=64 * 1024,
            )
            elapsed = time.monotonic() - started
            self.assertEqual(noisy_result.returncode, 0)
            self.assertLess(elapsed, 4.0, f"noisy descendant delayed cleanup ({elapsed:.2f}s)")
            self.assertLessEqual(len(noisy_result.stdout), 64 * 1024)
            noisy_grandchild = int(noisy_pid_file.read_text().strip())
            self.assertFalse(_pid_exists(noisy_grandchild), f"noisy grandchild pid {noisy_grandchild} still alive")

            # Also verify run_in_pty caps retained output while still detecting
            # a readiness marker emitted past the capture cap.
            pty_noisy = (
                "import sys\n"
                "sys.stdout.write('x' * (80 * 1024) + 'READY_PAST_CAP\\n')\n"
                "sys.stdout.flush()\n"
            )
            code, pty_out = run_in_pty(
                [sys.executable, "-c", pty_noisy],
                lambda _pid, _fd: None,
                ready_text="READY_PAST_CAP",
                stop_timeout=1.0,
                max_output_bytes=16 * 1024,
            )
            self.assertEqual(code, 0)
            self.assertLessEqual(len(pty_out), 16 * 1024)

    def test_terminal_harness_kills_descendant_missed_by_earlier_ps_scan(self):
        script = (
            'trap "" TERM; '
            'set -m; '
            '/bin/sleep 60 >/dev/null 2>&1 & '
            'child_pid=$!; '
            'printf "%s\\n" "$child_pid" > "$1"; '
            'echo READY; '
            'exit 0'
        )
        with tempfile.TemporaryDirectory() as folder:
            pid_file = Path(folder) / "missed-grandchild.pid"
            real_run = subprocess.run
            ps_calls = 0

            def ps_missing_grandchild_initially(cmd, *args, **kwargs):
                nonlocal ps_calls
                result = real_run(cmd, *args, **kwargs)
                if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "/bin/ps":
                    ps_calls += 1
                    # Simulate a fork-and-exit race where the replacement PID is
                    # absent from the first two ps snapshots.
                    if ps_calls <= 2 and pid_file.exists():
                        hidden = pid_file.read_text().strip()
                        filtered = "\n".join(
                            line for line in result.stdout.splitlines() if line.strip() != hidden
                        ) + "\n"
                        return subprocess.CompletedProcess(
                            result.args, result.returncode, filtered, result.stderr,
                        )
                return result

            with mock.patch.object(subprocess, "run", side_effect=ps_missing_grandchild_initially):
                code, output = run_in_pty(
                    ["/bin/bash", "-c", script, "_", str(pid_file)],
                    lambda _pid, _fd: None,
                    ready_text="READY",
                    run_seconds=0.2,
                    cleanup_grace=0.1,
                    kill_timeout=1.5,
                )
            self.assertEqual(code, 0, output)
            self.assertGreaterEqual(ps_calls, 3)
            grandchild_pid = int(pid_file.read_text().strip())
            self.assertFalse(_pid_exists(grandchild_pid), f"grandchild pid {grandchild_pid} still alive")

            # Also verify a descendant that closes the inherited sentinel FD
            # (e.g. subprocess.Popen default close_fds=True) is still caught
            # when the first ps snapshot misses it.
            closed_fd_pid_file = Path(folder) / "closed-fd-grandchild.pid"
            closed_fd_launcher = (
                "import os, pathlib, signal, subprocess, sys\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "child = subprocess.Popen(\n"
                "    ['/bin/sleep', '60'],\n"
                "    stdin=subprocess.DEVNULL,\n"
                "    stdout=subprocess.DEVNULL,\n"
                "    stderr=subprocess.DEVNULL,\n"
                "    process_group=0,\n"
                "    close_fds=True,\n"
                ")\n"
                "pathlib.Path(sys.argv[1]).write_text(f'{child.pid}\\n')\n"
                "print('READY', flush=True)\n"
            )
            closed_fd_ps_calls = 0

            def ps_missing_once(cmd, *args, **kwargs):
                nonlocal closed_fd_ps_calls
                result = real_run(cmd, *args, **kwargs)
                if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "/bin/ps":
                    closed_fd_ps_calls += 1
                    if closed_fd_ps_calls == 1 and closed_fd_pid_file.exists():
                        hidden = closed_fd_pid_file.read_text().strip()
                        filtered = "\n".join(
                            line for line in result.stdout.splitlines() if line.strip() != hidden
                        ) + "\n"
                        return subprocess.CompletedProcess(
                            result.args, result.returncode, filtered, result.stderr,
                        )
                return result

            with mock.patch.object(subprocess, "run", side_effect=ps_missing_once):
                code, output = run_in_pty(
                    [sys.executable, "-c", closed_fd_launcher, str(closed_fd_pid_file)],
                    lambda _pid, _fd: None,
                    ready_text="READY",
                    run_seconds=0.2,
                    cleanup_grace=0.1,
                    kill_timeout=1.5,
                )
            self.assertEqual(code, 0, output)
            self.assertGreaterEqual(closed_fd_ps_calls, 2)
            closed_fd_grandchild = int(closed_fd_pid_file.read_text().strip())
            self.assertFalse(
                _pid_exists(closed_fd_grandchild),
                f"closed-fd grandchild pid {closed_fd_grandchild} still alive",
            )

    def test_terminal_harness_reports_unverified_cleanup_when_process_scan_fails(self):
        script = (
            'trap "" TERM; '
            'set -m; '
            '/bin/sleep 60 >/dev/null 2>&1 & '
            'child_pid=$!; '
            'printf "%s\\n" "$child_pid" > "$1"; '
            'echo READY; '
            'exit 0'
        )
        with tempfile.TemporaryDirectory() as folder:
            pid_file = Path(folder) / "unverified-grandchild.pid"
            real_run = subprocess.run
            scan_attempts = 0

            def failing_ps(cmd, *args, **kwargs):
                nonlocal scan_attempts
                if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "/bin/ps":
                    scan_attempts += 1
                    raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 1.0))
                return real_run(cmd, *args, **kwargs)

            try:
                started = time.monotonic()
                with (
                    mock.patch.object(subprocess, "run", side_effect=failing_ps),
                    self.assertRaisesRegex(RuntimeError, "could not be verified"),
                ):
                    run_in_pty(
                        ["/bin/bash", "-c", script, "_", str(pid_file)],
                        lambda _pid, _fd: None,
                        ready_text="READY",
                        run_seconds=0.2,
                        cleanup_grace=0.15,
                        kill_timeout=0.3,
                    )
                elapsed = time.monotonic() - started
                self.assertLess(elapsed, 5.0)
                self.assertGreaterEqual(scan_attempts, 2)
            finally:
                if pid_file.exists():
                    gpid = int(pid_file.read_text().strip())
                    try:
                        os.kill(gpid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

            # When an initial scan finds a separate-group descendant and later
            # scans fail, SIGKILL must still terminate the known descendant
            # while still reporting unverified cleanup.
            later_pid_file = Path(folder) / "known-then-failing.pid"
            later_attempts = 0

            def ps_fails_after_first(cmd, *args, **kwargs):
                nonlocal later_attempts
                if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "/bin/ps":
                    later_attempts += 1
                    if later_attempts >= 2:
                        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 1.0))
                return real_run(cmd, *args, **kwargs)

            try:
                with (
                    mock.patch.object(subprocess, "run", side_effect=ps_fails_after_first),
                    self.assertRaisesRegex(RuntimeError, "could not be verified"),
                ):
                    run_in_pty(
                        ["/bin/bash", "-c", script, "_", str(later_pid_file)],
                        lambda _pid, _fd: None,
                        ready_text="READY",
                        run_seconds=0.2,
                        cleanup_grace=0.15,
                        kill_timeout=0.3,
                    )
                known_gpid = int(later_pid_file.read_text().strip())
                self.assertFalse(
                    _pid_exists(known_gpid),
                    f"previously discovered grandchild pid {known_gpid} survived failed later scans",
                )
            finally:
                if later_pid_file.exists():
                    gpid = int(later_pid_file.read_text().strip())
                    try:
                        os.kill(gpid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass


class AlignmentTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.space = self.root / "space.m4a"
        self.local = self.root / "local.flac"
        self.aligned = self.root / "aligned.flac"
        self.report = self.root / "report.json"

    def noise(self, dest, seed):
        # A changing pattern of speech-like bursts, with unique waveform at
        # each checkpoint so repetitive envelopes alone cannot pass.
        aligner.ffmpeg(
            "-v", "error", "-f", "lavfi", "-i",
            f"anoisesrc=r=48000:d=160:seed={seed}:color=pink",
            "-af", "volume='0.04+0.8*pow(abs(sin(3*t+sin(t*0.23))),4)':eval=frame",
            str(dest),
        )

    def setup_pair(self):
        self.noise(self.space, seed=7)
        aligner.ffmpeg(
            "-v", "error", "-i", str(self.space), "-af",
            "highpass=f=230,aresample=480000,asetrate=480043,aresample=48000,adelay=2371",
            str(self.local),
        )

    def test_recovers_offset_and_drift_and_preserves_mix_duration(self):
        self.setup_pair()
        result = aligner.align(self.space, self.local, self.aligned, self.report, max_offset=8)
        expected_drift = 43 / 480000
        expected_offset = -2.371 * (1 + expected_drift)
        self.assertEqual(result["verdict"], "accepted")
        self.assertAlmostEqual(result["offset_seconds"], expected_offset, delta=0.020)
        self.assertAlmostEqual(
            result["offset_seconds"] + 160 * result["drift_ppm"] / 1e6,
            expected_offset + 160 * expected_drift, delta=0.020,
        )
        self.assertAlmostEqual(result["drift_ppm"], expected_drift * 1e6, delta=20)
        self.assertAlmostEqual(
            probe_duration(self.aligned), probe_duration(self.space), delta=0.001,
        )
        output = self.root / "final.m4a"
        loudness = aligner.mix(self.space, self.aligned, self.root, output, 9.123, 145.515)
        self.assertAlmostEqual(probe_duration(output), 145.515 - 9.123, delta=0.001)
        self.assertAlmostEqual(loudness["space_lufs"], loudness["final_mix_lufs"], delta=0.5)

    def test_speech_that_was_not_on_air_is_left_out_of_the_mix(self):
        # Matt muted in the Space but talking: his mic has a loud burst at
        # 24 to 27 s of its own time that never reached the Space.
        self.setup_pair()
        with_burst = self.root / "local-with-burst.flac"
        aligner.ffmpeg(
            "-v", "error", "-i", str(self.local), "-f", "lavfi", "-i",
            "anoisesrc=r=48000:d=3:seed=5:color=brown,volume=6,adelay=24000|24000",
            "-filter_complex", "[0:a][1:a]amix=inputs=2:duration=first:normalize=0", str(with_burst),
        )
        result = aligner.align(self.space, with_burst, self.aligned, self.report, max_offset=8)
        self.assertEqual(result["verdict"], "accepted")
        output = self.root / "final.m4a"
        mixed = aligner.mix(self.space, self.aligned, self.root, output, 9.123, 145.515)
        muted = mixed["off_air_muted"]
        # On the Space timeline the burst sits near 21.6 to 24.6 s, i.e. 12.5 to 15.5 s into the cut.
        self.assertTrue(any(a <= 13.0 and b >= 15.0 for a, b in muted), muted)
        self.assertLess(sum(b - a for a, b in muted), 8, muted)
        # Matching speech elsewhere is not muted.
        work = self.root / "plain-work"
        work.mkdir()
        aligner.align(self.space, self.local, work / "plain.flac", work / "plain.json", max_offset=8)
        self.assertEqual(
            aligner.mix(self.space, work / "plain.flac", work, work / "plain.m4a", 9.123, 145.515)["off_air_muted"], [],
        )
        with self.assertRaises(aligner.AlignmentError):
            aligner.mix(self.space, work / "plain.flac", work, self.root / "again.m4a", 9.123, 145.515)

    def test_mismatched_track_refuses_without_aligned_output(self):
        self.noise(self.space, seed=7)
        self.noise(self.local, seed=99)
        with self.assertRaises(aligner.AlignmentError):
            aligner.align(self.space, self.local, self.aligned, self.report, max_offset=8)
        self.assertFalse(self.aligned.exists())
        self.assertEqual(json.loads(self.report.read_text())["verdict"], "refused")

    def test_local_review_only_finalizes_with_matching_token_and_unchanged_audio(self):
        self.setup_pair()
        out = self.root / "kits"
        checkpoints = self.root / "checkpoints"
        checkpoint = checkpoints / "2026-10-07-gated"
        manifest = {
            "schema_version": 1, "date": "2026-10-07", "slug": "gated", "title": "Gated Mix",
            "speakers": ["JT", "Matt"], "concise_description": "Short.", "spotify_description": "Longer.",
            "cut_start_seconds": 5, "cut_end_seconds": 150, "edit_rationale": "Cut at pauses.",
            "selection_evidence": ["Known show."], "ruled_out_candidates": [],
        }
        metadata = {
            "id": SPACE_ID, "uploader_id": "McCarthy_JT", "title": "The Space",
            "webpage_url": URL, "upload_date": "20261007",
        }

        def transcript(_source, prefix):
            prefix.with_suffix(".vtt").write_text("WEBVTT\n\n00:00:12.000 --> 00:00:13.000\nTest line.\n")
            return 1

        manifest_path = self.root / "manifest.json"
        manifest_path.write_text(json.dumps(manifest))
        with (
            mock.patch.object(kit, "workflow_roots", return_value=(out, checkpoints)),
            mock.patch.object(kit, "require_dependencies"),
            mock.patch.object(kit, "resolve_space", return_value=metadata),
            mock.patch.object(kit, "download_source", side_effect=lambda _url, dest: dest.write_bytes(self.space.read_bytes())),
            mock.patch.object(kit, "transcribe_source", side_effect=transcript),
            mock.patch.object(kit, "tool_version", return_value="local-fixture"),
        ):
            args = argparse.Namespace(space_url=URL, manifest=manifest_path)
            self.assertEqual(kit.prepare(args), checkpoint)
            review, token = kit.review_local(argparse.Namespace(checkpoint=checkpoint, local_track=self.local))
            self.assertFalse((out / checkpoint.name).exists())
            for name in ("space-only.wav", "improved.wav"):
                self.assertAlmostEqual(probe_duration(review / name), 75, delta=0.001)
            resume = argparse.Namespace(checkpoint=checkpoint, attest_cleanup=True, approve_local_mix="0" * 64)
            with self.assertRaisesRegex(kit.KitError, "exact A/B review token"):
                kit.resume(resume)
            resume.approve_local_mix = token
            clip = review / "improved.wav"
            original = clip.read_bytes()
            clip.write_bytes(b"modified")
            with self.assertRaisesRegex(kit.KitError, "changed since review"):
                kit.resume(resume)
            clip.write_bytes(original)
            final = kit.resume(resume)
            kit.validate_kit(final, check_dependencies=False)
            evidence = json.loads((final / "SOURCE-EVIDENCE.json").read_text())
            self.assertEqual(evidence["local_mix"]["approved_review_sha256"], token)
            self.assertEqual(evidence["local_mix"]["local_track_sha256"], kit.sha256(self.local))
            self.assertIn("00:00:07.000", (final / f"{checkpoint.name}.vtt").read_text())

            # A rerun returns the mixed kit only with its approval, never as Space-only.
            self.assertEqual(kit.resume(resume), final)
            with self.assertRaisesRegex(kit.KitError, "already uses Matt's approved clean-mic mix"):
                kit.resume(argparse.Namespace(checkpoint=checkpoint, attest_cleanup=True, approve_local_mix=None))

            # Approval evidence must be the hash of the review record it carries.
            self.assertEqual(kit.review_token({k: v for k, v in evidence["local_mix"].items()
                                               if k != "approved_review_sha256"}), token)
            evidence_path = final / "SOURCE-EVIDENCE.json"
            evidence["local_mix"]["files"]["improved.wav"] = "0" * 64
            evidence["local_mix"]["approved_review_sha256"] = "1" * 64
            evidence_path.write_text(json.dumps(evidence, indent=2) + "\n")
            sums = final / "SHA256SUMS"
            sums.write_text("".join(
                f"{kit.sha256(evidence_path)}  SOURCE-EVIDENCE.json\n" if line.endswith("  SOURCE-EVIDENCE.json") else line + "\n"
                for line in sums.read_text().splitlines()
            ))
            with self.assertRaisesRegex(kit.KitError, "Local mix evidence"):
                kit.validate_kit(final, check_dependencies=False)


if __name__ == "__main__":
    unittest.main()
