#!/usr/bin/env bash
# Transcribe every audio file in catalog/spaces/audio/ that lacks a matching transcript.
# Runs sequentially (whisper is GPU-bound, parallelizing on a single GPU hurts).
#
# Usage:
#   bash transcribe-pending.sh         # process whatever's there now and exit
#   bash transcribe-pending.sh --watch # loop forever until killed; processes new files as they appear
#
# How a transcript is saved, and what a later run does after a crash, is
# described in "Saving transcripts safely" in catalog/WORKFLOW.md. In short,
# for an episode BASE every file lives in the transcripts folder, so the last
# step is always a rename inside one folder:
#   BASE.txt, BASE.vtt     the saved pair
#   .BASE.new.txt/.vtt     this attempt's output (whisper writes straight here)
#   .BASE.old.txt/.vtt     the last saved TXT or VTT that a new one replaced
#   .BASE.commit           checksums of the new pair, present only while the
#                          two renames are under way
#   .BASE.lock             symlink naming the run that is working on BASE
# Only .new files, .tmp files and the run's own lock are ever deleted, and
# only by the run holding the lock. The saved pair and the .old copies are
# only ever replaced by a rename, never removed.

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

record_failure() {
  failed_files+=("$1")
  failed_steps+=("$2")
  echo "[$1] FAILED: $2" >&2
}

# --- One run per episode ----------------------------------------------------
# The lock is a symlink whose target names its owner ("pid=N start=TIME").
# Creating a symlink either succeeds or fails because one exists, so two runs
# cannot both take it. A lock is stale when no running process has that pid
# and start time (pid alone could be reused). The lock is held from the
# completeness check through the end of the save.

proc_start() {  # start time of process $1, or nothing if it is not running
  local start
  # Fixed locale and time zone, so runs started differently agree on the text.
  start="$(LC_ALL=C TZ=UTC0 ps -o lstart= -p "$1" 2>/dev/null)" || start=""
  echo $start  # unquoted on purpose: squeezes the padding ps adds
}

self_id="pid=$$ start=$(proc_start $$)"
# Without start times every lock would look stale, so refuse to run.
[[ "$self_id" != *start= ]] || { echo "Cannot read process start times with ps"; exit 1; }
held_lock=""
lock_note=""

lock_alive() {  # is the run named by lock target $1 still running?
  local pid="${1#pid=}" start="${1#* start=}"
  pid="${pid%% *}"
  case "$pid" in ''|*[!0-9]*) return 1 ;; esac
  [[ -n "$start" && "$start" != "$1" && "$(proc_start "$pid")" == "$start" ]]
}

# Returns 0 when this run holds lock $1, 1 when another live run holds it,
# 2 when it cannot be created. Sets lock_note to say why.
take_lock() {
  local lock="$1" owner guard got=1
  if ln -s "$self_id" "$lock" 2>/dev/null; then
    held_lock="$lock"
    return 0
  fi
  if [[ ! -L "$lock" ]]; then
    lock_note="could not create $(basename "$lock") (is the transcripts folder writable?); saved files unchanged"
    return 2
  fi
  owner="$(readlink "$lock" 2>/dev/null)" || owner=""
  if lock_alive "$owner"; then
    lock_note="in use by another run (${owner%% start=*}); try again when it finishes"
    return 1
  fi
  # The owner is gone. Reclaim inside a short-lived guard folder, so two runs
  # cannot both remove the stale lock and one then remove the other's new one.
  # A guard older than a minute was left by a run killed while reclaiming.
  guard="$lock.reclaim"
  if ! mkdir "$guard" 2>/dev/null; then
    if [[ -z "$(find "$guard" -maxdepth 0 -mmin +1 2>/dev/null)" ]] ||
       ! rmdir "$guard" 2>/dev/null || ! mkdir "$guard" 2>/dev/null; then
      lock_note="in use by another run (it is taking over a stale lock); try again"
      return 1
    fi
  fi
  if [[ "$(readlink "$lock" 2>/dev/null)" == "$owner" ]]; then
    rm -f "$lock"
  fi
  if ln -s "$self_id" "$lock" 2>/dev/null; then
    held_lock="$lock"
    got=0
  fi
  rmdir "$guard" 2>/dev/null || true
  if (( got == 0 )); then
    echo "took over $(basename "$lock") from a run that is no longer running (${owner:-unknown})"
    return 0
  fi
  lock_note="in use by another run; try again when it finishes"
  return 1
}

release_lock() {
  if [[ -n "$held_lock" && "$(readlink "$held_lock" 2>/dev/null)" == "$self_id" ]]; then
    rm -f "$held_lock"
  fi
  held_lock=""
}

# Only a convenience: a lock left by a killed run is reclaimed as stale.
trap release_lock EXIT

# --- Saving a pair ----------------------------------------------------------

set_names() {  # file names for episode $1, shared by the functions below
  base="$1"
  final="$TRANSCRIPT_DIR/$base"
  new="$TRANSCRIPT_DIR/.$base.new"
  old="$TRANSCRIPT_DIR/.$base.old"
  marker="$TRANSCRIPT_DIR/.$base.commit"
  lock="$TRANSCRIPT_DIR/.$base.lock"
  # Working WAV beside the audio, under a hidden name, so a hand-made
  # BASE.wav is never touched. The audio folder is not tracked.
  wav="$AUDIO_DIR/.$base.transcribe.wav"
}

pair_complete() {  # both saved files present and non-empty, no save under way
  [[ -s "$final.txt" && -s "$final.vtt" && ! -e "$marker" ]]
}

pair_sums() {  # checksums of the pair with prefix $1
  cksum < "$1.txt" && cksum < "$1.vtt"
}

# Do the renames of a save whose marker exists. Safe to repeat: a .new file
# that is gone was already renamed. The file whose saved copy is non-empty is
# renamed first and the empty or missing one last, so until the very last
# rename the saved names never look like a complete pair. Returns 1 if a
# rename failed, 2 if the result does not match the marker's checksums.
finish_save() {
  local ext
  for ext in txt vtt; do
    [[ -s "$final.$ext" && -e "$new.$ext" ]] || continue
    mv -f "$new.$ext" "$final.$ext" || return 1
  done
  for ext in txt vtt; do
    [[ -e "$new.$ext" ]] || continue
    mv -f "$new.$ext" "$final.$ext" || return 1
  done
  [[ "$(pair_sums "$final" 2>/dev/null)" == "$(cat "$marker")" ]] || return 2
  sync
  rm -f "$marker"
}

# Replace the saved pair with the checked new pair. Returns 1 if it stopped
# before anything saved changed. Once the marker is written the next run
# finishes the save; then it returns 3 if a rename failed, 4 on a mismatch.
save_pair() {
  local ext
  # 1. Keep a copy of each non-empty saved file that is about to be replaced.
  for ext in txt vtt; do
    [[ -s "$final.$ext" ]] || continue
    cp -p "$final.$ext" "$old.$ext.tmp" || return 1
    cmp -s "$final.$ext" "$old.$ext.tmp" || return 1
    mv -f "$old.$ext.tmp" "$old.$ext" || return 1
    cmp -s "$final.$ext" "$old.$ext" || return 1
  done
  # 2. Write the marker: from here the save only goes forward.
  sync
  pair_sums "$new" > "$marker.tmp" || return 1
  mv -f "$marker.tmp" "$marker" || return 1
  sync
  # 3. The renames.
  finish_save || return $(( $? + 2 ))
}

# Clear up after an earlier run on this episode. Called with the lock held.
# Returns 1 if the episode still needs attention (already reported).
recover() {
  local status=0
  if [[ -e "$marker" ]]; then
    finish_save || status=$?
    case $status in
      0) echo "[$base] finished saving the transcript an earlier run had checked" ;;
      1) record_failure "$base" "saving TXT/VTT (rename failed; the next run finishes the save, nothing needs redoing)"; return 1 ;;
      *) record_failure "$base" "saving TXT/VTT (files do not match .$base.commit; check by hand, see WORKFLOW.md)"; return 1 ;;
    esac
  fi
  # Left by a run that was stopped: its WAV and, if it stopped before writing
  # its marker, its own half-written output.
  rm -f "$wav"
  [[ -e "$marker" ]] || rm -f "$new.txt" "$new.vtt" "$old.txt.tmp" "$old.vtt.tmp" "$marker.tmp"
  return 0
}

# Transcribe and save one episode. Called with the lock held.
transcribe_locked() {
  local m4a="$1" status
  recover || return 0
  pair_complete && return 0  # finished by recovery or by another run

  echo "[$base] converting to 16kHz mono WAV"
  if ! ffmpeg -y -loglevel error -i "$m4a" -ar 16000 -ac 1 -c:a pcm_s16le "$wav"; then
    record_failure "$base" "ffmpeg conversion"
  elif [[ ! -s "$wav" ]]; then
    record_failure "$base" "ffmpeg output (missing or empty WAV)"
  else
    echo "[$base] transcribing..."
    if ! whisper-cli -m "$MODEL" -f "$wav" -otxt -ovtt -of "$new"; then
      record_failure "$base" "whisper-cli transcription"
    elif [[ ! -s "$new.txt" || ! -s "$new.vtt" ]]; then
      record_failure "$base" "whisper-cli output (missing or empty TXT/VTT)"
    else
      status=0
      save_pair || status=$?
      case $status in
        0) echo "[$base] done: $base.txt and $base.vtt" ;;
        1) record_failure "$base" "saving TXT/VTT (could not keep a copy of the saved files; saved files unchanged)" ;;
        3) record_failure "$base" "saving TXT/VTT (rename failed; the next run finishes the save, nothing needs redoing)" ;;
        *) record_failure "$base" "saving TXT/VTT (files do not match .$base.commit; check by hand, see WORKFLOW.md)" ;;
      esac
    fi
  fi
  rm -f "$wav"
  # Unless a save is under way, the .new files are only this attempt's output.
  [[ -e "$marker" ]] || rm -f "$new.txt" "$new.vtt" "$old.txt.tmp" "$old.vtt.tmp" "$marker.tmp"
  return 0
}

process_one() {
  local m4a="$1" final_pass="${2:-false}" failed status base final new old marker lock wav
  set_names "$(basename "$m4a" .m4a)"

  for failed in "${failed_files[@]+"${failed_files[@]}"}"; do
    [[ "$failed" == "$base" ]] && return 0
  done
  pair_complete && return 0
  # Skip files that are likely still being written (mtime within last 5s).
  if ! $final_pass && [[ -n "$(find "$m4a" -newermt '-5 seconds' 2>/dev/null)" ]]; then
    if $watch_mode; then
      echo "[$base] still being written, skipping this pass"
    else
      record_failure "$base" "file readiness (modified within last 5 seconds; retry when complete)"
    fi
    return 0
  fi

  status=0
  take_lock "$lock" || status=$?
  if (( status == 1 )) && $watch_mode && ! $final_pass; then
    echo "[$base] $lock_note, skipping this pass"
    return 0
  elif (( status != 0 )); then
    record_failure "$base" "$lock_note"
    return 0
  fi
  transcribe_locked "$m4a"
  release_lock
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
