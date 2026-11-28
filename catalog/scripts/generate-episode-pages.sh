#!/usr/bin/env bash
# Generate site/src/content/episodes/<slug>.md for each audio file that
# doesn't already have a site episode page. Pulls metadata from:
#   - the audio file (size, duration via ffprobe)
#   - the catalog/posts/<slug>-space.md stub (title, space_id, space_url)
#
# A regular file already at the page's name, or a page found for the same
# Space (see below), is left as it is and the episode is skipped. Anything
# else at that name (a directory, a symlink, a FIFO) is reported as a failure
# for that episode, nothing is written for it, the other episodes go on, and
# the run exits 1 at the end. The checks come before the write, not at the
# moment of it: see "Limits" in catalog/WORKFLOW.md.

set -euo pipefail

CATALOG_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SITE_ROOT="$(cd "$CATALOG_ROOT/../site" && pwd)"
AUDIO_DIR="$CATALOG_ROOT/spaces/audio"
POSTS_DIR="$CATALOG_ROOT/posts"
EPISODES_DIR="$SITE_ROOT/src/content/episodes"
R2_DOMAIN="https://media.jtworldteacher.com"

mkdir -p "$EPISODES_DIR"

frontmatter_get() {
  # $1 = file, $2 = key. Prints the first line anywhere in the file (not
  # only the frontmatter) that starts with the key, minus the key and one
  # pair of surrounding double quotes. Used for space_title and space_url.
  grep -E "^${2}:" "$1" 2>/dev/null | head -1 | sed -E "s/^${2}:[[:space:]]*//; s/^\"//; s/\"$//"
}

# Reads one value from the YAML frontmatter ($1 = file, $2 = key). Used for
# spaceId, spaceUrl and audioUrl on pages and space_id on catalog posts.
# The frontmatter is the block from a first line of --- to the next line of
# ---; lines after it (the body, code fences, examples) are not read. The
# key starts its line; the value may be bare, in 'single' or in "double"
# quotes, with spaces around it and a trailing # comment. A file with no
# frontmatter, no closing ---, or no such key gives nothing. This is a
# subset of YAML: see "Limits" in catalog/WORKFLOW.md for what it does not
# read.
frontmatter_id() {
  awk -v key="$2" '
    { sub(/\r$/, "") }
    NR == 1 { if ($0 != "---") exit; next }
    $0 == "---" { if (found) print id; exit }
    found { next }
    index($0, key) == 1 {
      v = substr($0, length(key) + 1)
      if (v !~ /^[ \t]*:/) next
      sub(/^[ \t]*:[ \t]*/, "", v)
      q = substr(v, 1, 1)
      if (q == "\"" || q == "\047") {
        rest = substr(v, 2); e = index(rest, q)
        if (e == 0) next
        val = substr(rest, 1, e - 1); after = substr(rest, e + 1)
      } else {
        val = v; after = ""
        sub(/[ \t]+#.*$/, "", val); sub(/[ \t]+$/, "", val)
        if (val ~ /^#/ || val ~ /^[|>]/) val = ""
      }
      if (after !~ /^[ \t]*(#.*)?$/) next
      if (val != "") { id = val; found = 1 }
    }
  ' "$1" 2>/dev/null || true
}

PATH="${EPISODE_TOOL_PATH:-/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin}"
created=0
skipped_existing=0
skipped_missing_stub=0
# Indexed arrays keep this compatible with macOS Bash 3.2.
failed_files=()
failed_steps=()

record_failure() {
  failed_files+=("$1")
  failed_steps+=("$2")
  echo "  ! [$1] FAILED: $2" >&2
}

# The Space ID at the end of a Space URL (query, fragment and a trailing
# slash removed), for example 1yoJMokRVDkKQ from
# https://x.com/i/spaces/1yoJMokRVDkKQ?s=20.
url_space_id() {
  local u="${1%%\?*}"
  u="${u%%#*}"
  u="${u%/}"
  printf '%s' "${u##*/}"
}

for m4a in "$AUDIO_DIR"/*.m4a; do
  [[ -f "$m4a" ]] || continue
  base="$(basename "$m4a" .m4a)"
  date_iso="${base:0:10}"
  episode_md="$EPISODES_DIR/${base}.md"
  stub="$POSTS_DIR/${base}-space.md"

  # The exact page name is checked first: a regular file there is kept and
  # the episode skipped; anything else there is this episode's failure.
  if [[ -L "$episode_md" || ( -e "$episode_md" && ! -f "$episode_md" ) ]]; then
    record_failure "$base" "${base}.md exists but is not a regular file; nothing written, left as it is"
    continue
  fi
  if [[ -f "$episode_md" ]]; then
    skipped_existing=$((skipped_existing+1))
    continue
  fi

  # Another page is kept, and no page made, when it is this Space: it has
  # the same spaceId, or it has the same date and no spaceId we can read
  # (it might be this Space, as on main), or it has the same date and a
  # different spaceId but its spaceUrl names this Space or its audioUrl is
  # this audio file (a mistyped ID: the run prints a notice). A same-day page
  # with a different spaceId and neither URL pointing here is taken to be
  # another Space, so two Spaces on one day each get a page. Without a
  # space_id in the catalog post, any same-day page counts.
  space_id=""
  [[ ! -f "$stub" ]] || space_id="$(frontmatter_id "$stub" 'space_id')"
  audio_url="${R2_DOMAIN}/episodes/${base}.m4a"
  matched=false
  for existing in "$EPISODES_DIR"/*.md; do
    [[ -f "$existing" ]] || continue
    existing_id="$(frontmatter_id "$existing" 'spaceId')"
    if [[ -n "$space_id" && "$existing_id" == "$space_id" ]]; then
      matched=true
      break
    fi
    [[ "$(basename "$existing")" == "${date_iso}-"* ]] || continue
    if [[ -z "$space_id" || -z "$existing_id" ]]; then
      matched=true
      break
    fi
    existing_space_url="$(frontmatter_id "$existing" 'spaceUrl')"
    if [[ ( -n "$existing_space_url" && "$(url_space_id "$existing_space_url")" == "$space_id" ) \
          || "$(frontmatter_id "$existing" 'audioUrl')" == "$audio_url" ]]; then
      echo "  NOTICE: [${base}] $(basename "$existing") is this recording (its spaceUrl or audioUrl) but has spaceId \"${existing_id}\", not \"${space_id}\"; kept, please correct its spaceId" >&2
      matched=true
      break
    fi
  done
  if $matched; then
    skipped_existing=$((skipped_existing+1))
    continue
  fi

  if [[ ! -f "$stub" ]]; then
    echo "  ! [${base}] stub catalog post missing, skipping"
    skipped_missing_stub=$((skipped_missing_stub+1))
    continue
  fi

  title="$(frontmatter_get "$stub" 'space_title')"
  space_url="$(frontmatter_get "$stub" 'space_url')"
  bytes="$(stat -f "%z" "$m4a")"
  secs="$(ffprobe -i "$m4a" -show_entries format=duration -v quiet -of csv="p=0" 2>/dev/null | cut -d. -f1)"
  hh=$((secs/3600)); mm=$(((secs%3600)/60)); ss=$((secs%60))
  duration=$(printf "%d:%02d:%02d" "$hh" "$mm" "$ss")

  pretty_date=$(date -j -f "%Y-%m-%d" "$date_iso" "+%B %-d, %Y" 2>/dev/null || echo "$date_iso")

  if ! cat > "$episode_md" <<EOF
---
title: "$(echo "$title" | sed 's/"/\\"/g')"
pubDate: ${date_iso}
description: "Originally aired as an X Space on ${pretty_date}. Detailed show notes coming."
audioUrl: "${R2_DOMAIN}/episodes/${base}.m4a"
audioLength: ${bytes}
audioType: "audio/mp4"
duration: "${duration}"
durationSeconds: ${secs}
episodeType: "full"
explicit: false
draft: false
spaceUrl: "${space_url}"
spaceId: "${space_id}"
---

## About this episode

Originally aired as an X Space on ${pretty_date}. Listen to the live version on [X](${space_url}).

Detailed show notes are forthcoming.
EOF
  then
    record_failure "$base" "could not write ${base}.md"
    continue
  fi
  created=$((created+1))
  echo "  + [${base}]"
done

echo
echo "created: $created  skipped (already exists): $skipped_existing  skipped (no stub): $skipped_missing_stub"

if (( ${#failed_files[@]} )); then
  echo "Episode page failures (${#failed_files[@]}):" >&2
  for ((i=0; i<${#failed_files[@]}; i++)); do
    echo "  ${failed_files[$i]}: ${failed_steps[$i]}" >&2
  done
  exit 1
fi
