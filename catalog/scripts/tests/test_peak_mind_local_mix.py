import argparse
import json
import os
import pty
import selectors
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

# Reset terminal signals before exec so an inherited SIG_IGN from a background
# shell cannot make bash ignore its signal traps.
_PTY_LAUNCHER = (
    "import fcntl, os, signal, sys, termios\n"
    "fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
    "os.tcsetpgrp(0, os.getpgrp())\n"
    "for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):\n"
    "    signal.signal(sig, signal.SIG_DFL)\n"
    "os.execv(sys.argv[1], sys.argv[1:])\n"
)


def _group_has_live_process(pgid: int) -> bool:
    # On macOS, killpg(pgid, 0) succeeds while any live process remains in pgid
    # (even if the leader is an unreaped zombie) and raises PermissionError or
    # ProcessLookupError once no live process remains in the group.
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _terminate_process_group(proc: subprocess.Popen, grace_seconds: float = 0.5) -> None:
    if proc.returncode is not None:
        return
    pgid = proc.pid
    # Keep proc unreaped while signaling pgid so the kernel cannot reuse pgid
    # even if the shell exits on SIGTERM while a same-group child stays alive.
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass
    deadline = time.monotonic() + grace_seconds
    while _group_has_live_process(pgid) and time.monotonic() < deadline:
        time.sleep(0.02)
    if _group_has_live_process(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        kill_deadline = time.monotonic() + 2.0
        while _group_has_live_process(pgid) and time.monotonic() < kill_deadline:
            time.sleep(0.02)
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


def probe_duration(path: Path) -> float:
    result = subprocess.run(
        ["/opt/homebrew/bin/ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    )
    return float(result.stdout)


class RecorderTests(unittest.TestCase):
    def test_records_and_copies_with_a_verified_hash(self):
        # The real microphone is replaced by ffmpeg's tone generator; the
        # finalize, verify and copy path is the same one Matt's run uses.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            result = subprocess.run(
                [str(SCRIPTS / "record_local_mic.sh"), "--test-source", "sine=frequency=440:duration=3",
                 "--out-root", str(root / "local"), "--destination", str(root / "mini")],
                capture_output=True, text=True, timeout=60,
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

    def run_command_in_terminal(
        self,
        command: list[str],
        stop,
        *,
        ready_text: str | None = None,
        start_timeout: float = 10.0,
        run_seconds: float = 0.0,
        stop_timeout: float = 15.0,
    ) -> tuple[int, str]:
        # Spawn with openpty + Popen rather than pty.fork() to avoid Python 3.13
        # multi-threaded fork warnings, and use PollSelector instead of select()
        # so the harness still works when more than 1,024 descriptors are open.
        master_fd, slave_fd = pty.openpty()
        selector = selectors.PollSelector()
        proc: subprocess.Popen | None = None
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
                # macOS returns b"" at PTY slave EOF instead of raising EIO.
                eof = True
                return False
            output.extend(chunk)
            return True

        try:
            selector.register(master_fd, selectors.EVENT_READ)
            try:
                proc = subprocess.Popen(
                    [sys.executable, "-c", _PTY_LAUNCHER, *command],
                    stdin=slave_fd,
                    stdout=slave_fd,
                    stderr=slave_fd,
                    start_new_session=True,
                    close_fds=True,
                )
            finally:
                os.close(slave_fd)

            if ready_text is not None:
                ready_bytes = ready_text.encode()
                start_deadline = time.monotonic() + start_timeout
                while ready_bytes not in output:
                    remaining = start_deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    if not read_chunk(min(0.1, remaining)):
                        if proc.poll() is not None:
                            break
                        if eof:
                            time.sleep(min(0.05, remaining))
                if ready_bytes not in output:
                    text = output.decode(errors="replace")
                    if proc.poll() is not None:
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
                    if remaining <= 0 or proc.poll() is not None:
                        break
                    if not read_chunk(min(0.1, remaining)) and eof:
                        time.sleep(min(0.05, remaining))

            if proc.poll() is None:
                stop(proc.pid, master_fd)
                stop_deadline = time.monotonic() + stop_timeout
                while proc.poll() is None:
                    remaining = stop_deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    if not read_chunk(min(0.1, remaining)) and eof:
                        time.sleep(min(0.05, remaining))
                if proc.poll() is None:
                    text = output.decode(errors="replace")
                    raise TimeoutError(
                        f"Terminal child pid {proc.pid} did not exit within {stop_timeout:.1f}s "
                        f"after stop; output: {text!r}"
                    )

            drain_deadline = time.monotonic() + 0.5
            while not eof and time.monotonic() < drain_deadline:
                if not read_chunk(min(0.05, drain_deadline - time.monotonic())):
                    break

            return proc.returncode, output.decode(errors="replace")
        finally:
            try:
                if proc is not None and proc.returncode is None:
                    _terminate_process_group(proc)
            finally:
                selector.close()
                os.close(master_fd)

    def run_in_terminal(self, root: Path, stop) -> tuple[int, str]:
        # A real pseudo-terminal, so Ctrl-C goes to the foreground process
        # group exactly as it does in Terminal.app.
        script = str(SCRIPTS / "record_local_mic.sh")
        return self.run_command_in_terminal(
            [script, "--test-source", "sine=frequency=440:duration=60",
             "--out-root", str(root / "local"), "--destination", str(root / "mini")],
            stop,
            ready_text="Wear headphones",
            run_seconds=2.5,
            stop_timeout=15.0,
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
                    code, output = self.run_command_in_terminal(
                        ["/bin/bash", "-c", script],
                        stop,
                        ready_text="READY",
                        stop_timeout=5.0,
                    )
                finally:
                    signal.signal(sig, previous)
                self.assertEqual(code, 0, output)
                self.assertIn(expected, output)

    def test_terminal_harness_times_out_clearly_on_unresponsive_child(self):
        script = 'trap "" HUP; echo READY; /bin/sleep 60 & spid=$!; wait "$spid"'
        started = time.monotonic()
        with self.assertRaisesRegex(TimeoutError, r"did not exit within 0\.5s.*READY"):
            self.run_command_in_terminal(
                ["/bin/bash", "-c", script],
                lambda pid, _fd: os.kill(pid, signal.SIGHUP),
                ready_text="READY",
                stop_timeout=0.5,
            )
        self.assertLess(time.monotonic() - started, 5.0)

    def test_terminal_harness_kills_same_group_child_when_shell_exits_on_term(self):
        """Timeout cleanup empties the recorder shell's process group even when
        the shell exits on SIGTERM while a child in the same group ignores it.

        Known gap: in catalog/scripts/record_local_mic.sh, set -m starts ffmpeg
        and caffeinate in separate process groups outside the shell's group, so
        timeout cleanup here does not stop ffmpeg or caffeinate if they stall.
        """
        script = (
            'trap "" HUP; '
            'trap "" TERM; '
            '/bin/sleep 60 & '
            'spid=$!; '
            'printf "%s\\n" "$spid" > "$1"; '
            'trap "exit 0" TERM; '
            'echo READY; '
            'wait "$spid"'
        )
        with tempfile.TemporaryDirectory() as folder:
            pid_file = Path(folder) / "child.pid"
            pgid: int | None = None

            def send_hup(pid, _fd):
                nonlocal pgid
                pgid = pid
                os.kill(pid, signal.SIGHUP)

            try:
                started = time.monotonic()
                with self.assertRaisesRegex(TimeoutError, r"did not exit within 0\.4s.*READY"):
                    self.run_command_in_terminal(
                        ["/bin/bash", "-c", script, "_", str(pid_file)],
                        send_hup,
                        ready_text="READY",
                        stop_timeout=0.4,
                    )
                self.assertLess(time.monotonic() - started, 5.0)
                child_pid = int(pid_file.read_text().strip())
                with self.assertRaises(ProcessLookupError):
                    os.kill(child_pid, 0)
                self.assertIsNotNone(pgid)
                with self.assertRaises(ProcessLookupError):
                    os.killpg(pgid, 0)
            finally:
                if pid_file.exists():
                    try:
                        os.kill(int(pid_file.read_text().strip()), signal.SIGKILL)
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
