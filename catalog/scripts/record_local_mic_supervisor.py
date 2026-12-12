#!/usr/bin/env python3
"""Supervise local recorder helpers so they stop if the parent shell dies.

Starts the recorder command and optional sleep-prevention helper in their own
sessions/process groups so terminal Ctrl-C and SIGHUP reach only the parent
shell, while monitoring the parent PID with macOS kqueue (KQ_NOTE_EXIT) and an
optional control FIFO. If the parent shell exits unexpectedly or is killed from
outside, both helper process groups are stopped and reaped before this process
exits.
"""

from __future__ import annotations

import argparse
import math
import os
import select
import signal
import stat
import subprocess
import sys
import time
from typing import Optional

DEFAULT_ABORT_GRACE_SECONDS = 1.0
DEFAULT_CAFFEINATE_GRACE_SECONDS = 0.5
KILL_WAIT_TIMEOUT_SECONDS = 2.0


def _group_has_live_process(pgid: int) -> bool:
    # On macOS, killpg(pgid, 0) succeeds while any live process remains in pgid
    # (even if the leader is an unreaped zombie) and raises PermissionError or
    # ProcessLookupError once no live process remains in the group.
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _register_proc_exit(kq: select.kqueue, pid: int) -> bool:
    """Register KQ_NOTE_EXIT for pid. Returns False if pid has already exited."""
    event = select.kevent(
        pid,
        filter=select.KQ_FILTER_PROC,
        flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
        fflags=select.KQ_NOTE_EXIT,
    )
    try:
        kq.control([event], 0, 0)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    return True


def _validate_grace(name: str, value: float) -> float:
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be a finite non-negative number")
    return value


class ManagedHelper:
    """Direct child started in its own session/process group.

    Keeping the leader unreaped until its process group is empty prevents the
    kernel from reusing its PID/PGID while signals are sent to the group.
    """

    def __init__(self, proc: subprocess.Popen, kq: select.kqueue) -> None:
        self.proc = proc
        self.pid = proc.pid
        self.pgid = proc.pid
        self.exited = not _register_proc_exit(kq, self.pid)
        self.reaped = False
        self.returncode: Optional[int] = None

    def send_leader(self, sig: int) -> None:
        if self.reaped or self.exited:
            return
        try:
            os.kill(self.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    def send_group(self, sig: int) -> None:
        if self.reaped:
            return
        try:
            os.killpg(self.pgid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    def reap_if_empty(self) -> bool:
        if self.reaped:
            return True
        if _group_has_live_process(self.pgid):
            return False
        self.returncode = self.proc.wait()
        self.exited = True
        self.reaped = True
        return True


def _drain_fd(fd: int) -> None:
    while True:
        try:
            chunk = os.read(fd, 64)
        except BlockingIOError:
            return
        except OSError:
            return
        if not chunk:
            return


def _unlink_opened_fifo(path: str, fd: int) -> bool:
    """Remove path only if it is the exact FIFO already opened on fd.

    Returns True when no further cleanup attempt is needed (unlinked, already
    absent, or not the same FIFO) and False if unlinking failed with OSError.
    """
    try:
        fd_stat = os.fstat(fd)
        if not stat.S_ISFIFO(fd_stat.st_mode):
            return True
        path_stat = os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if not stat.S_ISFIFO(path_stat.st_mode):
        return True
    if (path_stat.st_dev, path_stat.st_ino) != (fd_stat.st_dev, fd_stat.st_ino):
        return True
    try:
        os.unlink(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def _read_control_fifo(fd: int, buf: bytearray) -> tuple[bool, bool, bool]:
    """Read pending commands from the control FIFO.

    Returns (stop_seen, abort_seen, eof_seen).
    """
    stop_seen = False
    abort_seen = False
    eof_seen = False
    while True:
        try:
            chunk = os.read(fd, 256)
        except BlockingIOError:
            break
        except OSError:
            eof_seen = True
            break
        if not chunk:
            eof_seen = True
            break
        buf.extend(chunk)

    while b"\n" in buf:
        raw_line, _, rest = buf.partition(b"\n")
        buf[:] = rest
        cmd = raw_line.strip().upper()
        if cmd == b"STOP":
            stop_seen = True
        elif cmd == b"ABORT":
            abort_seen = True

    if eof_seen and buf:
        cmd = bytes(buf).strip().upper()
        buf.clear()
        if cmd == b"STOP":
            stop_seen = True
        elif cmd == b"ABORT":
            abort_seen = True

    return stop_seen, abort_seen, eof_seen


def _terminate_helpers(
    helpers: list[ManagedHelper],
    kq: select.kqueue,
    wakeup_r: int,
    ctl_fd: Optional[int],
    grace_seconds: float,
) -> None:
    active = [h for h in helpers if not h.reaped]
    if not active:
        return

    for helper in active:
        if not helper.reap_if_empty():
            helper.send_group(signal.SIGTERM)

    deadline = time.monotonic() + grace_seconds
    while True:
        remaining_helpers = [h for h in active if not h.reap_if_empty()]
        if not remaining_helpers:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        events = kq.control(None, 8, min(0.05, remaining))
        for ev in events:
            if ev.filter == select.KQ_FILTER_READ:
                if ev.ident == wakeup_r:
                    _drain_fd(wakeup_r)
                elif ctl_fd is not None and ev.ident == ctl_fd:
                    _drain_fd(ctl_fd)
            elif ev.filter == select.KQ_FILTER_PROC:
                for helper in remaining_helpers:
                    if ev.ident == helper.pid:
                        helper.exited = True

    still_alive = [h for h in active if not h.reap_if_empty()]
    for helper in still_alive:
        helper.send_group(signal.SIGKILL)

    kill_deadline = time.monotonic() + KILL_WAIT_TIMEOUT_SECONDS
    while True:
        still_alive = [h for h in active if not h.reap_if_empty()]
        if not still_alive:
            return
        if time.monotonic() >= kill_deadline:
            break
        time.sleep(0.02)

    for helper in still_alive:
        if helper.proc.poll() is not None:
            helper.returncode = helper.proc.returncode
            helper.exited = True
            helper.reaped = True


def _shell_exit_code(returncode: Optional[int]) -> int:
    if returncode is None:
        return 1
    if returncode < 0:
        return 128 + (-returncode)
    return returncode & 0xFF


def run_supervisor(
    parent_pid: int,
    caffeinate_bin: str,
    ffmpeg_cmd: list[str],
    *,
    control_fifo: Optional[str] = None,
    abort_grace: float = DEFAULT_ABORT_GRACE_SECONDS,
    caffeinate_grace: float = DEFAULT_CAFFEINATE_GRACE_SECONDS,
) -> int:
    _validate_grace("abort_grace", abort_grace)
    _validate_grace("caffeinate_grace", caffeinate_grace)
    if parent_pid <= 0:
        raise ValueError("parent_pid must be positive")
    if not hasattr(select, "kqueue"):
        print("kqueue is required on this platform", file=sys.stderr)
        return 1

    # Ignore terminal signals; the parent shell requests graceful stop or abort
    # over the control FIFO (or SIGTERM/SIGUSR1 when run without a FIFO).
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)

    stop_requested = False
    abort_requested = False

    def on_sigterm(_signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True

    def on_sigusr1(_signum: int, _frame: object) -> None:
        nonlocal abort_requested
        abort_requested = True

    wakeup_r, wakeup_w = os.pipe()
    os.set_blocking(wakeup_r, False)
    os.set_blocking(wakeup_w, False)
    previous_wakeup = signal.set_wakeup_fd(wakeup_w, warn_on_full_buffer=False)
    signal.signal(signal.SIGTERM, on_sigterm)
    signal.signal(signal.SIGUSR1, on_sigusr1)

    kq = select.kqueue()
    ctl_fd: Optional[int] = None
    ctl_buf = bytearray()
    ctl_registered = False
    ctl_unlinked = False
    ffmpeg_helper: Optional[ManagedHelper] = None
    caffeinate_helper: Optional[ManagedHelper] = None

    def unregister_ctl() -> None:
        nonlocal ctl_registered
        if ctl_fd is not None and ctl_registered:
            try:
                kq.control(
                    [
                        select.kevent(
                            ctl_fd,
                            filter=select.KQ_FILTER_READ,
                            flags=select.KQ_EV_DELETE,
                        )
                    ],
                    0,
                    0,
                )
            except OSError:
                pass
            ctl_registered = False

    def poll_control() -> None:
        nonlocal stop_requested, abort_requested
        if ctl_fd is None:
            return
        stop_seen, abort_seen, eof_seen = _read_control_fifo(ctl_fd, ctl_buf)
        if stop_seen:
            stop_requested = True
        if abort_seen:
            abort_requested = True
        if eof_seen:
            unregister_ctl()
            if not stop_requested:
                abort_requested = True

    try:
        kq.control(
            [
                select.kevent(
                    wakeup_r,
                    filter=select.KQ_FILTER_READ,
                    flags=select.KQ_EV_ADD,
                )
            ],
            0,
            0,
        )

        if control_fifo is not None:
            try:
                ctl_fd = os.open(control_fifo, os.O_RDONLY | os.O_NONBLOCK)
            except OSError as exc:
                print(f"Failed to open control FIFO: {exc}", file=sys.stderr)
                return 1
            ctl_unlinked = _unlink_opened_fifo(control_fifo, ctl_fd)
            kq.control(
                [
                    select.kevent(
                        ctl_fd,
                        filter=select.KQ_FILTER_READ,
                        flags=select.KQ_EV_ADD,
                    )
                ],
                0,
                0,
            )
            ctl_registered = True
            poll_control()

        # Register KQ_NOTE_EXIT before checking getppid(): if the parent already
        # exited, either registration fails or this process has been reparented.
        parent_dead = not _register_proc_exit(kq, parent_pid)
        if os.getppid() != parent_pid:
            parent_dead = True

        if parent_dead:
            return 137
        if abort_requested or stop_requested:
            return 143

        try:
            ffmpeg_proc = subprocess.Popen(
                ffmpeg_cmd,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
        except OSError as exc:
            print(f"Failed to start recorder helper: {exc}", file=sys.stderr)
            return 127

        ffmpeg_helper = ManagedHelper(ffmpeg_proc, kq)

        # Check for parent death or stop commands before starting caffeinate.
        for ev in kq.control(None, 8, 0):
            if ev.filter == select.KQ_FILTER_READ:
                if ev.ident == wakeup_r:
                    _drain_fd(wakeup_r)
                elif ctl_fd is not None and ev.ident == ctl_fd:
                    poll_control()
            elif ev.filter == select.KQ_FILTER_PROC:
                if ev.ident == parent_pid:
                    parent_dead = True
                elif ev.ident == ffmpeg_helper.pid:
                    ffmpeg_helper.exited = True
        if os.getppid() != parent_pid:
            parent_dead = True

        if (
            not parent_dead
            and not abort_requested
            and not stop_requested
            and not ffmpeg_helper.exited
        ):
            try:
                caffeinate_proc = subprocess.Popen(
                    [caffeinate_bin, "-i", "-s", "-w", str(ffmpeg_helper.pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    close_fds=True,
                )
            except OSError:
                caffeinate_proc = None
            if caffeinate_proc is not None:
                caffeinate_helper = ManagedHelper(caffeinate_proc, kq)

        stop_forwarded = False

        while not ffmpeg_helper.exited:
            if parent_dead or abort_requested:
                unregister_ctl()
                helpers = [h for h in (ffmpeg_helper, caffeinate_helper) if h is not None]
                _terminate_helpers(helpers, kq, wakeup_r, ctl_fd, abort_grace)
                return 137 if parent_dead else 143

            if stop_requested and not stop_forwarded:
                stop_forwarded = True
                ffmpeg_helper.send_leader(signal.SIGTERM)

            if caffeinate_helper is not None and caffeinate_helper.exited and not caffeinate_helper.reaped:
                caffeinate_helper.reap_if_empty()

            events = kq.control(None, 8, 1.0)
            for ev in events:
                if ev.filter == select.KQ_FILTER_READ:
                    if ev.ident == wakeup_r:
                        _drain_fd(wakeup_r)
                    elif ctl_fd is not None and ev.ident == ctl_fd:
                        poll_control()
                elif ev.filter == select.KQ_FILTER_PROC:
                    if ev.ident == parent_pid:
                        parent_dead = True
                    elif ev.ident == ffmpeg_helper.pid:
                        ffmpeg_helper.exited = True
                    elif caffeinate_helper is not None and ev.ident == caffeinate_helper.pid:
                        caffeinate_helper.exited = True

            if os.getppid() != parent_pid:
                parent_dead = True

        # Clean up any leftover process in the recorder helper's group before reaping.
        if not ffmpeg_helper.reap_if_empty():
            unregister_ctl()
            _terminate_helpers([ffmpeg_helper], kq, wakeup_r, ctl_fd, abort_grace)
        ffmpeg_rc = ffmpeg_helper.returncode

        if caffeinate_helper is not None and not caffeinate_helper.reaped:
            if not parent_dead and not abort_requested:
                grace_deadline = time.monotonic() + caffeinate_grace
                while not caffeinate_helper.reap_if_empty():
                    remaining = grace_deadline - time.monotonic()
                    if remaining <= 0 or parent_dead or abort_requested:
                        break
                    events = kq.control(None, 8, min(0.05, remaining))
                    for ev in events:
                        if ev.filter == select.KQ_FILTER_READ:
                            if ev.ident == wakeup_r:
                                _drain_fd(wakeup_r)
                            elif ctl_fd is not None and ev.ident == ctl_fd:
                                poll_control()
                        elif ev.filter == select.KQ_FILTER_PROC:
                            if ev.ident == parent_pid:
                                parent_dead = True
                            elif ev.ident == caffeinate_helper.pid:
                                caffeinate_helper.exited = True
                    if os.getppid() != parent_pid:
                        parent_dead = True
            if not caffeinate_helper.reap_if_empty():
                unregister_ctl()
                _terminate_helpers([caffeinate_helper], kq, wakeup_r, ctl_fd, abort_grace)

        if parent_dead:
            return 137
        if abort_requested:
            return 143
        return _shell_exit_code(ffmpeg_rc)
    finally:
        unregister_ctl()
        remaining = [h for h in (ffmpeg_helper, caffeinate_helper) if h is not None and not h.reaped]
        if remaining:
            _terminate_helpers(remaining, kq, wakeup_r, ctl_fd, abort_grace)
        try:
            signal.set_wakeup_fd(previous_wakeup)
        except (ValueError, OSError):
            pass
        if ctl_fd is not None:
            if control_fifo is not None and not ctl_unlinked:
                _unlink_opened_fifo(control_fifo, ctl_fd)
            os.close(ctl_fd)
        kq.close()
        os.close(wakeup_r)
        os.close(wakeup_w)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Supervise local recorder helpers and clean them up if the parent shell exits.",
    )
    parser.add_argument("--parent-pid", type=int, required=True)
    parser.add_argument("--caffeinate", required=True)
    parser.add_argument("--control-fifo", default=None)
    parser.add_argument("--abort-grace", type=float, default=DEFAULT_ABORT_GRACE_SECONDS)
    parser.add_argument("--caffeinate-grace", type=float, default=DEFAULT_CAFFEINATE_GRACE_SECONDS)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    cmd = list(args.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        parser.error("recorder command is required after --")
    if args.parent_pid <= 0:
        parser.error("--parent-pid must be positive")
    try:
        _validate_grace("--abort-grace", args.abort_grace)
        _validate_grace("--caffeinate-grace", args.caffeinate_grace)
    except ValueError as exc:
        parser.error(str(exc))
    args.command = cmd
    return args


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    return run_supervisor(
        args.parent_pid,
        args.caffeinate,
        args.command,
        control_fifo=args.control_fifo,
        abort_grace=args.abort_grace,
        caffeinate_grace=args.caffeinate_grace,
    )


if __name__ == "__main__":
    raise SystemExit(main())
