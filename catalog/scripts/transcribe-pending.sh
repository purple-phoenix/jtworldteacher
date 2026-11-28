#!/usr/bin/env bash
# Transcribe every audio file in catalog/spaces/audio/ that lacks a matching transcript.
# Runs sequentially (whisper is GPU-bound, parallelizing on a single GPU hurts).
#
# Usage:
#   bash transcribe-pending.sh         # process whatever's there now and exit
#   bash transcribe-pending.sh --watch # loop forever until killed; processes new files as they appear
#
# One rule keeps saved transcripts safe (see "Saving transcripts safely" in
# catalog/WORKFLOW.md): an existing BASE.txt or BASE.vtt, empty or not, is
# never replaced, truncated, moved or deleted by this script. It only creates
# a final name that does not exist yet. Whisper writes into a fresh work
# folder under transcripts/.work/, and each missing file is added with a hard
# link (ln, never ln -f), which either makes the whole file appear under its
# final name or, if that name exists by then, does nothing.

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
notices=()

record_failure() {
  failed_files+=("$1")
  failed_steps+=("$2")
  echo "[$1] FAILED: $2" >&2
}

# A notice is shown once per invocation and does not fail the run.
record_notice() {
  local seen
  for seen in "${notices[@]+"${notices[@]}"}"; do
    [[ "$seen" == "$1" ]] && return 0
  done
  notices+=("$1")
  echo "NOTICE: $1" >&2
}

# --- Work folders -----------------------------------------------------------
# Each episode attempt gets a new folder, .work/<pid>.XXXXXX, made by mktemp,
# so whisper and ffmpeg never write into a file that already exists. It holds
# the WAV and whisper's output. The attempt removes that one folder, by the
# exact path mktemp gave it, when it ends or the script exits. Nothing else in
# .work is ever removed, emptied or renamed, whatever its name: a folder left
# by a run that was killed (SIGKILL skips the exit trap) stays until a person
# empties .work. Removing our folder only removes names: a transcript already
# linked into place keeps its contents.

work=""
trap '[[ -z "$work" ]] || rm -rf "$work"' EXIT

# --- Which final files an episode needs -------------------------------------
# A final name that exists, empty or not, is never touched. Sets need to the
# extensions whose final name does not exist. An empty one is reported as a
# notice. Returns 1 when the episode must be left alone because a final name
# is not a plain file.
need=""
check_finals() {
  local base="$1" final="$TRANSCRIPT_DIR/$1" ext
  need=""
  for ext in txt vtt; do
    if [[ ! -e "$final.$ext" && ! -L "$final.$ext" ]]; then
      need="$need $ext"
    elif [[ -s "$final.$ext" ]]; then
      :  # has content: never touched
    elif [[ -f "$final.$ext" && ! -L "$final.$ext" ]]; then
      record_notice "$base.$ext is empty, not replaced: remove it to have it transcribed"
    else
      record_failure "$base" "$base.$ext is not a plain file; left as it is"
      return 1
    fi
  done
}

transcribe_one() {
  local m4a="$1" base="$2" final="$TRANSCRIPT_DIR/$2" ext added="" kept="" missing=""

  if [[ -L "$WORK_ROOT" ]]; then
    record_failure "$base" "transcripts/.work is a symlink, not used; saved files unchanged"
    return 0
  fi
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
        # Plain ln refuses an existing name, so a file made meanwhile (by a
        # person or another run) is kept exactly as it is.
        if ln "$work/out.$ext" "$final.$ext" 2>/dev/null; then
          added="$added $ext"
        elif [[ -e "$final.$ext" || -L "$final.$ext" ]]; then
          kept="$kept $ext"
        else
          missing="$missing $ext"
        fi
      done
      if [[ -n "$missing" ]]; then
        record_failure "$base" "saving TXT/VTT (could not add:$missing; saved files unchanged)"
      else
        echo "[$base] done: added${added:- nothing}${kept:+; kept the file saved meanwhile for$kept}"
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
  # Done means both final names exist, empty or not. Otherwise only the
  # missing one is made.
  check_finals "$base" || return 0
  [[ -n "$need" ]] || return 0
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

if (( ${#notices[@]} )); then
  echo "Notices (${#notices[@]}), not failures:" >&2
  for ((i=0; i<${#notices[@]}; i++)); do
    echo "  ${notices[$i]}" >&2
  done
fi

if (( ${#failed_files[@]} )); then
  echo "Transcription failures (${#failed_files[@]}):" >&2
  for ((i=0; i<${#failed_files[@]}; i++)); do
    echo "  ${failed_files[$i]}: ${failed_steps[$i]}" >&2
  done
  exit 1
fi
