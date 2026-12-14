# Catalog workflow

How to add new material to the catalog. Skim this when you (or future Claude) sit down to add a batch of posts or Spaces.

## TL;DR

| Material | Where it goes | How to add |
|----------|---------------|------------|
| Tweet screenshot | `posts/YYYY-MM-DD-slug.md` + image in `media/` | Paste screenshot in chat → Claude writes the entry |
| X Space (recorded) | `spaces/audio/` + `spaces/transcripts/` + a `posts/` stub | `yt-dlp` → `whisper-cpp` (see below) |
| X Space (live, capture yourself) | same as above | BlackHole + QuickTime/Audio Hijack → whisper-cpp |
| Peak Mind manual Spotify upload kit | `~/Downloads/peak-mind-spotify/<date>-<slug>/` (never committed) | See [`PEAK_MIND_SPOTIFY.md`](PEAK_MIND_SPOTIFY.md) |

---

## 1. Adding a tweet from a screenshot

You: paste the screenshot in the chat.

Claude:
1. Reads the image.
2. Copies it into `catalog/media/YYYY-MM-DD-slug.png`.
3. Creates `catalog/posts/YYYY-MM-DD-slug.md` with frontmatter (date, type, engagement, topics) + tweet text + media transcription + notes.
4. Cross-links related posts via `[[slug]]`.

Date convention: use the date shown in the X UI ("May 8" with no year = current year, since X omits the year only for posts in the same calendar year as today).

---

## 2. Downloading an X Space with yt-dlp

> **Warning: manual `yt-dlp` and `mv` bypass the filename guard.** Prefer `bash catalog/scripts/download-space.sh <url>` or `bash catalog/scripts/process-spaces.sh -f urls.txt` (see [Automated intake and failures](#automated-intake-and-failures) below) whenever a Space is archived on X. The manual `yt-dlp`, `mv`, and batch `yt-dlp -a urls.txt` commands in this section do not run `catalog/scripts/intake-space.py`, do not take `.intake/` locks, and do not check existing catalog posts, transcripts, episode slugs, or enclosure filenames. Plain `mv` will silently overwrite an existing `YYYY-MM-DD-slug.m4a` and can place new audio under a filename already owned by another Space, or leave an unowned `.m4a` that later guarded runs will refuse. If you must run these commands by hand, verify the recording's Space ID first, check `catalog/posts/*-space.md` to confirm that Space ID does not already have an entry under another filename, and check `catalog/posts/`, `catalog/spaces/audio/`, `catalog/spaces/transcripts/`, and `site/src/content/episodes/` to confirm `YYYY-MM-DD-slug` is unused (see [Investigating a warning or checking a filename](#investigating-a-warning-or-checking-a-filename) below for read-only checks). Confirm that the destination `.m4a` does not exist and that the move actually placed your new file there (do not rely on `mv -n` alone, which silently skips an existing destination and exits `0`), and only then create the matching `catalog/posts/YYYY-MM-DD-slug-space.md` record with that `space_id`.

**Prerequisite (one-time):**

```bash
brew install yt-dlp ffmpeg
```

**Run:**

```bash
cd catalog/spaces/audio
yt-dlp -o "%(id)s-%(title)s.%(ext)s" "https://x.com/i/spaces/<SPACE_ID>"
```

The Space ID is the bit after `/spaces/` in the URL (strip `?s=20` and any other params). Example: `https://x.com/i/spaces/1nKOLEXAlPkGR?s=20` → ID is `1nKOLEXAlPkGR`.

**Then rename** to the catalog convention so it sorts with everything else:

```bash
mv "<SPACE_ID>-<title>.m4a" "YYYY-MM-DD-slug.m4a"
```

Use the day the Space started in US Eastern time. Run `yt-dlp --print "%(release_timestamp)s %(upload_date)s" --skip-download "<URL>"`. On macOS, convert the first number with `TZ=America/New_York date -r <seconds> +%F`. If the start is missing (`NA`), automated intake warns and falls back to `upload_date`, the UTC creation date. Treat that date as unverified until you confirm the day of the show.

### When it works

- The host enabled "record" before going live (so X archived the audio).
- The Space's audio chunks are still on `prod-fastly-us-east-1.video.pscp.tv` (X's CDN). They generally persist for at least weeks, sometimes longer.

### When it doesn't

- **HTTP 401/403** — Space requires auth. Get your X cookies (Chrome/Firefox extension "Get cookies.txt LOCALLY"), save as `cookies.txt`, re-run with `--cookies cookies.txt`.
- **"Space is no longer available"** — host didn't record, or audio was purged. Nothing recovers this.
- **`yt-dlp` extractor errors** — X changes their APIs occasionally. Update with `brew upgrade yt-dlp` first.

### Batch-downloading multiple Spaces

```bash
cd catalog/spaces/audio
cat > urls.txt <<'EOF'
https://x.com/i/spaces/1nKOLEXAlPkGR
https://x.com/i/spaces/1XXXXXXXXXX
https://x.com/i/spaces/1YYYYYYYYYY
EOF
yt-dlp -o "%(id)s-%(title)s.%(ext)s" -a urls.txt
```

Rename each file using its Eastern start date from `release_timestamp` as above. A scheduled Space can be created days before it goes live.

### Finding Space IDs you don't already have

You can usually pull them from JT's profile — every Space post links to the Space URL. The quote-tweets we have in the catalog (e.g. [[posts/2026-05-07-ufox-crusade]] linking to `x.com/i/spaces/1Oxwb…`) all contain Space IDs we could try to recover.

---

## 3. Capturing a live Space (host didn't record)

> **Warning: saving and renaming live recordings manually bypasses the filename guard.** Saving an `.m4a` directly into `catalog/spaces/audio/` and renaming it to `YYYY-MM-DD-slug.m4a` does not run `catalog/scripts/intake-space.py`, does not take `.intake/` locks, and does not check existing catalog posts, transcripts, episode slugs, or enclosure filenames. Before saving or renaming, verify the Space ID (if the Space has one), confirm in `catalog/posts/*-space.md` that this ID is not already recorded under another filename, and check `catalog/posts/`, `catalog/spaces/audio/`, `catalog/spaces/transcripts/`, and `site/src/content/episodes/` so you do not overwrite or collide with another Space's filename (see [Investigating a warning or checking a filename](#investigating-a-warning-or-checking-a-filename) below for read-only checks). After confirming that your new recording is the file at `catalog/spaces/audio/YYYY-MM-DD-slug.m4a` (and not a pre-existing file left by a skipped move), add its `catalog/posts/YYYY-MM-DD-slug-space.md` record with that Space ID; otherwise the `.m4a` is an orphan and any later automated intake targeting the same filename that reaches the orphan check (after passing catalog post and episode enclosure checks) will stop with `no trustworthy Space ID`.

```bash
brew install blackhole-2ch
```

1. System Settings → Sound → set output to **BlackHole 2ch** (or use a Multi-Output Device so you can also still hear it).
2. QuickTime → File → New Audio Recording → set input to **BlackHole 2ch**.
3. Join the Space, record, save as `.m4a` in `catalog/spaces/audio/`.
4. Rename to `YYYY-MM-DD-slug.m4a`.

For a more polished workflow, **Audio Hijack** (paid) handles routing + recording in one app.

---

## 4. Transcribing with whisper-cpp

**Prerequisite (one-time):**

```bash
brew install whisper-cpp
```

You also need a model file. The recommended balance of quality + speed for an M-series Mac is **large-v3-turbo** (~1.5 GB):

```bash
mkdir -p ~/.whisper-models
cd ~/.whisper-models
curl -L -O https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo.bin
```

Alternatives:
- `ggml-large-v3.bin` (~3 GB) — best quality, ~3-5x slower than turbo.
- `ggml-medium.en.bin` (~1.5 GB) — English-only, slightly worse than large.
- `ggml-base.en.bin` (~150 MB) — fast but noticeably more errors on jargon (RV, archons, etc.).

**Run:**

```bash
cd catalog/spaces
ffmpeg -y -hide_banner -loglevel error \
  -i audio/YYYY-MM-DD-slug.m4a \
  -ar 16000 -ac 1 -c:a pcm_s16le audio/YYYY-MM-DD-slug.wav
whisper-cli \
  -m ~/.whisper-models/ggml-large-v3-turbo.bin \
  -f audio/YYYY-MM-DD-slug.wav \
  -otxt -ovtt \
  -of transcripts/YYYY-MM-DD-slug \
  --print-progress
rm audio/YYYY-MM-DD-slug.wav
```

- `-otxt` → plain `.txt`
- `-ovtt` → `.vtt` with timestamps (useful for jumping around the audio)
- `-of <prefix>` → output filename without extension

Keep both generated files as `transcripts/YYYY-MM-DD-slug.txt` and `transcripts/YYYY-MM-DD-slug.vtt`. Record the Space metadata and links in the matching `posts/YYYY-MM-DD-slug-space.md` catalog entry.

### Automated intake and failures

`bash catalog/scripts/download-space.sh <url>` saves the audio and its catalog
record. `bash catalog/scripts/process-spaces.sh -f urls.txt` also transcribes
each recording. Both intake commands use Python 3.9 or later and check the
Space ID before downloading or transcribing.

A known ID resumes under its existing catalog filename even if the title
changes. Intake keeps the existing post, any downloaded M4A, and any saved
TXT or VTT byte-for-byte. The batch command fills in a missing transcript
using the same rules as the watcher below.

For a new ID, intake checks the proposed key against catalog posts, local audio
and transcripts, episode page slugs, and enclosure filenames. For example:

```text
Filename collision for 2026-12-08-roundtable. Incoming Space 1ExampleBBBBB conflicts with catalog/posts/2026-12-08-roundtable-space.md (Space 1ExampleAAAAA).
```

An orphaned M4A or transcript is reported as having `no trustworthy Space ID`.
Check the reported path against the recording's source before resolving the
name. Intake leaves the reported path in place.
`download-space.sh` exits nonzero on a collision. `process-spaces.sh` continues
with unrelated URLs, counts the collisions in its final status, and exits
nonzero.

Concurrent intake runs lock the ID and filename in `catalog/spaces/audio/.intake/`.
Intake saves the catalog record before linking the finished M4A into
`catalog/spaces/audio/`, so the watcher only picks up completed downloads from
these commands. The operating system releases locks when intake exits. Keep the
lock files in place while any intake run is active. The check uses the
recorded ID to establish ownership, so it cannot verify that audio saved
before this check was added matches its record.

The guard checks local repository sources only: `catalog/posts/*-space.md`,
`catalog/spaces/audio/<base>.m4a`, `catalog/spaces/transcripts/<base>.txt` and
`.vtt`, and episode page slugs and `audioUrl` enclosure stems in
`site/src/content/episodes/`. It does not query the remote media bucket for
objects that have no local episode page, and it does not see audio stored
outside `catalog/spaces/audio/` or saved under other extensions such as `.mp3`
or `.wav`. The manual `yt-dlp`, `mv`, and live-capture instructions in
sections 2 and 3 bypass this check completely.

Run `bash catalog/scripts/parallel-pipeline.sh catalog/spaces/queue.txt` for
parallel downloads and sequential transcription, or run
`bash catalog/scripts/transcribe-pending.sh` for one transcription pass.
After each regular pass, `--watch` checks for
`catalog/spaces/audio/.stop-transcriber`. If the flag is absent, the watcher
sleeps for 10 seconds before starting the next pass. A long transcription can
delay the next pass. Only the stop flag requests a final pass. The watcher
then removes the flag and exits. Set the flag after all downloads or other
audio writers have finished. The final pass skips the modification-time check.

When both transcripts are regular files, the transcriber skips the audio
before checking its modification time. A regular watch pass defers an `.m4a`
if it still needs at least one transcript and its modification time is newer
than five seconds ago. A one-shot pass reports a file readiness failure for
that file and exits nonzero. The timestamp only tells you when the audio was
last modified.

Fresh whisper output counts only when both its `.txt` and `.vtt` are
nonempty. The transcriber checks the exit status of the conversion and of
whisper, and checks the output files, so whisper returning success without
writing output is a failure. A failed file is tried once per invocation,
remembered across watcher passes, and listed with the failed step at the end.
Other files still run. A pass or watcher with failures exits nonzero, and the
pipeline then exits nonzero without printing completion. A failed downloader
also stops and waits for the watcher. Fix the reported cause and rerun to
retry; an episode whose `.txt` and `.vtt` are both regular files is skipped.
A `.wav` already beside the audio is left alone: the script writes its WAV in
the run's work folder (below).

#### Investigating a warning or checking a filename

When intake stops on a collision or `no trustworthy Space ID` warning, or
before you save or rename a file manually in sections 2 or 3, run these
read-only checks from the repository root before moving, renaming, or editing
any file (no files are changed, downloaded, or locked):

```bash
SPACE_ID="1ExampleAAAAA"
SLUG="2026-12-08-roundtable"

# 1. Check frontmatter Space IDs, episode slugs, and URL-decoded enclosure stems
#    using the same parser as intake-space.py (-B avoids bytecode writes; no locks)
python3 -B - "$SPACE_ID" "$SLUG" <<'PY'
import importlib.util, sys
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

space_id, slug = sys.argv[1], sys.argv[2]
spec = importlib.util.spec_from_file_location("intake", "catalog/scripts/intake-space.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

for p in sorted(mod.POSTS.glob(f"*{mod.POST_SUFFIX}")):
    base = p.name.removesuffix(mod.POST_SUFFIX)
    if not mod.regular_file(p):
        if base.casefold() == slug.casefold():
            print(f"post-non-regular: {mod.relative(p)}")
        continue
    owner = mod.frontmatter(p, "space_id").get("space_id")
    if (space_id and owner == space_id) or base.casefold() == slug.casefold():
        print(f"post: {mod.relative(p)} (space_id={owner!r})")

for p in sorted(mod.EPISODES.rglob("*.md")):
    if not mod.regular_file(p):
        print(f"episode-non-regular: {mod.relative(p)}")
        continue
    fields = mod.frontmatter(p, "spaceId", "audioUrl")
    owner = fields.get("spaceId")
    raw_url = fields.get("audioUrl") or ""
    try:
        url = urlsplit(raw_url)
    except ValueError as err:
        print(f"episode-url-error: {mod.relative(p)} ({err})")
        continue
    if not url.netloc or url.scheme not in ("https", "http"):
        print(f"episode-url-invalid: {mod.relative(p)} (audioUrl={raw_url!r})")
        continue
    enclosure = PurePosixPath(unquote(url.path)).stem
    if (space_id and owner == space_id) or slug.casefold() in (p.stem.casefold(), enclosure.casefold()):
        print(f"episode: {mod.relative(p)} (spaceId={owner!r}, enclosure={enclosure!r})")
PY

# 2. List matching local files, symlinks, or directories (including non-.m4a audio)
for dir in catalog/posts catalog/spaces/audio catalog/spaces/transcripts; do
  [ -d "$dir" ] && find "$dir" -maxdepth 1 -iname "${SLUG}*" -exec ls -ld {} +
done
find site/src/content/episodes -iname "${SLUG}*" -exec ls -ld {} +
```

No output from both steps means no matching `space_id`, `spaceId`, episode slug,
decoded `audioUrl` enclosure stem, invalid episode `audioUrl`, or slug-prefixed
local entry was found in those four directories (leave `SPACE_ID=""` if you are
only checking a slug). If you also want a plain text search for mentions of a
Space ID in tweet bodies, run
`grep -rnF -- "$SPACE_ID" catalog/posts site/src/content/episodes`.

To inspect a reported file without modifying it (set the path variables to the
exact path from the warning; the `-f` and `! -L` tests skip directories and
symlinks):

```bash
# Post or episode frontmatter (including when intake reports
# "Cannot verify the enclosure name in <path>.", a URL parsing error such as
# "Invalid IPv6 URL", or "has multiple catalog records")
REPORTED_PATH="catalog/posts/${SLUG}-space.md"
[ -f "$REPORTED_PATH" ] && [ ! -L "$REPORTED_PATH" ] && \
  awk '{line=$0; gsub(/^[ \t\r]+|[ \t\r]+$/, "", line)} NR==1 && line!="---"{print "(no YAML frontmatter)"; exit} {print} NR>1 && (line=="---" || line=="..."){exit}' "$REPORTED_PATH"

# Transcript opening (when an orphan or colliding transcript exists)
TRANSCRIPT_PATH="catalog/spaces/transcripts/${SLUG}.txt"
[ -f "$TRANSCRIPT_PATH" ] && [ ! -L "$TRANSCRIPT_PATH" ] && head -n 20 -- "$TRANSCRIPT_PATH"

# Audio container, size, and duration (local regular files only)
AUDIO_PATH="catalog/spaces/audio/${SLUG}.m4a"
[ -f "$AUDIO_PATH" ] && [ ! -L "$AUDIO_PATH" ] && \
  ffprobe -hide_banner -v error -protocol_whitelist file \
    -show_entries format=duration,size,format_name -of default=nw=1 -- "$AUDIO_PATH"

# Destination check before a manual save or rename (catches files, directories,
# and dangling symlinks)
[ ! -e "$AUDIO_PATH" ] && [ ! -L "$AUDIO_PATH" ] && echo "destination absent"
```

Transcript openings and duration are triage clues only, not proof that an older
or manually replaced `.m4a` belongs to the recorded `space_id`; verify against
the original X Space source when in doubt. Because these checks are local,
also check published episode records or the media bucket before reusing an
enclosure name, and check external folders (such as local export kits) before
moving audio into `catalog/spaces/audio/`.

#### Saving transcripts

When `<slug>.txt` or `<slug>.vtt` is already a regular file, empty or not,
the transcriber leaves it in place and makes only the missing one, so a
hand-edited TXT can sit beside a machine VTT. An empty file is kept and
listed under "Notices" at the end of the run as "empty, not replaced: remove
it to have it transcribed"; a notice does not make the run fail. To have a
file transcribed again, delete it (emptying it is not enough). A final name
that is not a regular file when the episode is checked (a directory, a
symlink of any kind, a FIFO) is a failure: that episode is not transcribed
and the run exits nonzero.

How: each attempt works in a new folder
`catalog/spaces/transcripts/.work/<pid>.XXXXXX` (hidden, ignored by git),
which holds the WAV and whisper's output. A missing final file is added with
a plain hard link (`ln`, not `ln -f`), which does not replace a file that
already has that name. After each link the final name is checked again: the
run's own file counts as added; a regular file someone saved meanwhile (a
person or another run) is kept, with the empty-file notice if it is empty;
anything else is a saving failure. The run then removes its work folder by
its path, after checking that the folder has the device and inode it had
when it was made and that neither it nor `.work` is a symlink; if that check
fails it removes nothing and reports it. "done" is printed after that
removal. Other entries in `.work` are left, and a `.work` that is a symlink
is refused. A run stopped by `kill -9` leaves its folder behind: when no run
is going, you can empty `catalog/spaces/transcripts/.work/` by hand. The
transcripts folder must allow hard links (any normal Mac disk does); if it
does not, the run reports a saving failure.

The tests cover, among others: each start of the pair (TXT and VTT each
missing, empty or holding content) against success, each ffmpeg or whisper
failure, and TERM or KILL at each step (144 cases), checking that files
present at the start are byte-identical afterwards; a file saved by hand, or
by a second run, while a run is paused at its link; final names that are a
directory, a symlink (to a file or dangling) or a FIFO; `.work` or the
attempt's folder swapped while whisper runs; and hand-made entries and a
killed run's folder in `.work`.

#### Limits

- The recording filename guard checks local files only
  (`catalog/posts/*-space.md`, `catalog/spaces/audio/<base>.m4a`,
  `catalog/spaces/transcripts/<base>.{txt,vtt}`, and episode page slugs and
  `audioUrl` enclosure stems in `site/src/content/episodes/`). It does not
  inspect remote media bucket objects without a local episode page, audio kept
  outside `catalog/spaces/audio/`, or non-`.m4a` audio files.
- Manual `yt-dlp`, `mv`, and live-capture saves in sections 2 and 3 bypass the
  filename guard and its `.intake/` locks; using them can overwrite an owned
  `.m4a` or leave an orphan file without a Space ID record.
- Each check is made at one moment. Something else changing a path between
  a check and the link or removal that follows (for example a work folder
  swapped after the clean-up check) is not covered.
- If a directory appears at a final transcript name while the run is
  linking, `ln` puts a stray file inside that directory and the run fails.
- A run that fails or is stopped between its two links can leave one new
  file of the pair; the next run adds the other.
- An empty transcript file is kept; delete it to have it made again.

For isolated tooling, `WHISPER_MODEL` overrides the usual model file.
Normal runs keep the existing default. From the repository root, run the
catalog test suite with the Python version used in CI:

```bash
python3.13 -m unittest discover -s catalog/scripts/tests -v
```

Run the suite on macOS for the scripts' BSD `stat` and `date` commands.
The intake tests use fake tools, audio, and a model placeholder. The local
audio mix tests use FFmpeg. The
[catalog and site workflow](../.github/workflows/catalog-tests.yml) runs the
suite, the site build, and the [site checks](../PODCAST.md#4-build--preview-locally)
on pull requests.

### Speeding it up

Whisper-cpp uses Metal automatically on Apple Silicon. For a 90-min Space on an M1/M2/M3, expect:
- turbo: ~10-20 min
- large-v3: ~40-90 min
- base.en: ~2-5 min

### Speaker labels

Whisper-cpp doesn't do diarization (who said what). If you need that, run the audio through **pyannote-audio** separately and merge, or use a hosted service (AssemblyAI, Deepgram). For a single-host Space, label JT manually for any spots where someone else speaks.

---

## 5. Updating the index

`download-space.sh` and `process-spaces.sh` create new Space records in
`catalog/posts/` with `<!-- catalog: pending-notes -->` on its own line under
`## Notes`. The marker must be the only nonblank content in that section.
Leave marked records out of the index while their notes are pending. Each
unmarked record must have a nonempty `## Notes` section.

After listening to the Space or reviewing its transcript, replace the marker
with notes and add the record to the table in `catalog/README.md` in the same
change. List every completed record once and keep the table sorted newest-first.
If an older draft still says `Add after listening`, replace that placeholder
with notes, or use the marker above while the notes are pending.

---

## File layout (full)

```
catalog/
├── README.md             # index of posts + topic overview
├── WORKFLOW.md           # this file
├── posts/
│   └── YYYY-MM-DD-slug.md
├── media/
│   └── YYYY-MM-DD-slug.png
└── spaces/
    ├── README.md         # space-specific tooling notes
    ├── audio/            # git-ignored
    │   └── YYYY-MM-DD-slug.m4a
    └── transcripts/      # tracked in git
        ├── YYYY-MM-DD-slug.txt
        └── YYYY-MM-DD-slug.vtt
```
