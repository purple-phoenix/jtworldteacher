#!/usr/bin/env bash
# Transcribe each audio file in catalog/spaces/audio/ that lacks a matching transcript.
# Runs sequentially (whisper is GPU-bound, parallelizing on a single GPU hurts).
#
# Usage:
#   bash transcribe-pending.sh         # one pass over what's there now, then exit
#   bash transcribe-pending.sh --file <path> # one completed intake M4A
#   bash transcribe-pending.sh --watch # after each pass, check audio/.stop-transcriber
#                                      # only the flag requests a final pass
#                                      # otherwise sleep 10 seconds before the next pass
#
# Saved transcripts (see "Saving transcripts" in catalog/WORKFLOW.md, which
# also lists the limits): a BASE.txt or BASE.vtt that is already a regular
# file, empty or not, is left in place and only a missing one is made.
# Whisper writes into a new work folder under transcripts/.work/, and each
# missing file is added with a plain hard link (ln, not ln -f), which does
# not replace a file that already has that name.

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
# for the WAV and whisper's output. When the attempt ends, or the script
# exits through its EXIT trap, the folder is removed by the path mktemp gave,
# after one check that neither .work nor the folder is a symlink and that the
# folder has the device and inode it had when it was made. If that check
# fails, nothing is removed and the run reports it. rm -rf does not follow
# symlinks inside the folder. Other entries in .work are not removed by
# design: a folder left by a run killed with SIGKILL (which skips the trap)
# stays until a person empties .work. Removing the folder removes names, so
# a transcript already linked into place keeps its contents.

# Device and inode of a name, without following a final symlink (BSD or GNU).
if stat -c '%d' / >/dev/null 2>&1; then
  file_id() { stat -c '%d:%i' "$1" 2>/dev/null; }
else
  file_id() { stat -f '%d:%i' "$1" 2>/dev/null; }
fi

work=""
work_id=""
# Returns 1, removing nothing, when the folder is no longer the one we made.
remove_work() {
  local dir="$work" id="$work_id"
  work=""
  work_id=""
  [[ -n "$dir" ]] || return 0
  if [[ -L "$WORK_ROOT" || -L "$dir" || ! -d "$dir" || -z "$id" \
        || "$(file_id "$dir" || true)" != "$id" ]]; then
    echo "NOT REMOVED: $dir is no longer the work folder this run made; left as it is" >&2
    return 1
  fi
  rm -rf "$dir"
}
trap 'remove_work || true' EXIT

# --- Which final files an episode needs -------------------------------------
# Classifies a final name, type first: missing; full (a regular file with
# content); empty (a regular file of zero bytes); or bad (anything else: a
# directory, a symlink of any kind, a FIFO), whatever its size.
final_state() {
  if [[ -L "$1" ]]; then echo bad
  elif [[ ! -e "$1" ]]; then echo missing
  elif [[ ! -f "$1" ]]; then echo bad
  elif [[ -s "$1" ]]; then echo full
  else echo empty
  fi
}

empty_notice() {
  record_notice "$1 is empty, not replaced: remove it to have it transcribed"
}

# Sets need to the extensions whose final name is missing. An empty one is
# left and gets a notice. Returns 1 and records a failure when a final name
# is not a regular file at this check; the episode is then not transcribed.
need=""
check_finals() {
  local base="$1" final="$TRANSCRIPT_DIR/$1" ext
  need=""
  for ext in txt vtt; do
    case "$(final_state "$final.$ext")" in
      missing) need="$need $ext" ;;
      full) ;;  # has content: left as it is
      empty) empty_notice "$base.$ext" ;;
      *)
        record_failure "$base" "$base.$ext is not a regular file; left as it is"
        return 1 ;;
    esac
  done
}

transcribe_one() {
  local m4a="$1" base="$2" final="$TRANSCRIPT_DIR/$2" ext added="" kept="" missing="" done_msg=""

  if [[ -L "$WORK_ROOT" ]]; then
    record_failure "$base" "transcripts/.work is a symlink, not used; saved files unchanged"
    return 0
  fi
  if ! { mkdir -p "$WORK_ROOT" && work="$(mktemp -d "$WORK_ROOT/$$.XXXXXX")"; } 2>/dev/null; then
    work=""
    record_failure "$base" "could not create a work folder in transcripts/.work (is the transcripts folder writable?); saved files unchanged"
    return 0
  fi
  work_id="$(file_id "$work" || true)"

  echo "[$base] converting to 16kHz mono WAV"
  if ! ffmpeg -y -loglevel error -i "$m4a" -ar 16000 -ac 1 -c:a pcm_s16le "$work/audio.wav"; then
    record_failure "$base" "ffmpeg conversion"
  elif [[ ! -s "$work/audio.wav" ]]; then
    record_failure "$base" "ffmpeg output (missing or empty WAV)"
  else
    echo "[$base] transcribing (to add:$need)..."
    if ! whisper-cli -m "$MODEL" -f "$work/audio.wav" -mc 0 -otxt -ovtt -of "$work/out"; then
      record_failure "$base" "whisper-cli transcription"
    elif [[ ! -s "$work/out.txt" || ! -s "$work/out.vtt" ]]; then
      record_failure "$base" "whisper-cli output (missing or empty TXT/VTT)"
    else
      for ext in $need; do
        # Plain ln does not replace an existing file, so a regular file
        # saved meanwhile (by a person or another run) stays as it is.
        # Whatever ln says, the final name is then classified again: our
        # own file (the same inode) is "added", another regular file is
        # "kept" (with the notice if empty), and anything else is a saving
        # failure. A directory that appeared at the name gets our link
        # inside it from ln, and the run reports the failure.
        ln "$work/out.$ext" "$final.$ext" 2>/dev/null || true
        case "$(final_state "$final.$ext")" in
          full|empty)
            if [[ "$final.$ext" -ef "$work/out.$ext" ]]; then
              added="$added $ext"
            else
              kept="$kept $ext"
              [[ -s "$final.$ext" ]] || empty_notice "$base.$ext"
            fi ;;
          *) missing="$missing $ext" ;;
        esac
      done
      if [[ -n "$missing" ]]; then
        record_failure "$base" "saving TXT/VTT (could not add:$missing as a regular file)"
      else
        done_msg="[$base] done: added${added:- nothing}${kept:+; kept the file saved meanwhile for$kept}"
      fi
    fi
  fi
  # "done" is printed only after the work folder is removed.
  if remove_work; then
    [[ -z "$done_msg" ]] || echo "$done_msg"
  else
    record_failure "$base" "work folder clean-up (the folder or .work changed during the run; left as it is)"
  fi
}

process_one() {
  local m4a="$1" final_pass="${2:-false}" base failed
  base="$(basename "$m4a" .m4a)"

  for failed in "${failed_files[@]+"${failed_files[@]}"}"; do
    [[ "$failed" == "$base" ]] && return 0
  done
  # Nothing to do when both final names are regular files, empty or not.
  # When one is missing, only that one is made.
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

if [[ "${1:-}" == "--file" ]]; then
  audio="${2:-}"
  if [[ "${audio%/*}" != "$AUDIO_DIR" || "$audio" != *.m4a || ! -f "$audio" || -L "$audio" ]]; then
    echo "Expected a completed M4A directly under $AUDIO_DIR: $audio" >&2
    exit 1
  fi
  # Intake links the final name only after the downloader finishes.
  process_one "$audio" true
elif $watch_mode; then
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
