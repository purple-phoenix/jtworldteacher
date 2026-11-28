#!/usr/bin/env python3
"""Align a clean mic to the time of the same voice in a Space recording."""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import subprocess
import sys
from array import array
from pathlib import Path

RATE = 2000
FRAME = 80  # 40 ms energy envelope
WINDOW = 150  # Six seconds of coarse evidence
MAX_DRIFT_PPM = 150
MAX_RESIDUAL = 0.018


class AlignmentError(RuntimeError):
    pass


def ffmpeg(*args: str) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", *args], capture_output=True,
    )
    if result.returncode:
        raise AlignmentError(result.stderr.decode(errors="replace").strip())
    return result


def pcm(path: Path, start: float | None = None, duration: float | None = None) -> array:
    window = [] if start is None else ["-ss", f"{start:.6f}", "-t", f"{duration:.6f}"]
    result = ffmpeg(
        "-v", "error", "-xerror", *window, "-i", str(path), "-map", "0:a:0",
        "-ac", "1", "-ar", str(RATE), "-af", "highpass=f=170,lowpass=f=800",
        "-f", "s16le", "-",
    )
    audio = array("h", result.stdout)
    if sys.byteorder != "little":
        audio.byteswap()
    return audio


def envelope(audio: array) -> list[float]:
    return [
        math.log1p(sum(sample * sample for sample in audio[i:i + FRAME]) / (FRAME * 4096))
        for i in range(0, len(audio) - FRAME + 1, FRAME)
    ]


def centered(values) -> tuple[list[float], float]:
    average = statistics.mean(values)
    deviations = [value - average for value in values]
    return deviations, math.sqrt(sum(value * value for value in deviations))


def energy_candidates(local: list[float], space: list[float], frame: int,
                      first: int, last: int) -> list[int]:
    # Subsample the reference window but scan every possible lag. Normalizing
    # each candidate reduces sensitivity to X's level and the mic's gain.
    stride = 4
    reference, norm = centered(local[frame:frame + WINDOW:stride])
    if norm < 2:
        return []
    scores = []
    n = len(reference)
    for beginning in range(first, last + 1):
        target = space[beginning:beginning + WINDOW:stride]
        total = sum(target)
        variance = sum(v * v for v in target) - total * total / n
        if variance > 0:
            score = sum(a * b for a, b in zip(reference, target)) / (norm * math.sqrt(variance))
            if score >= 0.33:
                scores.append((score, beginning))
    peaks = []
    for _, beginning in sorted(scores, reverse=True):
        if all(abs(beginning - peak) > 6 for peak in peaks):
            peaks.append(beginning)
            if len(peaks) == 4:
                break
    return peaks


def waveform_peak(local: array, space: array, sample: int, guesses: list[int],
                  radius: int) -> tuple[int, float, float] | None:
    length = RATE * 4 // 5
    reference = local[sample:sample + length]
    if len(reference) != length:
        return None

    def score(at: int, stride: int) -> float:
        target = space[at:at + length:stride]
        power = sum(value * value for value in target)
        if not power:
            return 0.0
        return sum(a * b for a, b in zip(reference[::stride], target)) / (
            math.sqrt(power) * norms[stride]
        )

    norms = {
        stride: math.sqrt(sum(value * value for value in reference[::stride]))
        for stride in (1, 4)
    }
    if not all(norms.values()):
        return None
    coarse = {}
    for guess in guesses:
        for at in range(max(0, guess - radius), min(guess + radius, len(space) - length) + 1, 2):
            if at not in coarse:
                coarse[at] = score(at, 4)
    if not coarse:
        return None
    # Recompute near the strongest candidates at full sample precision.
    refined = {}
    for at in sorted(coarse, key=coarse.get, reverse=True)[:12]:
        for neighbor in range(max(0, at - 1), min(len(space) - length, at + 1) + 1):
            if neighbor not in refined:
                refined[neighbor] = score(neighbor, 1)
    peak = max(refined, key=refined.get)
    alternative = max(
        (value for at, value in coarse.items() if abs(at - peak) >= RATE * 0.015),
        default=0.0,
    )
    return peak, refined[peak], refined[peak] - alternative


def find_checkpoints(space: array, local: array, max_offset: float) -> list[dict]:
    space_energy, local_energy = envelope(space), envelope(local)
    frames = len(local_energy)
    max_lag = round(max_offset * RATE / FRAME)
    checkpoints = []
    # Sample throughout the show. High-variation windows are more informative
    # than quiet mic audio or a steady background hum.
    for region in range(12):
        start = frames * region // 12
        end = min(frames - WINDOW, frames * (region + 1) // 12)
        windows = range(start, end + 1, WINDOW // 2)
        ranked = sorted(windows, key=lambda n: statistics.pstdev(local_energy[n:n + WINDOW]), reverse=True)
        for frame in ranked[:4]:
            if checkpoints:
                # Search for the established voice near its expected offset.
                # A 2 s margin also lets a later discontinuity show up in the fit.
                previous_lag = round(checkpoints[-1]["offset_seconds"] * RATE / FRAME)
                margin = round((2 + frames * FRAME / RATE * MAX_DRIFT_PPM / 1e6) * RATE / FRAME)
                first, last = frame + previous_lag - margin, frame + previous_lag + margin
            else:
                first, last = frame - max_lag, frame + max_lag
            guesses = energy_candidates(
                local_energy, space_energy, frame, max(0, first), min(len(space_energy) - WINDOW, last),
            )
            if not guesses:
                continue
            # Center a waveform check on the loudest speech-sized slice.
            section = max(range(0, WINDOW - 20, 10),
                          key=lambda n: sum(local_energy[frame + n:frame + n + 20]))
            sample = (frame + section) * FRAME
            match = waveform_peak(
                local, space, sample, [(guess + section) * FRAME for guess in guesses], 3 * FRAME,
            )
            if match is not None:
                peak, correlation, margin = match
                if correlation >= 0.27 and margin >= 0.06:
                    checkpoints.append({
                        "local_seconds": sample / RATE, "space_seconds": peak / RATE,
                        "offset_seconds": (peak - sample) / RATE,
                        "correlation": correlation, "peak_margin": margin,
                    })
                    break
    return checkpoints


def estimate(space: array, local: array, max_offset: float) -> dict:
    points = find_checkpoints(space, local, max_offset)
    report = {
        "verdict": "refused", "checkpoints": points, "offset_seconds": None, "drift_ppm": None,
        "space_duration_seconds": len(space) / RATE, "local_duration_seconds": len(local) / RATE,
        "reason": "Fewer than four distinct speech checkpoints matched",
    }
    if len(points) < 4:
        return report
    # Estimate the initial line from the median of pairwise slopes, then
    # refit the consistent checkpoints by least squares.
    slopes = [
        (right["offset_seconds"] - left["offset_seconds"]) / (right["local_seconds"] - left["local_seconds"])
        for i, left in enumerate(points) for right in points[i + 1:]
        if right["local_seconds"] - left["local_seconds"] >= 10
    ]
    if not slopes:
        report["reason"] = "Speech checkpoints are too close together to measure drift"
        return report
    slope = statistics.median(slopes)
    offset = statistics.median(p["offset_seconds"] - p["local_seconds"] * slope for p in points)
    agreed = [p for p in points if abs(p["offset_seconds"] - offset - p["local_seconds"] * slope) <= MAX_RESIDUAL]
    if len(agreed) >= 4:
        slope, offset = statistics.linear_regression(
            [p["local_seconds"] for p in agreed], [p["offset_seconds"] for p in agreed],
        )
    for point in points:
        residual = point["offset_seconds"] - offset - point["local_seconds"] * slope
        point["residual_seconds"] = residual
        point["agrees"] = abs(residual) <= MAX_RESIDUAL
    agreed = [p for p in points if p["agrees"]]
    report.update(offset_seconds=offset, drift_ppm=slope * 1e6)
    report["reason"] = "Checkpoints disagree with a single clock offset and drift"
    if abs(slope) > MAX_DRIFT_PPM / 1e6 or len(agreed) < max(4, math.ceil(len(points) * 0.9)):
        return report
    overlap_start = max(0, -offset / (1 + slope))
    overlap_end = min(len(local) / RATE, (len(space) / RATE - offset) / (1 + slope))
    overlap = overlap_end - overlap_start
    if (
        overlap < 40
        or agreed[-1]["local_seconds"] - agreed[0]["local_seconds"] < overlap * 0.65
        or agreed[0]["local_seconds"] - overlap_start > overlap * 0.20
        or overlap_end - agreed[-1]["local_seconds"] > overlap * 0.20
    ):
        report["reason"] = "Matched speech does not cover enough of the shared timeline"
        return report
    report.update(verdict="accepted", reason="Independent speech checkpoints agree across the recording")
    return report


def align(space: Path, local: Path, output: Path, report_path: Path, max_offset: float = 900) -> dict:
    report = estimate(pcm(space), pcm(local), max_offset)
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if report["verdict"] != "accepted":
        raise AlignmentError(report["reason"])
    offset = report["offset_seconds"]
    drift = report["drift_ppm"] / 1e6
    # Use a 10x intermediate rate so asetrate quantization stays within 1 ppm.
    clock_rate = round(480000 / (1 + drift))
    shift = f"adelay={round(offset * 48000)}S" if offset >= 0 else f"atrim=start={-offset:.8f}"
    filters = f"aresample=480000,asetrate={clock_rate},aresample=48000,{shift},asetpts=PTS-STARTPTS,apad"
    ffmpeg(
        "-v", "error", "-xerror", "-n", "-i", str(local), "-map", "0:a:0", "-ac", "1",
        "-af", filters, "-t", f"{report['space_duration_seconds']:.6f}", "-c:a", "flac", str(output),
    )
    return report


def integrated_loudness(path: Path, start: float, duration: float) -> float:
    result = ffmpeg(
        "-nostats", "-ss", f"{start:.6f}", "-t", f"{duration:.6f}", "-i", str(path),
        "-map", "0:a:0", "-af", "ebur128", "-f", "null", "-",
    )
    values = re.findall(rb"I:\s*(-?\d+(?:\.\d+)?) LUFS", result.stderr)
    if not values or float(values[-1]) <= -70:
        raise AlignmentError(f"Could not measure program loudness in {path.name}")
    return float(values[-1])


OFF_AIR_WINDOW = 25  # 1 s of 40 ms frames
OFF_AIR_CONTEXT = 50  # 2 s of envelope compared around each window
OFF_AIR_CORRELATION = 0.35
MAX_OFF_AIR_INTERVALS = 400


def off_air_intervals(space: Path, aligned: Path, start: float, end: float) -> list[tuple[float, float]]:
    """Where Matt's mic has speech that is not in the Space (he was muted or off air).

    Returns intervals in seconds from `start`. The mix mutes the clean mic there,
    so only what went out on the Space can reach the episode; the Space audio
    itself stays, unducked.
    """
    duration = end - start
    space_energy = envelope(pcm(space, start, duration))
    local_energy = envelope(pcm(aligned, start, duration))
    frames = min(len(space_energy), len(local_energy))
    if frames < OFF_AIR_CONTEXT:
        return []
    floor = sorted(local_energy[:frames])[frames // 5]
    active = [value > floor + 1.5 for value in local_energy[:frames]]
    muted = []
    for first in range(0, frames - OFF_AIR_WINDOW + 1, OFF_AIR_WINDOW // 2):
        if sum(active[first:first + OFF_AIR_WINDOW]) < OFF_AIR_WINDOW * 0.3:
            continue
        middle = first + OFF_AIR_WINDOW // 2
        low = max(0, min(middle - OFF_AIR_CONTEXT // 2, frames - OFF_AIR_CONTEXT))
        local_part, local_norm = centered(local_energy[low:low + OFF_AIR_CONTEXT])
        space_part, space_norm = centered(space_energy[low:low + OFF_AIR_CONTEXT])
        if not local_norm or not space_norm:
            correlation = 0.0
        else:
            correlation = sum(a * b for a, b in zip(local_part, space_part)) / (local_norm * space_norm)
        if correlation < OFF_AIR_CORRELATION:
            begin = max(0.0, first * FRAME / RATE - 0.25)
            finish = min(duration, (first + OFF_AIR_WINDOW) * FRAME / RATE + 0.25)
            if muted and begin <= muted[-1][1]:
                muted[-1] = (muted[-1][0], finish)
            else:
                muted.append((begin, finish))
    if len(muted) > MAX_OFF_AIR_INTERVALS:
        raise AlignmentError("Matt's recording differs from the Space too often to mix safely")
    return muted


def mix(space: Path, aligned: Path, work: Path, output: Path, start: float, end: float) -> dict:
    duration = end - start
    unmastered = work / "mix.wav"
    # ffmpeg's -n exits 0 without writing when a file exists, so a stale file
    # would be used silently. Insist on fresh paths.
    if unmastered.exists() or output.exists():
        raise AlignmentError("Mix work file or output already exists")
    muted = off_air_intervals(space, aligned, start, end)
    mute = ""
    if muted:
        windows = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in muted)
        mute = f"volume=0:enable='{windows}',"
    # Mute the clean mic wherever it was not on air, gate its floor, duck the
    # Space with that keyed signal, then add the same clean voice. Where the
    # mic is muted the Space is not ducked, so the episode keeps what aired.
    # The first input fixes amix's timeline.
    graph = (
        f"[1:a:0]apad,{mute}highpass=f=85,agate=threshold=0.012:ratio=12:attack=4:release=100,"
        "asplit=2[key][voice];"
        "[0:a:0][key]sidechaincompress=threshold=0.018:ratio=12:attack=5:release=130[ducked];"
        "[ducked][voice]amix=inputs=2:duration=first:normalize=0,apad[out]"
    )
    seek = ["-ss", f"{start:.6f}"]
    ffmpeg(
        "-v", "error", "-xerror", "-n", *seek, "-i", str(space), *seek, "-i", str(aligned),
        "-filter_complex", graph, "-map", "[out]", "-t", f"{duration:.6f}", "-c:a", "pcm_f32le", "-rf64", "auto", str(unmastered),
    )
    reference = integrated_loudness(space, start, duration)
    mixed = integrated_loudness(unmastered, 0, duration)
    gain = reference - mixed
    ffmpeg(
        "-v", "error", "-xerror", "-n", "-i", str(unmastered), "-t", f"{duration:.6f}",
        "-af", f"volume={gain:.2f}dB,alimiter=limit=0.90:latency=1:level=false",
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(output),
    )
    return {"space_lufs": reference, "pre_gain_mix_lufs": mixed, "gain_db": gain,
            "final_mix_lufs": integrated_loudness(output, 0, duration),
            "off_air_muted": [[round(a, 3), round(b, 3)] for a, b in muted]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("space", type=Path)
    parser.add_argument("local", type=Path)
    parser.add_argument("aligned", type=Path)
    parser.add_argument("report", type=Path)
    parser.add_argument("--max-offset", type=float, default=900, help="maximum initial offset in seconds")
    args = parser.parse_args()
    if not math.isfinite(args.max_offset) or args.max_offset <= 0:
        parser.error("--max-offset must be positive and finite")
    paths = [args.space, args.local, args.aligned, args.report]
    if len({path.resolve() for path in paths}) != len(paths) or any(path.exists() for path in paths[2:]):
        parser.error("Inputs and outputs must be distinct, and output paths must be new")
    try:
        align(args.space, args.local, args.aligned, args.report, args.max_offset)
        return 0
    except (AlignmentError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
