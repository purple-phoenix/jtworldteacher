#!/usr/bin/env bash
# Generate site/src/content/episodes/<slug>.md for every audio file that
# doesn't already have a site episode page. Pulls metadata from:
#   - the audio file (size, duration via ffprobe)
#   - the catalog/posts/<slug>-space.md stub (title, space_id, space_url)
#
# Existing episode files are NEVER overwritten — hand-written show notes are safe.

set -euo pipefail

CATALOG_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SITE_ROOT="$(cd "$CATALOG_ROOT/../site" && pwd)"
AUDIO_DIR="$CATALOG_ROOT/spaces/audio"
POSTS_DIR="$CATALOG_ROOT/posts"
EPISODES_DIR="$SITE_ROOT/src/content/episodes"
R2_DOMAIN="https://media.jtworldteacher.com"

mkdir -p "$EPISODES_DIR"

frontmatter_get() {
  # $1 = file, $2 = key. Returns value (stripped of quotes).
  grep -E "^${2}:" "$1" 2>/dev/null | head -1 | sed -E "s/^${2}:[[:space:]]*//; s/^\"//; s/\"$//"
}

# The one reader for a Space ID ($1 = file, $2 = key: spaceId on pages,
# space_id on catalog posts). It reads only the YAML frontmatter: the block
# from a first line that is exactly --- to the next line that is exactly ---.
# Nothing after that block (the body, code fences, examples) is read. The
# key must start its line; the value may be bare, 'single' or "double"
# quoted, with spaces around it and an optional trailing # comment. A file
# with no frontmatter, no closing ---, or no such key has no ID (prints
# nothing).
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

for m4a in "$AUDIO_DIR"/*.m4a; do
  [[ -f "$m4a" ]] || continue
  base="$(basename "$m4a" .m4a)"
  date_iso="${base:0:10}"
  episode_md="$EPISODES_DIR/${base}.md"
  stub="$POSTS_DIR/${base}-space.md"

  # An existing page wins when it is this Space (same spaceId), has the exact
  # filename, or has the same date and no spaceId we can read (it might be
  # this Space, so it is kept, as before). Only when every same-day page
  # names a different Space is a new page made, so two Spaces on one day can
  # each have a page. Without a space_id to compare, any same-day page counts.
  space_id=""
  [[ ! -f "$stub" ]] || space_id="$(frontmatter_id "$stub" 'space_id')"
  matched=false
  for existing in "$EPISODES_DIR"/*.md; do
    [[ -f "$existing" ]] || continue
    existing_id="$(frontmatter_id "$existing" 'spaceId')"
    if [[ -n "$space_id" && "$existing_id" == "$space_id" ]]; then
      matched=true
      break
    fi
    if [[ "$(basename "$existing")" == "${date_iso}-"* && ( -z "$space_id" || -z "$existing_id" ) ]]; then
      matched=true
      break
    fi
  done
  if $matched || [[ -f "$episode_md" ]]; then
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

  cat > "$episode_md" <<EOF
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
  created=$((created+1))
  echo "  + [${base}]"
done

echo
echo "created: $created  skipped (already exists): $skipped_existing  skipped (no stub): $skipped_missing_stub"
