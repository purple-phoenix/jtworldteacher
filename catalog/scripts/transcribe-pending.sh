#!/usr/bin/env bash
# Transcribe every audio file in catalog/spaces/audio/ that lacks a matching transcript.
# Runs sequentially (whisper is GPU-bound, parallelizing on a single GPU hurts).
#
# Usage:
#   bash transcribe-pending.sh         # process whatever's there now and exit
#   bash transcribe-pending.sh --watch # loop forever until killed; processes new files as they appear
#
# One rule keeps saved transcripts safe (see "Saving transcripts safely" in
# catalog/WORKFLOW.md): a non-empty BASE.txt or BASE.vtt is never replaced,
# truncated, moved or deleted by this script. It only creates a final file
# that is missing or empty. Whisper writes into a fresh work folder under
# transcripts/.work/, and each missing file is added with a hard link, which
# either makes the whole file appear under its final name or does nothing.

set -euo pipefail

CATALOG_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AUDIO_DIR="$CATALOG_ROOT/spaces/audio"
TRANSCRIPT_DIR="$CATALOG_ROOT/spaces/transcripts"
WORK_ROOT="$TRANSCRIPT_DIR/.work"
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

record_failure() {
  failed_files+=("$1")
  failed_steps+=("$2")
  echo "[$1] FAILED: $2" >&2
}

# --- Work folders -----------------------------------------------------------
# Each episode attempt gets a new folder, .work/<pid>.XXXXXX, made by mktemp,
# so whisper and ffmpeg never write into a file that already exists. It holds
# the WAV and whisper's output and is removed when the attempt ends. A folder
# left by a run that was killed is removed by the next run. Removing one only
# removes names: a transcript already linked into place keeps its contents.

work=""
trap '[[ -z "$work" ]] || rm -rf "$work"' EXIT

remove_dead_work() {
  local dir pid
  [[ -d "$WORK_ROOT" && ! -L "$WORK_ROOT" ]] || return 0
  for dir in "$WORK_ROOT"/*; do
    [[ -d "$dir" && ! -L "$dir" ]] || continue
    pid="${dir##*/}"
    pid="${pid%%.*}"
    case "$pid" in ''|*[!0-9]*) continue ;; esac
    kill -0 "$pid" 2>/dev/null || rm -rf "$dir" 2>/dev/null || true
  done
}

# --- Adding a missing transcript file ---------------------------------------

# Is $1 a final file this script may create: missing, or a plain empty file?
may_create() {
  [[ ! -e "$1" && ! -L "$1" ]] || [[ -f "$1" && ! -L "$1" && ! -s "$1" ]]
}

# Give the finished file $1 the final name $2, unless $2 has content by now.
# ln fails if $2 exists, so a file made meanwhile (by a person or another
# run) is kept. An empty $2 is replaced with ln -f.
add_final() {
  if [[ ! -e "$2" && ! -L "$2" ]]; then
    ln "$1" "$2" 2>/dev/null || true
  elif may_create "$2"; then
    ln -f "$1" "$2" 2>/dev/null || true
  fi
}

transcribe_one() {
  local m4a="$1" base="$2" final="$TRANSCRIPT_DIR/$2" ext need=""
  for ext in txt vtt; do
    if [[ -s "$final.$ext" ]]; then
      :  # has content: never touched
    elif may_create "$final.$ext"; then
      need="$need $ext"
    else
      record_failure "$base" "$base.$ext is not a plain file; left as it is"
      return 0
    fi
  done

  if ! { mkdir -p "$WORK_ROOT" && work="$(mktemp -d "$WORK_ROOT/$$.XXXXXX")"; } 2>/dev/null; then
    work=""
    record_failure "$base" "could not create a work folder in transcripts/.work (is the transcripts folder writable?); saved files unchanged"
    return 0
  fi

  echo "[$base] converting to 16kHz mono WAV"
  if ! ffmpeg -y -loglevel error -i "$m4a" -ar 16000 -ac 1 -c:a pcm_s16le "$work/audio.wav"; then
    record_failure "$base" "ffmpeg conversion"
  elif [[ ! -s "$work/audio.wav" ]]; then
    record_failure "$base" "ffmpeg output (missing or empty WAV)"
  else
    echo "[$base] transcribing (to add:$need)..."
    if ! whisper-cli -m "$MODEL" -f "$work/audio.wav" -otxt -ovtt -of "$work/out"; then
      record_failure "$base" "whisper-cli transcription"
    elif [[ ! -s "$work/out.txt" || ! -s "$work/out.vtt" ]]; then
      record_failure "$base" "whisper-cli output (missing or empty TXT/VTT)"
    else
      for ext in $need; do
        add_final "$work/out.$ext" "$final.$ext"
      done
      if [[ -s "$final.txt" && -s "$final.vtt" ]]; then
        echo "[$base] done: added$need"
      else
        record_failure "$base" "saving TXT/VTT (could not add the missing file; saved files unchanged)"
      fi
    fi
  fi
  rm -rf "$work"
  work=""
}

process_one() {
  local m4a="$1" final_pass="${2:-false}" base failed
  base="$(basename "$m4a" .m4a)"

  for failed in "${failed_files[@]+"${failed_files[@]}"}"; do
    [[ "$failed" == "$base" ]] && return 0
  done
  [[ -s "$TRANSCRIPT_DIR/$base.txt" && -s "$TRANSCRIPT_DIR/$base.vtt" ]] && return 0
  # Skip files that are likely still being written (mtime within last 5s).
  if ! $final_pass && [[ -n "$(find "$m4a" -newermt '-5 seconds' 2>/dev/null)" ]]; then
    if $watch_mode; then
      echo "[$base] still being written, skipping this pass"
    else
      record_failure "$base" "file readiness (modified within last 5 seconds; retry when complete)"
    fi
    return 0
  fi
  transcribe_one "$m4a" "$base"
}

remove_dead_work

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
