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

(Use the upload date `yt-dlp` reports: `yt-dlp --print "%(upload_date)s" --skip-download "<URL>"`.)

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
yt-dlp -o "%(upload_date)s-%(id)s-%(title)s.%(ext)s" -a urls.txt
```

### Finding Space IDs you don't already have

You can usually pull them from JT's profile — every Space post links to the Space URL. The quote-tweets we have in the catalog (e.g. [[posts/2026-05-07-ufox-crusade]] linking to `x.com/i/spaces/1Oxwb…`) all contain Space IDs we could try to recover.

---

## 3. Capturing a live Space (host didn't record)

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

Run `bash catalog/scripts/parallel-pipeline.sh catalog/spaces/queue.txt` for
parallel downloads and sequential transcription, or run
`bash catalog/scripts/transcribe-pending.sh` for one transcription pass.
`--watch` runs a pass every 10 seconds until
`catalog/spaces/audio/.stop-transcriber` exists, then runs a final pass and
removes the flag. Set that flag only after all downloads or other audio
writers have finished. The final pass processes fresh `.m4a` files too;
regular watch passes defer files modified within five seconds. A one-shot
pass reports such a file as unfinished and exits nonzero.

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

#### Episode pages

`bash catalog/scripts/generate-episode-pages.sh` makes a stub page for each
audio file that has a catalog post and no page yet. For each episode it
checks, in this order:

1. The page's own name, `site/src/content/episodes/<slug>.md`. A regular
   file there is kept and the episode is skipped. Anything else there (a
   directory, a symlink of any kind, a FIFO) is reported as a failure for
   that episode: nothing is written for it, the other episodes go on, and
   the run exits 1 at the end.
2. The other pages. A page whose `spaceId` equals the catalog post's
   `space_id` is kept and the episode is skipped. So is a same-day page
   (same `YYYY-MM-DD-` prefix) with no readable `spaceId`, as before. A
   same-day page with a different `spaceId` is also kept when its
   `spaceUrl` ends in this Space's ID or its `audioUrl` is this episode's
   audio URL; the run prints a `NOTICE` naming the page so its `spaceId` can
   be corrected. A same-day page with a different `spaceId` and neither URL
   pointing here is taken to be another Space, so this episode gets its own
   page. If the catalog post has no `space_id`, any same-day page counts as
   this episode's.

New pages are written with `draft: false`, as before. `spaceId`, `spaceUrl`,
`audioUrl` and `space_id` are read from the YAML frontmatter only.

#### Limits

- The frontmatter reader handles a subset of YAML: `key: value`,
  `key: 'value'` and `key: "value"`, with spaces around the value and a
  trailing `# comment`, between a first line of `---` and the next line of
  `---`. It does not handle escapes inside double quotes, a doubled
  apostrophe (`'it''s'`), quoted keys, block values (`|`, `>` or a value on
  the following lines), a `---` line with spaces around it, or a byte-order
  mark; with duplicate keys the first one counts. A value it cannot read
  counts as missing.
- The page title and the Space URL written into a new page (`space_title`,
  `space_url`) still come from the older reader: the first line anywhere in
  the catalog post that starts with the key, with one pair of double quotes
  removed (single quotes are kept).
- Each check is made at one moment. Something else changing a path between
  a check and the write, link or removal that follows (a page made at the
  same name while the generator runs, a work folder swapped after the
  clean-up check) is not covered.
- If a directory appears at a final transcript name while the run is
  linking, `ln` puts a stray file inside that directory and the run fails.
- A run that fails or is stopped between its two links can leave one new
  file of the pair; the next run adds the other.
- An empty transcript file is kept; delete it to have it made again.

For isolated tooling, `WHISPER_MODEL` overrides the usual model file and
`EPISODE_TOOL_PATH` overrides the generator's default tool search path.
Normal runs keep their existing defaults. The hermetic tests require Python
3.10 or newer and use fake tools, audio, and a model placeholder:

```bash
python3 -m unittest discover -s catalog/scripts/tests -v
```

The `catalog-tests` workflow runs these tests and the site checks on macOS
for pull requests, matching the scripts' BSD `stat` and `date` commands, and
can also be started by hand. No media tools or model downloads are needed
for tests.

### Speeding it up

Whisper-cpp uses Metal automatically on Apple Silicon. For a 90-min Space on an M1/M2/M3, expect:
- turbo: ~10-20 min
- large-v3: ~40-90 min
- base.en: ~2-5 min

### Speaker labels

Whisper-cpp doesn't do diarization (who said what). If you need that, run the audio through **pyannote-audio** separately and merge, or use a hosted service (AssemblyAI, Deepgram). For a single-host Space, label JT manually for any spots where someone else speaks.

---

## 5. Updating the index

After adding any new post or transcript, add a row to the table in `catalog/README.md`. Keep it sorted newest-first.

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
