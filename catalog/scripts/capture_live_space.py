#!/usr/bin/env python3
"""Save a public X Space's live audio, with a fresh part after each interruption."""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
TOOLS = Path("/opt/homebrew/bin")


class CaptureError(RuntimeError):
    pass


class IdentityError(CaptureError):
    pass


class LockHeld(CaptureError):
    """Another process is already capturing this Space."""


def utc(timestamp: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if timestamp is None else timestamp, timezone.utc).isoformat()


def save(folder: Path, status: dict) -> None:
    staging = folder / ".status.tmp"
    staging.write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")
    staging.replace(folder / "status.json")


@contextmanager
def space_lock(root: Path, space_id: str):
    with (root / f".{space_id}.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LockHeld(f"Capture already holds the lock for {space_id}") from exc
        yield


def metadata(args: argparse.Namespace) -> dict:
    # For upcoming and replay-disabled Spaces, the extractor otherwise errors
    # before returning identity and state.
    try:
        result = subprocess.run(
            [args.yt_dlp, "--ignore-config", "--no-playlist", "--ignore-no-formats-error",
             "--socket-timeout", "12", "--retries", "0", "-J", "--", args.url],
            capture_output=True, text=True, timeout=30,
        )
    except subprocess.TimeoutExpired as exc:
        raise CaptureError("yt-dlp metadata request timed out") from exc
    if result.returncode:
        raise CaptureError(f"yt-dlp metadata request exited {result.returncode}")
    try:
        info = json.loads(result.stdout)
    except ValueError as exc:
        raise CaptureError("yt-dlp returned invalid metadata JSON") from exc
    if not isinstance(info, dict) or info.get("id") != args.space_id:
        raise IdentityError(f"yt-dlp did not verify Space {args.space_id}. For longer IDs, use the mini's yt-dlp shim.")
    host = info.get("uploader_id")
    if host != args.expect_host:
        raise IdentityError(f"Expected @{args.expect_host}, got @{host!r}")
    if info.get("live_status") not in ("is_upcoming", "is_live", "was_live", "post_live"):
        raise CaptureError("yt-dlp did not report a recognized Space state")
    return info


def release_time(info: dict) -> float | None:
    timestamp = info.get("release_timestamp")
    return timestamp if type(timestamp) in (int, float) and math.isfinite(timestamp) and timestamp > 0 else None


def capture_folder(root: Path, space_id: str, info: dict) -> Path:
    existing = sorted(folder for folder in root.glob(f"????-??-??-{space_id}") if folder.is_dir())
    if len(existing) > 1:
        raise CaptureError(f"Multiple capture folders for {space_id}")
    if existing:
        return existing[0]
    start = release_time(info) or time.time()
    return root / f"{datetime.fromtimestamp(start, NY).date()}-{space_id}"


def stream_url(info: dict) -> str:
    for fmt in [info, *reversed(info.get("formats") or [])]:
        url = fmt.get("url")
        if (
            isinstance(url, str) and urlsplit(url).scheme == "https"
            and fmt.get("protocol") in ("m3u8", "m3u8_native")
            and fmt.get("acodec") != "none"
        ):
            return url
    raise CaptureError("Verified live Space has no usable HTTPS audio playlist")


def probe_duration(path: Path) -> float:
    result = subprocess.run(
        [str(TOOLS / "ffprobe"), "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, timeout=30,
    )
    try:
        duration = float(result.stdout)
    except ValueError as exc:
        raise CaptureError("ffprobe did not report a playable audio duration") from exc
    if result.returncode or not math.isfinite(duration) or duration <= 0:
        raise CaptureError("ffprobe did not report a playable audio duration")
    return duration


def record_part(url: str, folder: Path, part: dict, deadline: float, stopping) -> None:
    # Transport stream stays recoverable if launchd or the machine kills ffmpeg.
    raw = folder / part["filename"].replace(".m4a", ".ts")
    command = [
        str(TOOLS / "ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error",
        "-protocol_whitelist", "https,tls,tcp,crypto", "-rw_timeout", "15000000",
        "-live_start_index", "0" if part["filename"] == "part-01.m4a" else "-1", "-referer", "https://twitter.com/", "-i", url,
        "-vn", "-map", "0:a:0", "-c:a", "copy", "-f", "mpegts", "-n", str(raw),
    ]
    with subprocess.Popen(command) as process:
        last_size = 0
        last_write = time.monotonic()
        while process.poll() is None:
            with suppress(FileNotFoundError):
                size = raw.stat().st_size
                if size > last_size:
                    last_size = size
                    last_write = time.monotonic()
            stalled = time.monotonic() - last_write >= 75
            if stalled:
                part["interruption"] = "No audio written for 75 seconds"
            if stalled or stopping() or time.time() >= deadline:
                process.send_signal(signal.SIGINT)
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                break
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        part["capture_exit_code"] = process.wait()
        part["ended_utc"] = utc()
    finish_part(folder, part)


def finish_part(folder: Path, part: dict) -> None:
    raw = folder / part["filename"].replace(".m4a", ".ts")
    output = folder / part["filename"]
    if not output.exists() and raw.is_file() and raw.stat().st_size:
        temp = output.with_suffix(".remux.m4a")
        subprocess.run(
            [str(TOOLS / "ffmpeg"), "-nostdin", "-v", "error", "-y", "-i", str(raw),
             "-map", "0:a:0", "-c:a", "copy", "-movflags", "+faststart", str(temp)],
            check=True, timeout=90,
        )
        part["duration_seconds"] = probe_duration(temp)
        temp.rename(output)
    else:
        part["duration_seconds"] = probe_duration(output)
    raw.unlink(missing_ok=True)


def initial_status(args: argparse.Namespace, info: dict | None) -> dict:
    scheduled = release_time(info) if info and info["live_status"] == "is_upcoming" else None
    return {
        "space_id": args.space_id, "space_url": args.url, "title": info.get("title") if info else None,
        "host": info.get("uploader_id") if info else None,
        "scheduled_start_utc": utc(scheduled) if scheduled else None, "actual_start_utc": None,
        "parts": [], "gaps": [], "errors": [], "state": "checking", "final_state": None,
    }


def capture(args: argparse.Namespace, folder: Path, info: dict | None) -> str:
    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, stop)
    record_path = folder / "status.json"
    status = json.loads(record_path.read_text()) if record_path.exists() else initial_status(args, info)
    if status["space_id"] != args.space_id or (
        status["host"] and status["host"] != args.expect_host
    ):
        raise IdentityError("Saved capture does not match the requested Space and host")
    if status["final_state"] in ("ended", "ended_no_audio"):
        return status["final_state"]

    def error(message: str):
        status["errors"].append({"time_utc": utc(), "message": message})
        print(message, file=sys.stderr, flush=True)
        save(folder, status)

    status["final_state"] = None
    status["state"] = "checking"
    save(folder, status)
    try:
        for part in status["parts"]:
            if part["duration_seconds"] is None:
                try:
                    finish_part(folder, part)
                    # The previous process died before it could log the stop.
                    error(f"Recovered {part['filename']}; its wall-clock end may be unknown")
                except (CaptureError, OSError, subprocess.SubprocessError):
                    error(f"Could not recover {part['filename']}; retained any raw data")
        lookup_deadline = time.time() + 120
        while not stopping:
            scheduled = status["scheduled_start_utc"]
            actual = status["actual_start_utc"]
            now = time.time()
            if actual:
                deadline = datetime.fromisoformat(actual).timestamp() + args.max_hours * 3600
                if now >= deadline:
                    return "time_limit"
            elif scheduled and now >= datetime.fromisoformat(scheduled).timestamp() + 7200:
                return "start_timeout"
            try:
                info = info if info is not None else metadata(args)
            except IdentityError:
                raise
            except CaptureError as exc:
                error(str(exc))
                if not actual and not scheduled and now >= lookup_deadline:
                    return "failed"
                pause(args.poll_seconds, lambda: stopping)
                continue
            state = info["live_status"]
            started = release_time(info)
            status.update({
                "state": state, "title": info.get("title"), "host": info["uploader_id"],
                # Retain only public identity metadata. Formats contain signed stream URLs.
                "yt_dlp": {key: info.get(key) for key in
                           ("id", "title", "uploader", "uploader_id", "release_timestamp", "upload_date")},
            })
            info_for_stream, info = info, None
            if state in ("was_live", "post_live"):
                if started and not actual:
                    status["actual_start_utc"] = utc(started)
                if not any(part["duration_seconds"] for part in status["parts"]):
                    error("Space ended before any playable live audio was saved")
                    return "ended_no_audio"
                return "ended"
            if state == "is_upcoming":
                if not started:
                    raise CaptureError("Upcoming Space lacks a scheduled start")
                status["scheduled_start_utc"] = utc(started)
                save(folder, status)
                pause(min(args.poll_seconds, max(0, started + 7200 - time.time())), lambda: stopping)
                continue

            if not actual:
                status["actual_start_utc"] = utc(started or now)
            deadline = datetime.fromisoformat(status["actual_start_utc"]).timestamp() + args.max_hours * 3600
            if time.time() >= deadline:
                return "time_limit"
            try:
                url = stream_url(info_for_stream)
            except CaptureError as exc:
                error(str(exc))
                pause(args.poll_seconds, lambda: stopping)
                continue
            parts = status["parts"]
            part = {
                "filename": f"part-{len(parts) + 1:02d}.m4a", "started_utc": utc(),
                "ended_utc": None, "duration_seconds": None,
            }
            if parts:
                last_end = parts[-1]["ended_utc"]
                gap = {
                    "after": parts[-1]["filename"], "before": part["filename"],
                    "from_utc": last_end, "to_utc": part["started_utc"], "wall_seconds": None,
                }
                if last_end:
                    gap["wall_seconds"] = (
                        datetime.fromisoformat(part["started_utc"]) - datetime.fromisoformat(last_end)
                    ).total_seconds()
                status["gaps"].append(gap)
                print(f"Capture resumed: {gap}", flush=True)
            parts.append(part)
            save(folder, status)
            try:
                record_part(url, folder, part, deadline, lambda: stopping)
            except (CaptureError, OSError, subprocess.SubprocessError):
                error(f"Could not finalize {part['filename']}; retained any raw data")
            if part.get("interruption"):
                error(f"{part['filename']}: {part['interruption']}")
            elif part.get("capture_exit_code") not in (None, 0) and not stopping and time.time() < deadline:
                error(f"ffmpeg exited {part['capture_exit_code']} during {part['filename']}")
            save(folder, status)
            pause(min(2, args.poll_seconds), lambda: stopping)
        return "stopped"
    except (CaptureError, OSError) as exc:
        error(str(exc))
        return "failed"
    finally:
        # The caller commits the returned terminal state under the same lock.
        save(folder, status)


def retire_job(label: str) -> None:
    # `launchctl submit` restarts a job whenever it exits, so a finished or
    # stopped capture removes its own entry. Only a crash leaves it to launchd,
    # which restarts the capture and recovers the interrupted part.
    try:
        result = subprocess.run(["/bin/launchctl", "remove", label], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"warning: could not remove launchd job {label}: {exc}", file=sys.stderr, flush=True)
        return
    if result.returncode:
        print(f"warning: launchctl remove {label} exited {result.returncode}", file=sys.stderr, flush=True)


def submit_command(args: argparse.Namespace, root: Path, label: str, log: Path, info: dict | None) -> list[str]:
    return [
        "/bin/launchctl", "submit", "-l", label, "-o", str(log), "-e", str(log), "--",
        sys.executable, str(Path(__file__).resolve()), args.url, "--out-root", str(root),
        "--expect-host", args.expect_host, "--max-hours", str(args.max_hours),
        "--yt-dlp", str(Path(args.yt_dlp).resolve()), "--poll-seconds", str(args.poll_seconds),
        "--launchd-label", label, "--job-deadline", str(round(job_deadline(args, info))),
    ]


def job_deadline(args: argparse.Namespace, info: dict | None) -> float:
    # Latest sensible restart: the upcoming wait (2 h past the scheduled start),
    # the capture limit and an hour of margin. A crash that repeats on every
    # start stops here instead of restarting forever.
    start = max(time.time(), release_time(info or {}) or 0)
    return start + 7200 + args.max_hours * 3600 + 3600


def pause(seconds: float, stopping) -> None:
    deadline = time.monotonic() + seconds
    while not stopping() and time.monotonic() < deadline:
        time.sleep(max(0, min(0.5, deadline - time.monotonic())))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--out-root", type=Path, default=Path.home() / "peak-mind-live")
    parser.add_argument("--expect-host", default="McCarthy_JT")
    parser.add_argument("--max-hours", type=float, default=6)
    parser.add_argument("--detach", action="store_true")
    parser.add_argument("--yt-dlp", default=str(TOOLS / "yt-dlp"), help="path to yt-dlp or the mini's existing longer-ID shim")
    parser.add_argument("--poll-seconds", type=float, default=15, help=argparse.SUPPRESS)
    parser.add_argument("--launchd-label", help=argparse.SUPPRESS)
    parser.add_argument("--job-deadline", type=float, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    match = re.fullmatch(r"https://(?:x\.com|twitter\.com)/i/spaces/([A-Za-z0-9]+)", args.url)
    if not match:
        parser.error("URL must be exactly https://x.com/i/spaces/<id> (or twitter.com)")
    if any(not math.isfinite(value) or value <= 0 for value in (args.max_hours, args.poll_seconds)):
        parser.error("Time limits must be positive finite numbers")
    args.space_id = match[1]
    args.url = f"https://x.com/i/spaces/{args.space_id}"
    if not re.fullmatch(r"\w{1,15}", args.expect_host, re.ASCII):
        parser.error("Expected host must be an X handle without @")
    if args.launchd_label is not None and (
        args.detach or args.launchd_label != f"com.peakmind.live.{args.space_id}"
    ):
        parser.error("--launchd-label is set only by --detach for this Space")
    if args.job_deadline is not None and (args.launchd_label is None or not math.isfinite(args.job_deadline)):
        parser.error("--job-deadline is set only by --detach")

    os.umask(0o077)
    root = args.out_root.expanduser().resolve()
    job = {"retire": False}
    # Unexpected exceptions propagate on purpose: launchd then restarts the job
    # and the capture recovers its interrupted part. Every handled outcome
    # removes the job so it does not rerun, except finding the lock held by the
    # capture that is already recording.
    code = run(args, root, job)
    if args.launchd_label and job["retire"]:
        sys.stdout.flush()
        retire_job(args.launchd_label)
    return code


def close_past_deadline(root: Path, space_id: str) -> None:
    for folder in root.glob(f"????-??-??-{space_id}"):
        record = folder / "status.json"
        if record.is_file():
            status = json.loads(record.read_text())
            if status.get("final_state") is None:
                status["final_state"] = "failed"
                status.setdefault("errors", []).append(
                    {"time_utc": utc(), "message": "Restarted after the job deadline; kept the saved parts"})
                save(folder, status)


def run(args: argparse.Namespace, root: Path, job: dict) -> int:
    try:
        root.mkdir(parents=True, exist_ok=True)
        with space_lock(root, args.space_id):
            # From here on, any handled outcome ends this job for good.
            job["retire"] = True
            if args.job_deadline is not None and time.time() > args.job_deadline:
                close_past_deadline(root, args.space_id)
                raise CaptureError("Job deadline passed; not restarting the capture")
            existing = any((folder / "status.json").is_file() for folder in root.glob(f"????-??-??-{args.space_id}"))
            info = None if existing and not args.detach else metadata(args)
            folder = capture_folder(root, args.space_id, info or {})
            folder.mkdir(exist_ok=True)
            if not args.detach:
                state = capture(args, folder, info)
                status = json.loads((folder / "status.json").read_text())
                status["final_state"] = state
                save(folder, status)
                print(f"{state}: {folder}", flush=True)
                playable = any(part["duration_seconds"] for part in status["parts"])
                return 0 if playable and state in ("ended", "stopped", "time_limit") else 1
            if not (folder / "status.json").exists():
                save(folder, initial_status(args, info))

        label = f"com.peakmind.live.{args.space_id}"
        log = folder / "capture.log"
        subprocess.run(submit_command(args, root, label, log, info), check=True)
        print(f"Submitted {label}. Log: {log}")
        return 0
    except LockHeld as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except (CaptureError, OSError, ValueError, subprocess.SubprocessError) as exc:
        job["retire"] = True
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
