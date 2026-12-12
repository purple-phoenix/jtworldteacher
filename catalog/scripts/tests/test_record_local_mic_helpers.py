from __future__ import annotations

import contextlib
import io
import os
import pty
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
RECORDER = SCRIPTS / "record_local_mic.sh"

sys.path.insert(0, str(SCRIPTS))
import record_local_mic_supervisor as supervisor_mod

# Reset terminal signals before exec so an inherited SIG_IGN from a background
# shell cannot keep bash from handling or exiting on signals.
_SIGNAL_RESET_LAUNCHER = (
    "import os, signal, sys\n"
    "for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM, signal.SIGQUIT):\n"
    "    signal.signal(sig, signal.SIG_DFL)\n"
    "os.execv(sys.argv[1], sys.argv[1:])\n"
)

_PTY_LAUNCHER = (
    "import fcntl, os, signal, sys, termios\n"
    "fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
    "os.tcsetpgrp(0, os.getpgrp())\n"
    "for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM, signal.SIGQUIT):\n"
    "    signal.signal(sig, signal.SIG_DFL)\n"
    "os.execv(sys.argv[1], sys.argv[1:])\n"
)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _wait_until(predicate, timeout: float, step: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return bool(predicate())


def _pid_matches_token(pid: int, token: str) -> bool:
    result = subprocess.run(
        ["/bin/ps", "-o", "args=", "-p", str(pid)],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if result.returncode != 0:
        return False
    return token in result.stdout


def _live_group_members_matching_token(pgid: int, token: str) -> list[int]:
    result = subprocess.run(
        ["/bin/ps", "-o", "pid=,args=", "-g", str(pgid)],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if result.returncode != 0:
        return []
    matched: list[int] = []
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0].isdigit() and token in parts[1]:
            matched.append(int(parts[0]))
    return matched


def _live_pids_matching_token(token: str) -> list[int]:
    result = subprocess.run(
        ["/bin/ps", "-ax", "-o", "pid=,args="],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if result.returncode != 0:
        return []
    me = os.getpid()
    matched: list[int] = []
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            pid = int(parts[0])
            if pid != me and token in parts[1]:
                matched.append(pid)
    return matched


def _cleanup_owned_processes(
    pids: list[int],
    token: str,
    timeout: float = 3.0,
) -> list[int]:
    """Repeatedly scan and kill owned processes matching token until none remain."""
    deadline = time.monotonic() + timeout
    while True:
        still_owned: set[int] = set(_live_pids_matching_token(token))
        for pid in pids:
            if _pid_matches_token(pid, token):
                still_owned.add(pid)
            for member in _live_group_members_matching_token(pid, token):
                still_owned.add(member)
        if not still_owned:
            return []
        for pid in still_owned:
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        if time.monotonic() >= deadline:
            return sorted(still_owned)
        time.sleep(0.02)


def _parse_pid_info(path: Path) -> dict[str, int] | None:
    if not path.exists():
        return None
    text = path.read_text().strip()
    if not text:
        return None
    info: dict[str, int] = {}
    for line in text.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        if not value.strip().isdigit():
            return None
        info[key.strip()] = int(value.strip())
    if "done" not in info:
        return None
    return info


def _collect_tracked_pids(
    info_paths: list[Path],
    recorder_pid: int | None,
) -> list[int]:
    pids: list[int] = []
    seen: set[int] = set()
    for path in info_paths:
        info = _parse_pid_info(path)
        if info is None:
            continue
        for key in ("pid", "child", "ppid"):
            value = info.get(key)
            if value is None:
                continue
            if key == "ppid" and recorder_pid is not None and value == recorder_pid:
                continue
            if value not in seen:
                seen.add(value)
                pids.append(value)
    return pids


def _write_fake_helper(
    path: Path,
    info_path: Path,
    token: str,
    *,
    ignore_term: bool = False,
    spawn_grandchild: bool = False,
) -> None:
    # Embed the per-test temporary directory token in the long-lived process
    # command line so teardown can verify ownership before signaling any PID.
    sleeper = f'"{sys.executable}" -c "import time; time.sleep(60)" "{token}"'
    lines = ["#!/bin/bash", "set -eu"]
    if ignore_term:
        lines.append("trap '' TERM")
    lines.append(f'info_tmp="{info_path}.tmp"')
    if spawn_grandchild:
        lines.extend([
            f"{sleeper} &",
            "child_pid=$!",
            'printf "pid=%s\\nppid=%s\\nchild=%s\\ndone=1\\n" "$$" "$PPID" "$child_pid" > "$info_tmp"',
            f'mv "$info_tmp" "{info_path}"',
            'wait "$child_pid"',
        ])
    else:
        lines.extend([
            'printf "pid=%s\\nppid=%s\\ndone=1\\n" "$$" "$PPID" > "$info_tmp"',
            f'mv "$info_tmp" "{info_path}"',
            f"exec {sleeper}",
        ])
    path.write_text("\n".join(lines) + "\n")
    path.chmod(0o755)


class RecorderHelperCleanupTests(unittest.TestCase):
    def _run_unexpected_stop_case(
        self,
        *,
        kill_action,
        ignore_term: bool = False,
        spawn_grandchild: bool = False,
        python_override: str | None = None,
        abort_grace: str | None = None,
        extra_env: dict[str, str] | None = None,
        expected_returncode: int | None = None,
        require_exited_before_return: bool = False,
        exit_timeout: float = 5.0,
    ) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            token = str(root)
            local_root = root / "local"
            dest_root = root / "dest"
            prior_local = local_root / "2026-01-01" / "matt-0900.flac"
            prior_dest = dest_root / "2026-01-01" / "matt-0900.flac"
            prior_local.parent.mkdir(parents=True)
            prior_dest.parent.mkdir(parents=True)
            prior_bytes = b"prior-recording-sentinel-data"
            prior_local.write_bytes(prior_bytes)
            prior_dest.write_bytes(prior_bytes)

            fake_ffmpeg = root / "fake_ffmpeg.sh"
            fake_caffeinate = root / "fake_caffeinate.sh"
            ff_info_path = root / "ffmpeg.info"
            caf_info_path = root / "caffeinate.info"
            _write_fake_helper(
                fake_ffmpeg,
                ff_info_path,
                token,
                ignore_term=ignore_term,
                spawn_grandchild=spawn_grandchild,
            )
            _write_fake_helper(
                fake_caffeinate,
                caf_info_path,
                token,
                ignore_term=ignore_term,
                spawn_grandchild=spawn_grandchild,
            )

            decoy = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
            recorder_proc: subprocess.Popen | None = None
            tracked_pids: list[int] = []

            try:
                env = os.environ.copy()
                env["RECORD_LOCAL_MIC_FFMPEG"] = str(fake_ffmpeg)
                env["RECORD_LOCAL_MIC_CAFFEINATE"] = str(fake_caffeinate)
                env["RECORD_LOCAL_MIC_PYTHON"] = (
                    python_override if python_override is not None else sys.executable
                )
                if abort_grace is not None:
                    env["RECORD_LOCAL_MIC_ABORT_GRACE"] = abort_grace
                if extra_env:
                    env.update(extra_env)

                recorder_proc = subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        _SIGNAL_RESET_LAUNCHER,
                        str(RECORDER),
                        "--test-source",
                        "sine=frequency=440:duration=60",
                        "--out-root",
                        str(local_root),
                        "--destination",
                        str(dest_root),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                    close_fds=True,
                    env=env,
                )

                started = _wait_until(
                    lambda: (
                        _parse_pid_info(ff_info_path) is not None
                        and _parse_pid_info(caf_info_path) is not None
                    )
                    or recorder_proc.poll() is not None,
                    timeout=5.0,
                )
                self.assertTrue(started, "Fake helpers did not report startup within timeout")
                if recorder_proc.poll() is not None:
                    out, err = recorder_proc.communicate(timeout=2.0)
                    self.fail(
                        f"Recorder exited early ({recorder_proc.returncode}): "
                        f"stdout={out!r} stderr={err!r}"
                    )

                ff_info = _parse_pid_info(ff_info_path)
                caf_info = _parse_pid_info(caf_info_path)
                self.assertIsNotNone(ff_info)
                self.assertIsNotNone(caf_info)
                assert ff_info is not None and caf_info is not None

                tracked_pids = _collect_tracked_pids(
                    [ff_info_path, caf_info_path], recorder_proc.pid
                )
                self.assertTrue(_pid_alive(ff_info["pid"]))
                self.assertTrue(_pid_alive(caf_info["pid"]))
                self.assertIsNone(decoy.poll())

                kill_action(recorder_proc)
                rc = recorder_proc.wait(timeout=5.0)
                if expected_returncode is not None:
                    self.assertEqual(rc, expected_returncode)

                def owned_processes_exited() -> bool:
                    for pid in tracked_pids:
                        if _pid_alive(pid) or _group_alive(pid):
                            return False
                    return True

                if require_exited_before_return:
                    cleaned_up = owned_processes_exited()
                else:
                    cleaned_up = _wait_until(owned_processes_exited, timeout=exit_timeout)
                still_running = [
                    pid for pid in tracked_pids if _pid_alive(pid) or _group_alive(pid)
                ]
                self.assertTrue(
                    cleaned_up,
                    f"Owned recorder helper processes remained alive after unexpected stop: {still_running}",
                )

                # Unrelated process and prior recordings must remain untouched.
                self.assertIsNone(decoy.poll(), "Unrelated decoy process was stopped")
                self.assertTrue(_pid_alive(decoy.pid), "Unrelated decoy process is no longer alive")
                self.assertEqual(prior_local.read_bytes(), prior_bytes)
                self.assertEqual(prior_dest.read_bytes(), prior_bytes)
                self.assertEqual(sorted(dest_root.glob("*/*.flac")), [prior_dest])
                self.assertEqual(sorted(local_root.glob("*/*.flac")), [prior_local])
            finally:
                active_exc = sys.exc_info()[1]
                teardown_errors: list[str] = []
                if recorder_proc is not None:
                    if recorder_proc.poll() is None:
                        try:
                            os.killpg(recorder_proc.pid, signal.SIGKILL)
                        except (ProcessLookupError, PermissionError):
                            pass
                        try:
                            recorder_proc.wait(timeout=3.0)
                        except subprocess.TimeoutExpired:
                            teardown_errors.append(f"recorder pid {recorder_proc.pid} did not exit")
                    if recorder_proc.stdout is not None:
                        recorder_proc.stdout.close()
                    if recorder_proc.stderr is not None:
                        recorder_proc.stderr.close()

                # Re-read info files in case only one helper reported before failure.
                for pid in _collect_tracked_pids(
                    [ff_info_path, caf_info_path],
                    recorder_proc.pid if recorder_proc is not None else None,
                ):
                    if pid not in tracked_pids:
                        tracked_pids.append(pid)

                remaining = _cleanup_owned_processes(tracked_pids, token, timeout=3.0)
                if remaining:
                    teardown_errors.append(f"owned test helpers did not exit: {remaining}")

                if decoy.poll() is None:
                    try:
                        os.killpg(decoy.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                try:
                    decoy.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    teardown_errors.append(f"decoy pid {decoy.pid} did not exit")

                if teardown_errors and active_exc is None:
                    self.fail("Teardown failed: " + "; ".join(teardown_errors))

    def test_unexpected_killpg_stops_owned_helpers_and_preserves_unrelated_state(self):
        self._run_unexpected_stop_case(
            kill_action=lambda proc: os.killpg(proc.pid, signal.SIGKILL),
        )

    def test_unexpected_sigkill_escalates_for_term_ignoring_helpers_and_grandchildren(self):
        self._run_unexpected_stop_case(
            kill_action=lambda proc: os.kill(proc.pid, signal.SIGKILL),
            ignore_term=True,
            spawn_grandchild=True,
            abort_grace="0.3",
            exit_timeout=5.0,
        )

    def test_forced_sigkill_leaves_no_fifo_and_preserves_partial_audio(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            token = str(root)
            local_root = root / "local"
            dest_root = root / "dest"
            ff_info_path = root / "ffmpeg.info"
            caf_info_path = root / "caffeinate.info"
            fake_ffmpeg = root / "fake_ffmpeg.py"
            fake_caffeinate = root / "fake_caffeinate.sh"
            partial_bytes = b"partial-flac-audio-before-sigkill"

            fake_ffmpeg.write_text(
                f"#!{sys.executable}\n"
                "import os, sys, time\n"
                "from pathlib import Path\n"
                f"info_path = Path({str(ff_info_path)!r})\n"
                "out_path = Path(sys.argv[-1])\n"
                f"out_path.write_bytes({partial_bytes!r})\n"
                "tmp = info_path.with_suffix('.tmp')\n"
                "tmp.write_text(f'pid={os.getpid()}\\nppid={os.getppid()}\\ndone=1\\n')\n"
                "tmp.replace(info_path)\n"
                "time.sleep(60)\n"
            )
            fake_ffmpeg.chmod(0o755)
            _write_fake_helper(fake_caffeinate, caf_info_path, token)

            recorder_proc: subprocess.Popen | None = None
            tracked_pids: list[int] = []
            try:
                env = os.environ.copy()
                env["RECORD_LOCAL_MIC_FFMPEG"] = str(fake_ffmpeg)
                env["RECORD_LOCAL_MIC_CAFFEINATE"] = str(fake_caffeinate)
                env["RECORD_LOCAL_MIC_PYTHON"] = sys.executable

                recorder_proc = subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        _SIGNAL_RESET_LAUNCHER,
                        str(RECORDER),
                        "--test-source",
                        "sine=frequency=440:duration=60",
                        "--out-root",
                        str(local_root),
                        "--destination",
                        str(dest_root),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                    close_fds=True,
                    env=env,
                )

                started = _wait_until(
                    lambda: (
                        _parse_pid_info(ff_info_path) is not None
                        and _parse_pid_info(caf_info_path) is not None
                    )
                    or recorder_proc.poll() is not None,
                    timeout=5.0,
                )
                self.assertTrue(started, "Fake helpers did not report startup within timeout")
                if recorder_proc.poll() is not None:
                    out, err = recorder_proc.communicate(timeout=2.0)
                    self.fail(
                        f"Recorder exited early ({recorder_proc.returncode}): "
                        f"stdout={out!r} stderr={err!r}"
                    )

                tracked_pids = _collect_tracked_pids(
                    [ff_info_path, caf_info_path], recorder_proc.pid
                )
                scratch_dirs = sorted(local_root.glob("*/.recording.*"))
                self.assertEqual(len(scratch_dirs), 1)
                scratch = scratch_dirs[0]
                partial_path = scratch / "recording.flac"
                ctl_path = scratch / "ctl"
                self.assertEqual(partial_path.read_bytes(), partial_bytes)
                # No FIFO exists in the recording directory even while recording is active.
                self.assertEqual(
                    [p for p in local_root.rglob("*") if stat.S_ISFIFO(p.lstat().st_mode)],
                    [],
                )
                self.assertEqual(sorted(scratch.iterdir()), [partial_path])

                os.kill(recorder_proc.pid, signal.SIGKILL)
                rc = recorder_proc.wait(timeout=5.0)
                self.assertEqual(rc, -signal.SIGKILL)

                cleaned_up = _wait_until(
                    lambda: all(
                        not _pid_alive(pid) and not _group_alive(pid)
                        for pid in tracked_pids
                    ),
                    timeout=5.0,
                )
                self.assertTrue(
                    cleaned_up,
                    "Owned recorder helper processes remained alive after SIGKILL",
                )

                self.assertFalse(
                    os.path.lexists(ctl_path),
                    f"Control FIFO remained in recording directory after SIGKILL: {ctl_path}",
                )
                remaining_entries = sorted(scratch.iterdir())
                self.assertEqual(remaining_entries, [partial_path])
                for entry in remaining_entries:
                    self.assertFalse(stat.S_ISFIFO(entry.lstat().st_mode))
                self.assertEqual(partial_path.read_bytes(), partial_bytes)
                self.assertEqual(sorted(local_root.glob("*/*.flac")), [])
                self.assertEqual(sorted(dest_root.glob("*/*.flac")), [])
                if Path("/usr/bin/shasum").exists():
                    digest_run = subprocess.run(
                        ["/usr/bin/shasum", "-a", "256", *[str(p) for p in remaining_entries]],
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                    self.assertEqual(digest_run.returncode, 0, digest_run.stderr)
            finally:
                active_exc = sys.exc_info()[1]
                teardown_errors: list[str] = []
                if recorder_proc is not None:
                    if recorder_proc.poll() is None:
                        try:
                            os.killpg(recorder_proc.pid, signal.SIGKILL)
                        except (ProcessLookupError, PermissionError):
                            pass
                        try:
                            recorder_proc.wait(timeout=3.0)
                        except subprocess.TimeoutExpired:
                            teardown_errors.append(
                                f"recorder pid {recorder_proc.pid} did not exit"
                            )
                    if recorder_proc.stdout is not None:
                        recorder_proc.stdout.close()
                    if recorder_proc.stderr is not None:
                        recorder_proc.stderr.close()

                for pid in _collect_tracked_pids(
                    [ff_info_path, caf_info_path],
                    recorder_proc.pid if recorder_proc is not None else None,
                ):
                    if pid not in tracked_pids:
                        tracked_pids.append(pid)

                remaining = _cleanup_owned_processes(tracked_pids, token, timeout=3.0)
                if remaining:
                    teardown_errors.append(f"owned test helpers did not exit: {remaining}")

                if teardown_errors and active_exc is None:
                    self.fail("Teardown failed: " + "; ".join(teardown_errors))

    def test_startup_sigkill_leaves_no_fifo_in_recording_dir_and_shasum_never_hangs(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            token = str(root)
            local_root = root / "local"
            dest_root = root / "dest"
            startup_ready = root / "startup.ready"
            release_file = root / "release"
            ff_started = root / "ffmpeg.started"
            caf_started = root / "caffeinate.started"

            fake_ffmpeg = root / "fake_ffmpeg.sh"
            fake_ffmpeg.write_text(
                f"#!/bin/bash\nprintf 'started\\n' > {str(ff_started)!r}\nsleep 60\n"
            )
            fake_ffmpeg.chmod(0o755)

            fake_caffeinate = root / "fake_caffeinate.sh"
            fake_caffeinate.write_text(
                f"#!/bin/bash\nprintf 'started\\n' > {str(caf_started)!r}\nsleep 60\n"
            )
            fake_caffeinate.chmod(0o755)

            python_wrapper = root / "python_wrapper.sh"
            python_wrapper.write_text(
                "#!/bin/bash\n"
                "set -eu\n"
                'if [[ "${1:-}" != *record_local_mic_supervisor.py ]]; then\n'
                f'    exec "{sys.executable}" "$@"\n'
                "fi\n"
                f'tmp="{startup_ready}.tmp"\n'
                'printf "pid=%s\\nppid=%s\\ndone=1\\n" "$$" "$PPID" > "$tmp"\n'
                f'mv "$tmp" "{startup_ready}"\n'
                "deadline=$((SECONDS + 10))\n"
                f'while [[ ! -e "{release_file}" && "$SECONDS" -lt "$deadline" ]]; do\n'
                "    sleep 0.02\n"
                "done\n"
                f'exec "{sys.executable}" "$@"\n'
            )
            python_wrapper.chmod(0o755)

            recorder_proc: subprocess.Popen | None = None
            tracked_pids: list[int] = []
            try:
                env = os.environ.copy()
                env["RECORD_LOCAL_MIC_FFMPEG"] = str(fake_ffmpeg)
                env["RECORD_LOCAL_MIC_CAFFEINATE"] = str(fake_caffeinate)
                env["RECORD_LOCAL_MIC_PYTHON"] = str(python_wrapper)

                recorder_proc = subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        _SIGNAL_RESET_LAUNCHER,
                        str(RECORDER),
                        "--test-source",
                        "sine=frequency=440:duration=60",
                        "--out-root",
                        str(local_root),
                        "--destination",
                        str(dest_root),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                    close_fds=True,
                    env=env,
                )

                reached_launch = _wait_until(
                    lambda: _parse_pid_info(startup_ready) is not None
                    or recorder_proc.poll() is not None,
                    timeout=5.0,
                )
                self.assertTrue(
                    reached_launch,
                    "Recorder did not reach supervisor launch within timeout",
                )
                if recorder_proc.poll() is not None:
                    out, err = recorder_proc.communicate(timeout=2.0)
                    self.fail(
                        f"Recorder exited before supervisor launch ({recorder_proc.returncode}): "
                        f"stdout={out!r} stderr={err!r}"
                    )

                wrapper_info = _parse_pid_info(startup_ready)
                self.assertIsNotNone(wrapper_info)
                assert wrapper_info is not None
                tracked_pids = [wrapper_info["pid"]]

                # Kill the shell before the supervisor Python code starts executing.
                os.kill(recorder_proc.pid, signal.SIGKILL)
                rc = recorder_proc.wait(timeout=5.0)
                self.assertEqual(rc, -signal.SIGKILL)

                scratch_dirs = sorted(local_root.glob("*/.recording.*"))
                self.assertEqual(len(scratch_dirs), 1)
                scratch = scratch_dirs[0]

                # Even before the supervisor runs, no FIFO may exist anywhere in the recording tree.
                fifos = [
                    p
                    for p in local_root.rglob("*")
                    if stat.S_ISFIFO(p.lstat().st_mode)
                ]
                self.assertEqual(
                    fifos,
                    [],
                    f"FIFO found in recording directory after startup SIGKILL: {fifos}",
                )

                entries = sorted(scratch.iterdir())
                if Path("/usr/bin/shasum").exists() and entries:
                    digest_run = subprocess.run(
                        ["/usr/bin/shasum", "-a", "256", *[str(p) for p in entries]],
                        capture_output=True,
                        text=True,
                        timeout=3,
                    )
                    self.assertEqual(digest_run.returncode, 0, digest_run.stderr)

                # Release the wrapper so the supervisor starts against the already-dead parent.
                release_file.write_text("go\n")
                self.assertTrue(
                    _wait_until(
                        lambda: not _pid_alive(wrapper_info["pid"])
                        and not _group_alive(wrapper_info["pid"]),
                        timeout=5.0,
                    ),
                    "Supervisor did not exit after parent died during startup",
                )
                self.assertFalse(ff_started.exists(), "ffmpeg started after parent died")
                self.assertFalse(caf_started.exists(), "caffeinate started after parent died")

                post_fifos = [
                    p
                    for p in local_root.rglob("*")
                    if stat.S_ISFIFO(p.lstat().st_mode)
                ]
                self.assertEqual(post_fifos, [])
                self.assertEqual(sorted(scratch.iterdir()), [])
                # Verify shasum over all entries in scratch (with a regular file) does not hang.
                probe = scratch / "probe.flac"
                probe.write_bytes(b"probe")
                if Path("/usr/bin/shasum").exists():
                    digest_run = subprocess.run(
                        [
                            "/usr/bin/shasum",
                            "-a",
                            "256",
                            *[str(p) for p in sorted(scratch.iterdir())],
                        ],
                        capture_output=True,
                        text=True,
                        timeout=3,
                    )
                    self.assertEqual(digest_run.returncode, 0, digest_run.stderr)
            finally:
                active_exc = sys.exc_info()[1]
                teardown_errors: list[str] = []
                if not release_file.exists():
                    release_file.write_text("cleanup\n")
                if recorder_proc is not None:
                    if recorder_proc.poll() is None:
                        try:
                            os.killpg(recorder_proc.pid, signal.SIGKILL)
                        except (ProcessLookupError, PermissionError):
                            pass
                        try:
                            recorder_proc.wait(timeout=3.0)
                        except subprocess.TimeoutExpired:
                            teardown_errors.append(
                                f"recorder pid {recorder_proc.pid} did not exit"
                            )
                    if recorder_proc.stdout is not None:
                        recorder_proc.stdout.close()
                    if recorder_proc.stderr is not None:
                        recorder_proc.stderr.close()

                wrapper_info = _parse_pid_info(startup_ready)
                if wrapper_info is not None and wrapper_info["pid"] not in tracked_pids:
                    tracked_pids.append(wrapper_info["pid"])

                remaining = _cleanup_owned_processes(tracked_pids, token, timeout=3.0)
                if remaining:
                    teardown_errors.append(f"startup wrapper/helpers did not exit: {remaining}")

                if teardown_errors and active_exc is None:
                    self.fail("Teardown failed: " + "; ".join(teardown_errors))

    def test_unexpected_sigquit_stops_owned_helpers_and_preserves_prior_recordings(self):
        self._run_unexpected_stop_case(
            kill_action=lambda proc: os.kill(proc.pid, signal.SIGQUIT),
        )

    def test_unexpected_shell_exit_trap_stops_owned_helpers_before_shell_returns(self):
        with tempfile.TemporaryDirectory() as env_dir:
            hook = Path(env_dir) / "bash_env.sh"
            hook.write_text("trap 'exit 9' USR2\n")
            timer: threading.Timer | None = None

            def trigger_exit_and_second_signal(proc: subprocess.Popen) -> None:
                nonlocal timer

                def send_followup_sigint() -> None:
                    if proc.poll() is None:
                        try:
                            os.kill(proc.pid, signal.SIGINT)
                        except ProcessLookupError:
                            pass

                timer = threading.Timer(0.1, send_followup_sigint)
                timer.start()
                os.kill(proc.pid, signal.SIGUSR2)

            try:
                self._run_unexpected_stop_case(
                    kill_action=trigger_exit_and_second_signal,
                    ignore_term=True,
                    abort_grace="0.4",
                    extra_env={"BASH_ENV": str(hook)},
                    expected_returncode=9,
                    require_exited_before_return=True,
                )
            finally:
                if timer is not None:
                    timer.cancel()
                    timer.join(timeout=2.0)

    def test_system_python_stops_owned_helpers_on_unexpected_killpg(self):
        system_python = Path("/usr/bin/python3")
        if not system_python.exists():
            self.skipTest("/usr/bin/python3 not available")
        self._run_unexpected_stop_case(
            kill_action=lambda proc: os.killpg(proc.pid, signal.SIGKILL),
            python_override=str(system_python),
        )

    def test_capture_helper_exiting_127_fails_without_saving_or_copying(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            local_root = root / "local"
            dest_root = root / "dest"
            fake_ffmpeg = root / "fake_ffmpeg.py"
            fake_caffeinate = root / "fake_caffeinate.sh"

            fake_ffmpeg.write_text(
                f"#!{sys.executable}\n"
                "import sys\n"
                "from pathlib import Path\n"
                "if sys.argv[-1] == '/dev/null':\n"
                "    sys.exit(0)\n"
                "Path(sys.argv[-1]).write_bytes(b'partial-output')\n"
                "sys.exit(127)\n"
            )
            fake_ffmpeg.chmod(0o755)
            fake_caffeinate.write_text("#!/bin/bash\nexit 0\n")
            fake_caffeinate.chmod(0o755)

            env = os.environ.copy()
            env["RECORD_LOCAL_MIC_FFMPEG"] = str(fake_ffmpeg)
            env["RECORD_LOCAL_MIC_CAFFEINATE"] = str(fake_caffeinate)
            env["RECORD_LOCAL_MIC_PYTHON"] = sys.executable

            result = subprocess.run(
                [
                    str(RECORDER),
                    "--test-source",
                    "sine=frequency=440:duration=3",
                    "--out-root",
                    str(local_root),
                    "--destination",
                    str(dest_root),
                ],
                capture_output=True,
                text=True,
                timeout=15,
                env=env,
            )
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("Recording did not finalize", result.stderr)
            self.assertEqual(sorted(local_root.glob("*/*.flac")), [])
            self.assertEqual(sorted(dest_root.glob("*/*.flac")), [])

    def test_supervisor_rejects_non_finite_and_negative_grace_values(self):
        for flag in ("--abort-grace", "--caffeinate-grace"):
            for bad in ("nan", "inf", "-inf", "-0.1"):
                with self.subTest(flag=flag, value=bad):
                    stderr = io.StringIO()
                    with contextlib.redirect_stderr(stderr):
                        with self.assertRaises(SystemExit) as ctx:
                            supervisor_mod.parse_args(
                                [
                                    "--parent-pid",
                                    str(os.getpid()),
                                    "--caffeinate",
                                    "/usr/bin/caffeinate",
                                    f"{flag}={bad}",
                                    "--",
                                    "/usr/bin/true",
                                ]
                            )
                    self.assertEqual(ctx.exception.code, 2)
                    self.assertIn("finite non-negative", stderr.getvalue())

        for bad_float in (float("nan"), float("inf"), float("-inf"), -0.1):
            with self.subTest(direct_abort=bad_float):
                with self.assertRaises(ValueError):
                    supervisor_mod.run_supervisor(
                        os.getpid(),
                        "/usr/bin/caffeinate",
                        ["/usr/bin/true"],
                        abort_grace=bad_float,
                    )
            with self.subTest(direct_caffeinate=bad_float):
                with self.assertRaises(ValueError):
                    supervisor_mod.run_supervisor(
                        os.getpid(),
                        "/usr/bin/caffeinate",
                        ["/usr/bin/true"],
                        caffeinate_grace=bad_float,
                    )

    def test_supervisor_validates_control_fd(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as ctx:
                supervisor_mod.parse_args(
                    [
                        "--parent-pid",
                        str(os.getpid()),
                        "--caffeinate",
                        "/usr/bin/caffeinate",
                        "--control-fd=-1",
                        "--",
                        "/usr/bin/true",
                    ]
                )
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("non-negative", stderr.getvalue())

        with self.assertRaises(ValueError):
            supervisor_mod.run_supervisor(
                os.getpid(),
                "/usr/bin/caffeinate",
                ["/usr/bin/true"],
                control_fd=-1,
            )

        with tempfile.TemporaryDirectory() as folder:
            regular_path = Path(folder) / "regular.txt"
            regular_path.write_text("not-a-pipe")
            reg_fd = os.open(regular_path, os.O_RDONLY)
            try:
                os.set_inheritable(reg_fd, True)
                res = subprocess.run(
                    [
                        sys.executable,
                        str(SCRIPTS / "record_local_mic_supervisor.py"),
                        "--parent-pid",
                        str(os.getpid()),
                        "--caffeinate",
                        "/usr/bin/caffeinate",
                        "--control-fd",
                        str(reg_fd),
                        "--",
                        "/usr/bin/true",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    pass_fds=(reg_fd,),
                )
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                self.assertIn("not a pipe", res.stderr)
            finally:
                os.close(reg_fd)

            # Closed/uninherited fd should fail cleanly instead of colliding with wakeup pipe.
            res_closed = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS / "record_local_mic_supervisor.py"),
                    "--parent-pid",
                    str(os.getpid()),
                    "--caffeinate",
                    "/usr/bin/caffeinate",
                    "--control-fd",
                    "4",
                    "--",
                    "/usr/bin/true",
                ],
                capture_output=True,
                text=True,
                timeout=5,
                close_fds=True,
            )
            self.assertEqual(res_closed.returncode, 1, res_closed.stdout + res_closed.stderr)
            self.assertIn("Failed to inspect control fd", res_closed.stderr)

    def test_early_caffeinate_exit_preserves_full_recording(self):
        ffmpeg_path = Path("/opt/homebrew/bin/ffmpeg")
        if not ffmpeg_path.exists():
            self.skipTest("/opt/homebrew/bin/ffmpeg not available")
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            local_root = root / "local"
            dest_root = root / "dest"
            fake_caffeinate = root / "early_caffeinate.sh"
            fake_caffeinate.write_text("#!/bin/bash\nexit 0\n")
            fake_caffeinate.chmod(0o755)

            env = os.environ.copy()
            env["RECORD_LOCAL_MIC_CAFFEINATE"] = str(fake_caffeinate)
            env["RECORD_LOCAL_MIC_PYTHON"] = sys.executable

            result = subprocess.run(
                [
                    str(RECORDER),
                    "--test-source",
                    "sine=frequency=440:duration=2",
                    "--out-root",
                    str(local_root),
                    "--destination",
                    str(dest_root),
                ],
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("SHA-256 verified", result.stdout)
            saved = sorted(local_root.glob("*/matt-*.flac"))
            copied = sorted(dest_root.glob("*/matt-*.flac"))
            self.assertEqual(len(saved), 1)
            self.assertEqual(len(copied), 1)
            self.assertEqual(copied[0].read_bytes(), saved[0].read_bytes())
            self.assertEqual(
                [p for p in local_root.rglob("*") if stat.S_ISFIFO(p.lstat().st_mode)],
                [],
            )

    def test_missing_python_and_missing_ffmpeg_fail_cleanly_without_hanging(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            local_py = root / "local_py"
            dest_py = root / "dest_py"

            env_no_py = os.environ.copy()
            env_no_py["RECORD_LOCAL_MIC_PYTHON"] = str(root / "missing_python3")
            res_py = subprocess.run(
                [
                    str(RECORDER),
                    "--test-source",
                    "sine=frequency=440:duration=2",
                    "--out-root",
                    str(local_py),
                    "--destination",
                    str(dest_py),
                ],
                capture_output=True,
                text=True,
                timeout=10,
                env=env_no_py,
            )
            self.assertEqual(res_py.returncode, 1, res_py.stdout + res_py.stderr)
            self.assertIn("python3 is required", res_py.stderr)
            self.assertFalse(local_py.exists())

            local_ff = root / "local_ff"
            dest_ff = root / "dest_ff"
            fake_caffeinate = root / "fake_caffeinate.sh"
            fake_caffeinate.write_text("#!/bin/bash\nexit 0\n")
            fake_caffeinate.chmod(0o755)

            env_no_ff = os.environ.copy()
            env_no_ff["RECORD_LOCAL_MIC_FFMPEG"] = str(root / "missing_ffmpeg")
            env_no_ff["RECORD_LOCAL_MIC_CAFFEINATE"] = str(fake_caffeinate)
            env_no_ff["RECORD_LOCAL_MIC_PYTHON"] = sys.executable
            res_ff = subprocess.run(
                [
                    str(RECORDER),
                    "--test-source",
                    "sine=frequency=440:duration=2",
                    "--out-root",
                    str(local_ff),
                    "--destination",
                    str(dest_ff),
                ],
                capture_output=True,
                text=True,
                timeout=10,
                env=env_no_ff,
            )
            self.assertEqual(res_ff.returncode, 1, res_ff.stdout + res_ff.stderr)
            self.assertIn("Recording did not finalize", res_ff.stderr)
            self.assertEqual(
                [p for p in local_ff.rglob("*") if stat.S_ISFIFO(p.lstat().st_mode)],
                [],
            )
            self.assertEqual(sorted(local_ff.glob("*/*.flac")), [])
            self.assertEqual(sorted(dest_ff.glob("*/*.flac")), [])

    def test_repeated_ctrl_c_sends_single_term_and_waits_for_flush(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            token = str(root)
            ff_info_path = root / "ffmpeg.info"
            caf_info_path = root / "caffeinate.info"
            signals_log = root / "signals.log"
            flushed_marker = root / "flushed"
            fake_ffmpeg = root / "fake_ffmpeg.py"
            fake_caffeinate = root / "fake_caffeinate.sh"

            fake_ffmpeg.write_text(
                f"#!{sys.executable}\n"
                "import os, signal, sys, time\n"
                "from pathlib import Path\n"
                f"info_path = Path({str(ff_info_path)!r})\n"
                f"signals_log = Path({str(signals_log)!r})\n"
                f"flushed_marker = Path({str(flushed_marker)!r})\n"
                "if sys.argv[-1] == '/dev/null':\n"
                "    idx = sys.argv.index('-i') + 1\n"
                "    data = Path(sys.argv[idx]).read_bytes() if Path(sys.argv[idx]).exists() else b''\n"
                "    sys.exit(0 if (flushed_marker.exists() and data == b'flushed-flac') else 1)\n"
                "out_path = Path(sys.argv[-1])\n"
                "received = []\n"
                "def on_sig(signum, _frame):\n"
                "    received.append(signum)\n"
                "    with signals_log.open('a') as fh:\n"
                "        fh.write(f'{signum}\\n')\n"
                "        fh.flush()\n"
                "signal.signal(signal.SIGTERM, on_sig)\n"
                "signal.signal(signal.SIGINT, on_sig)\n"
                "tmp = info_path.with_suffix('.tmp')\n"
                "tmp.write_text(f'pid={os.getpid()}\\nppid={os.getppid()}\\ndone=1\\n')\n"
                "tmp.replace(info_path)\n"
                "deadline = time.monotonic() + 15.0\n"
                "while not received and time.monotonic() < deadline:\n"
                "    time.sleep(0.02)\n"
                "flush_end = time.monotonic() + 0.4\n"
                "while time.monotonic() < flush_end:\n"
                "    time.sleep(0.02)\n"
                "out_path.write_bytes(b'flushed-flac')\n"
                "flushed_marker.write_text('done')\n"
                "sys.exit(255)\n"
            )
            fake_ffmpeg.chmod(0o755)
            _write_fake_helper(fake_caffeinate, caf_info_path, token)

            master_fd, slave_fd = pty.openpty()
            selector = selectors.PollSelector()
            proc: subprocess.Popen | None = None
            tracked_pids: list[int] = []
            output = bytearray()
            eof = False

            def read_chunk(timeout: float) -> bool:
                nonlocal eof
                if eof:
                    return False
                if not selector.select(max(0.0, timeout)):
                    return False
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    eof = True
                    return False
                if not chunk:
                    eof = True
                    return False
                output.extend(chunk)
                return True

            try:
                env = os.environ.copy()
                env["RECORD_LOCAL_MIC_FFMPEG"] = str(fake_ffmpeg)
                env["RECORD_LOCAL_MIC_CAFFEINATE"] = str(fake_caffeinate)
                env["RECORD_LOCAL_MIC_PYTHON"] = sys.executable

                selector.register(master_fd, selectors.EVENT_READ)
                try:
                    proc = subprocess.Popen(
                        [
                            sys.executable,
                            "-c",
                            _PTY_LAUNCHER,
                            str(RECORDER),
                            "--test-source",
                            "sine=frequency=440:duration=60",
                            "--out-root",
                            str(root / "local"),
                            "--destination",
                            str(root / "dest"),
                        ],
                        stdin=slave_fd,
                        stdout=slave_fd,
                        stderr=slave_fd,
                        start_new_session=True,
                        close_fds=True,
                        env=env,
                    )
                finally:
                    os.close(slave_fd)

                started = _wait_until(
                    lambda: (
                        _parse_pid_info(ff_info_path) is not None
                        and _parse_pid_info(caf_info_path) is not None
                    )
                    or proc.poll() is not None,
                    timeout=5.0,
                )
                self.assertTrue(started, "Fake helpers did not start within timeout")
                tracked_pids = _collect_tracked_pids(
                    [ff_info_path, caf_info_path], proc.pid
                )

                # Send two Ctrl-C presses while the fake recorder is flushing.
                os.write(master_fd, b"\x03")
                time.sleep(0.1)
                os.write(master_fd, b"\x03")

                stop_deadline = time.monotonic() + 10.0
                while proc.poll() is None and time.monotonic() < stop_deadline:
                    if not read_chunk(0.05) and eof:
                        time.sleep(0.02)
                self.assertIsNotNone(
                    proc.poll(), "Recorder did not exit within 10s after repeated Ctrl-C"
                )

                drain_deadline = time.monotonic() + 0.3
                while not eof and time.monotonic() < drain_deadline:
                    if not read_chunk(0.05):
                        break

                text = output.decode(errors="replace")
                self.assertEqual(proc.returncode, 0, text)
                self.assertIn("SHA-256 verified", text)
                logged = [int(line) for line in signals_log.read_text().splitlines() if line.strip()]
                self.assertEqual(
                    logged,
                    [int(signal.SIGTERM)],
                    f"Unexpected signals sent to recorder: {logged}",
                )
                self.assertTrue(
                    _wait_until(
                        lambda: all(not _pid_alive(pid) and not _group_alive(pid) for pid in tracked_pids),
                        timeout=3.0,
                    ),
                    "Helper processes did not exit after repeated Ctrl-C",
                )
                saved = sorted((root / "local").glob("*/matt-*.flac"))
                copied = sorted((root / "dest").glob("*/matt-*.flac"))
                self.assertEqual(len(saved), 1, text)
                self.assertEqual(len(copied), 1, text)
                self.assertEqual(copied[0].read_bytes(), b"flushed-flac")
            finally:
                active_exc = sys.exc_info()[1]
                teardown_errors: list[str] = []
                try:
                    if proc is not None and proc.poll() is None:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except (ProcessLookupError, PermissionError):
                            pass
                        try:
                            proc.wait(timeout=3.0)
                        except subprocess.TimeoutExpired:
                            teardown_errors.append(f"pty recorder pid {proc.pid} did not exit")
                    for pid in _collect_tracked_pids(
                        [ff_info_path, caf_info_path],
                        proc.pid if proc is not None else None,
                    ):
                        if pid not in tracked_pids:
                            tracked_pids.append(pid)
                    remaining = _cleanup_owned_processes(tracked_pids, token, timeout=3.0)
                    if remaining:
                        teardown_errors.append(f"pty helpers did not exit: {remaining}")
                finally:
                    selector.close()
                    os.close(master_fd)
                if teardown_errors and active_exc is None:
                    self.fail("Teardown failed: " + "; ".join(teardown_errors))


if __name__ == "__main__":
    unittest.main()
