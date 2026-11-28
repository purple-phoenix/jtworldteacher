#!/usr/bin/env bash
# Transcribe every audio file in catalog/spaces/audio/ that lacks a matching transcript.
# Runs sequentially (whisper is GPU-bound, parallelizing on a single GPU hurts).
#
# Usage:
#   bash transcribe-pending.sh         # process whatever's there now and exit
#   bash transcribe-pending.sh --watch # loop forever until killed; processes new files as they appear

set -euo pipefail

CATALOG_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AUDIO_DIR="$CATALOG_ROOT/spaces/audio"
TRANSCRIPT_DIR="$CATALOG_ROOT/spaces/transcripts"
MODEL="${WHISPER_MODEL:-$HOME/.whisper-models/ggml-large-v3-turbo.bin}"
mkdir -p "$TRANSCRIPT_DIR"

[[ -f "$MODEL" ]] || { echo "Missing whisper model at $MODEL"; exit 1; }
for cmd in ffmpeg whisper-cli; do
  command -v "$cmd" >/dev/null || { echo "Missing: $cmd"; exit 1; }
done

watch_mode=false
[[ "${1:-}" == "--watch" ]] && watch_mode=true

# Indexed arrays keep this compatible with macOS Bash 3.2.
failed_files=()
failed_steps=()

# Remove the scratch folder of a run that is interrupted mid-file.
current_scratch=""
trap '[[ -z "$current_scratch" ]] || rm -rf "$current_scratch"' EXIT

record_failure() {
  failed_files+=("$1")
  failed_steps+=("$2")
  echo "[$1] FAILED: $2" >&2
}

# Move a complete new TXT/VTT pair from scratch folder $1 over the saved pair.
# If the second move fails, put back what was there before, so the episode is
# left exactly as it was. Returns 1 if nothing changed, 2 if putting a saved
# file back also failed (its copy is still in the scratch folder).
replace_pair() {
  local scratch="$1" base="$2" ext undo status=1
  for ext in txt vtt; do
    if [[ -e "$TRANSCRIPT_DIR/${base}.$ext" ]]; then
      cp -p "$TRANSCRIPT_DIR/${base}.$ext" "$scratch/saved.$ext" || return 1
    fi
  done
  for ext in txt vtt; do
    mv -f "$scratch/${base}.$ext" "$TRANSCRIPT_DIR/${base}.$ext" && continue
    for undo in txt vtt; do
      if [[ -e "$scratch/saved.$undo" ]]; then
        mv -f "$scratch/saved.$undo" "$TRANSCRIPT_DIR/${base}.$undo" || status=2
      elif [[ ! -e "$scratch/${base}.$undo" ]]; then
        # Only a file this run moved in, where nothing was saved before.
        rm -f "$TRANSCRIPT_DIR/${base}.$undo"
      fi
    done
    return "$status"
  done
}

process_one() {
  local m4a="$1" final_pass="${2:-false}" base scratch wav txt vtt failed status
  base="$(basename "$m4a" .m4a)"
  txt="$TRANSCRIPT_DIR/${base}.txt"
  vtt="$TRANSCRIPT_DIR/${base}.vtt"

  for failed in "${failed_files[@]+"${failed_files[@]}"}"; do
    [[ "$failed" == "$base" ]] && return 0
  done
  [[ -s "$txt" && -s "$vtt" ]] && return 0
  # Skip files that are likely still being written (mtime within last 5s).
  if ! $final_pass && [[ -n "$(find "$m4a" -newermt '-5 seconds' 2>/dev/null)" ]]; then
    if $watch_mode; then
      echo "[$base] still being written, skipping this pass"
    else
      record_failure "$base" "file readiness (modified within last 5 seconds; retry when complete)"
    fi
    return 0
  fi

  # All new output (WAV, TXT, VTT) goes to a scratch folder in the untracked
  # audio folder, on the same disk as the transcripts. Saved files are replaced
  # only once both new ones are complete, so a failed or partial retry changes
  # nothing.
  if ! scratch="$(mktemp -d "$AUDIO_DIR/.${base}.retry.XXXXXX")"; then
    record_failure "$base" "scratch folder (could not create; saved files unchanged)"
    return 0
  fi
  current_scratch="$scratch"
  wav="$scratch/${base}.wav"

  echo "[$base] converting to 16kHz mono WAV"
  if ! ffmpeg -y -loglevel error -i "$m4a" -ar 16000 -ac 1 -c:a pcm_s16le "$wav"; then
    record_failure "$base" "ffmpeg conversion"
  elif [[ ! -s "$wav" ]]; then
    record_failure "$base" "ffmpeg output (missing or empty WAV)"
  else
    echo "[$base] transcribing..."
    if ! whisper-cli -m "$MODEL" -f "$wav" -otxt -ovtt -of "$scratch/${base}"; then
      record_failure "$base" "whisper-cli transcription"
    elif [[ ! -s "$scratch/${base}.txt" || ! -s "$scratch/${base}.vtt" ]]; then
      record_failure "$base" "whisper-cli output (missing or empty TXT/VTT)"
    else
      status=0
      replace_pair "$scratch" "$base" || status=$?
      if (( status == 0 )); then
        echo "[$base] done: $(basename "$txt") and $(basename "$vtt")"
      elif (( status == 1 )); then
        record_failure "$base" "saving TXT/VTT (move failed; saved files unchanged)"
      else
        record_failure "$base" "saving TXT/VTT (move failed; saved copies kept in $scratch)"
        current_scratch=""
        return 0
      fi
    fi
  fi
  rm -rf "$scratch"
  current_scratch=""
}

run_pass() {
  local m4a
  for m4a in "$AUDIO_DIR"/*.m4a; do
    [[ -f "$m4a" ]] || continue
    process_one "$m4a" "${1:-false}"
  done
}

if $watch_mode; then
  echo "watcher: starting (use .stop-transcriber to finish)"
  while true; do
    run_pass
    if [[ -f "$AUDIO_DIR/.stop-transcriber" ]]; then
      echo "watcher: stop flag found, doing final pass and exiting"
      # Downloads have finished before the pipeline sets the flag. Completed
      # .m4a files may be fresh; do not silently skip them on the last pass.
      run_pass true
      rm -f "$AUDIO_DIR/.stop-transcriber"
      break
    fi
    sleep 10
  done
else
  run_pass
fi

if (( ${#failed_files[@]} )); then
  echo "Transcription failures (${#failed_files[@]}):" >&2
  for ((i=0; i<${#failed_files[@]}; i++)); do
    echo "  ${failed_files[$i]}: ${failed_steps[$i]}" >&2
  done
  exit 1
fi
