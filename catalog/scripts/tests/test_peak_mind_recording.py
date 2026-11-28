import argparse
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import align_local_track as aligner
import capture_live_space as capture
import prepare_peak_mind_kit as kit

SPACE_ID = "1PeakMindTest"
URL = f"https://x.com/i/spaces/{SPACE_ID}"


class CaptureTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.fake = self.root / "yt-dlp"
        self.fake.write_text(
            f"#!{sys.executable}\n"
            "import json\n"
            "from pathlib import Path\n"
            "folder = Path(__file__).parent\n"
            "count = folder / 'count'\n"
            "index = int(count.read_text()) if count.exists() else 0\n"
            "count.write_text(str(index + 1))\n"
            "items = json.loads((folder / 'sequence.json').read_text())\n"
            "assert '-J' in __import__('sys').argv\n"
            "assert '--ignore-no-formats-error' in __import__('sys').argv\n"
            "print(json.dumps(items[min(index, len(items)-1)]))\n"
        )
        self.fake.chmod(0o700)

    def sequence(self, *states, host="McCarthy_JT", released=None):
        (self.root / "sequence.json").write_text(json.dumps([
            {
                "id": SPACE_ID, "uploader_id": host, "title": "Offline Space",
                "live_status": state, "release_timestamp": released or time.time() - 20,
                "url": "https://example.invalid/live.m3u8", "protocol": "m3u8",
            } for state in states
        ]))

    def run_capture(self):
        with mock.patch.object(capture.signal, "signal"):
            return capture.main([
                URL, "--out-root", str(self.root), "--yt-dlp", str(self.fake), "--poll-seconds", "0.01",
            ])

    def status(self):
        return json.loads(next(self.root.glob("*/status.json")).read_text())

    def record_fixture(self, _url, folder, part, _deadline, _stopping):
        raw = (folder / part["filename"]).with_suffix(".ts")
        aligner.ffmpeg(
            "-v", "error", "-f", "lavfi", "-i", "sine=duration=0.5",
            "-c:a", "aac", "-f", "mpegts", str(raw),
        )
        part["ended_utc"] = capture.utc()
        part["capture_exit_code"] = 1 if self.drop else 0
        self.drop = False
        capture.finish_part(folder, part)

    def test_waits_then_captures_until_ended(self):
        self.sequence("is_upcoming", "is_live", "was_live")
        self.drop = False
        with mock.patch.object(capture, "record_part", side_effect=self.record_fixture):
            self.assertEqual(self.run_capture(), 0)
        status = self.status()
        self.assertEqual(status["final_state"], "ended")
        self.assertTrue(status["scheduled_start_utc"])
        self.assertTrue(status["actual_start_utc"])
        self.assertEqual([p["filename"] for p in status["parts"]], ["part-01.m4a"])
        self.assertAlmostEqual(status["parts"][0]["duration_seconds"], 0.5, delta=0.05)

    def test_drop_rechecks_and_resumes_in_second_part(self):
        self.sequence("is_live", "is_live", "was_live")
        self.drop = True
        with mock.patch.object(capture, "record_part", side_effect=self.record_fixture):
            self.assertEqual(self.run_capture(), 0)
        status = self.status()
        self.assertEqual([p["filename"] for p in status["parts"]], ["part-01.m4a", "part-02.m4a"])
        self.assertEqual(status["gaps"][0]["before"], "part-02.m4a")
        self.assertGreaterEqual(status["gaps"][0]["wall_seconds"], 0)
        self.assertIn("ffmpeg exited 1", status["errors"][0]["message"])

        scratch = self.root / "backup.m4a"
        metadata, evidence = kit.use_live_backup(
            next(self.root.glob("*/status.json")).parent, scratch, URL, SPACE_ID,
        )
        self.assertEqual(metadata["uploader_id"], "McCarthy_JT")
        self.assertEqual(len(evidence["parts"]), 2)
        self.assertAlmostEqual(capture.probe_duration(scratch), 1.0, delta=0.1)

        # join-backup skips a part that never became playable, as the kit does.
        status_path = next(self.root.glob("*/status.json"))
        status = json.loads(status_path.read_text())
        status["parts"][0]["duration_seconds"] = None
        status_path.write_text(json.dumps(status))
        joined = self.root / "joined.m4a"
        with mock.patch("sys.stdout"):
            self.assertEqual(kit.main(["join-backup", str(status_path.parent), URL, str(joined)]), 0)
        self.assertAlmostEqual(capture.probe_duration(joined), 0.5, delta=0.05)

        # A damaged part makes the join fail without leaving a file behind.
        status["parts"][0]["duration_seconds"] = 0.5
        status_path.write_text(json.dumps(status))
        (status_path.parent / "part-02.m4a").write_bytes(b"not audio")
        failed = self.root / "failed.m4a"
        with mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            self.assertEqual(kit.main(["join-backup", str(status_path.parent), URL, str(failed)]), 2)
        self.assertEqual(sorted(p.name for p in self.root.glob("*failed*")), [])

    def test_wrong_host_refused_without_creating_audio(self):
        self.sequence("is_live", host="SomeoneElse")
        self.assertEqual(self.run_capture(), 1)
        self.assertFalse(list(self.root.glob("*/status.json")))

    def test_repeated_lookup_stops_two_hours_after_scheduled_start(self):
        self.sequence("is_upcoming", released=time.time() - 7201)
        with mock.patch.object(capture, "record_part") as record:
            self.assertEqual(self.run_capture(), 1)
            record.assert_not_called()
        self.assertEqual(self.status()["final_state"], "start_timeout")

    def test_lock_keeps_second_run_from_even_resolving_metadata(self):
        self.sequence("is_live")
        with capture.space_lock(self.root, SPACE_ID):
            self.assertEqual(self.run_capture(), 1)
        self.assertFalse((self.root / "count").exists())

    def test_ended_without_capture_reports_failure(self):
        self.sequence("was_live")
        self.assertEqual(self.run_capture(), 1)
        self.assertEqual(self.status()["final_state"], "ended_no_audio")

    def test_launchd_run_removes_its_own_job_when_finished(self):
        # launchctl submit restarts a job on every exit; only a crash should rely on that.
        self.sequence("is_live", "was_live")
        self.drop = False
        label = f"com.peakmind.live.{SPACE_ID}"
        with mock.patch.object(capture, "record_part", side_effect=self.record_fixture), \
                mock.patch.object(capture, "retire_job") as retire, \
                mock.patch.object(capture.signal, "signal"):
            self.assertEqual(capture.main([
                URL, "--out-root", str(self.root), "--yt-dlp", str(self.fake),
                "--poll-seconds", "0.01", "--launchd-label", label,
            ]), 0)
        retire.assert_called_once_with(label)
        self.assertEqual(self.status()["final_state"], "ended")

    def test_launchd_run_removes_its_own_job_after_a_refusal(self):
        self.sequence("is_live", host="SomeoneElse")
        with mock.patch.object(capture, "retire_job") as retire:
            self.assertEqual(capture.main([
                URL, "--out-root", str(self.root), "--yt-dlp", str(self.fake),
                "--launchd-label", f"com.peakmind.live.{SPACE_ID}",
            ]), 1)
        retire.assert_called_once()

    def test_detach_submits_a_job_that_removes_itself(self):
        self.sequence("is_upcoming", released=time.time() + 600)
        real_run = capture.subprocess.run
        submitted = []

        def run(command, *args, **kwargs):
            if command[0] == "/bin/launchctl":
                submitted.append(command)
                return capture.subprocess.CompletedProcess(command, 0)
            return real_run(command, *args, **kwargs)

        with mock.patch.object(capture.subprocess, "run", side_effect=run):
            self.assertEqual(capture.main([
                URL, "--out-root", str(self.root), "--yt-dlp", str(self.fake), "--detach",
            ]), 0)
        self.assertEqual(len(submitted), 1)
        command = submitted[0]
        label = f"com.peakmind.live.{SPACE_ID}"
        self.assertEqual(command[command.index("-l") + 1], label)
        self.assertEqual(command[command.index("--launchd-label") + 1], label)
        deadline = float(command[command.index("--job-deadline") + 1])
        self.assertGreater(deadline, time.time() + 600 + 7200 + 6 * 3600)

    def test_launchd_run_keeps_the_active_job_when_the_lock_is_held(self):
        # A second invocation must not remove the job that is recording.
        self.sequence("is_live")
        with capture.space_lock(self.root, SPACE_ID), mock.patch.object(capture, "retire_job") as retire:
            self.assertEqual(capture.main([
                URL, "--out-root", str(self.root), "--yt-dlp", str(self.fake),
                "--launchd-label", f"com.peakmind.live.{SPACE_ID}",
            ]), 1)
        retire.assert_not_called()

    def test_unexpected_crash_leaves_the_job_for_launchd_to_restart(self):
        self.sequence("is_live")
        with mock.patch.object(capture, "capture", side_effect=RuntimeError("boom")), \
                mock.patch.object(capture, "retire_job") as retire:
            with self.assertRaises(RuntimeError):
                capture.main([
                    URL, "--out-root", str(self.root), "--yt-dlp", str(self.fake),
                    "--launchd-label", f"com.peakmind.live.{SPACE_ID}",
                ])
        retire.assert_not_called()

    def test_restart_after_the_job_deadline_keeps_saved_parts_and_retires(self):
        # A crash that repeats on every start stops at the deadline, and what was
        # saved stays usable as a backup.
        self.sequence("is_live")
        folder = self.root / f"2026-12-02-{SPACE_ID}"
        folder.mkdir()
        aligner.ffmpeg("-v", "error", "-f", "lavfi", "-i", "sine=duration=0.5", "-c:a", "aac", str(folder / "part-01.m4a"))
        status = {
            "space_id": SPACE_ID, "space_url": URL, "title": "t", "host": "McCarthy_JT",
            "scheduled_start_utc": None, "actual_start_utc": capture.utc(time.time() - 600),
            "parts": [{"filename": "part-01.m4a", "started_utc": capture.utc(), "ended_utc": None,
                       "duration_seconds": 0.5}],
            "gaps": [], "errors": [], "state": "is_live", "final_state": None,
            "yt_dlp": {"id": SPACE_ID, "title": "t", "uploader": "JT", "uploader_id": "McCarthy_JT",
                       "release_timestamp": time.time() - 600, "upload_date": "20261202"},
        }
        capture.save(folder, status)
        with mock.patch.object(capture, "retire_job") as retire:
            self.assertEqual(capture.main([
                URL, "--out-root", str(self.root), "--yt-dlp", str(self.fake),
                "--launchd-label", f"com.peakmind.live.{SPACE_ID}", "--job-deadline", str(time.time() - 1),
            ]), 1)
        retire.assert_called_once()
        self.assertEqual(json.loads((folder / "status.json").read_text())["final_state"], "failed")
        kit.use_live_backup(folder, self.root / "kept.m4a", URL, SPACE_ID)
        self.assertAlmostEqual(capture.probe_duration(self.root / "kept.m4a"), 0.5, delta=0.05)

    def test_launchd_run_removes_its_job_after_an_error_before_the_lock(self):
        blocker = self.root / "not-a-folder"
        blocker.write_text("x")
        with mock.patch.object(capture, "retire_job") as retire:
            self.assertEqual(capture.main([
                URL, "--out-root", str(blocker / "out"), "--yt-dlp", str(self.fake),
                "--launchd-label", f"com.peakmind.live.{SPACE_ID}",
            ]), 1)
        retire.assert_called_once()

    def test_launchd_label_must_match_the_space(self):
        with self.assertRaises(SystemExit):
            capture.main([URL, "--launchd-label", "com.peakmind.live.SomethingElse"])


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
            capture.probe_duration(self.aligned), capture.probe_duration(self.space), delta=0.001,
        )
        output = self.root / "final.m4a"
        loudness = aligner.mix(self.space, self.aligned, self.root, output, 9.123, 145.515)
        self.assertAlmostEqual(capture.probe_duration(output), 145.515 - 9.123, delta=0.001)
        self.assertAlmostEqual(loudness["space_lufs"], loudness["final_mix_lufs"], delta=0.5)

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
                self.assertAlmostEqual(capture.probe_duration(review / name), 75, delta=0.001)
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


if __name__ == "__main__":
    unittest.main()
