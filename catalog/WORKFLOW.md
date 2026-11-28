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
`--watch` keeps checking for files until `catalog/spaces/audio/.stop-transcriber`
exists, then performs a final pass and removes the flag. Set that flag only after
all downloads or other audio writers have finished. The final pass processes
fresh `.m4a` files too; regular watch passes defer files modified within five
seconds. A one-shot pass reports such a file as unfinished and exits nonzero,
so it cannot silently claim success.

Whisper's output counts only when both its `.txt` and `.vtt` are nonempty.
The transcriber checks conversion and transcription exit statuses and output
files, including whisper returning success without writing output. Each failed
file is tried once per invocation, remembered across watcher passes, and listed
with the failed step at the end. Other files still run. A pass or watcher with
failures exits nonzero, and the pipeline does too, without printing completion.
A failed downloader also stops and joins the watcher. Fix the reported cause
and rerun to retry; episodes whose two transcript files both exist are
skipped. A `.wav` already beside the audio is never touched: the working WAV
lives in the run's work folder (below).

#### Saving transcripts safely

The transcriber never replaces, truncates, moves or deletes a `<slug>.txt` or
`<slug>.vtt` that exists, empty or not: it only creates a name that does not
exist yet. An episode is done when both names exist; if only one exists, just
the other is made (so a hand-edited TXT can sit beside a machine VTT). An empty
file is left as it is and listed under "Notices" at the end of the run as
"empty, not replaced: remove it to have it transcribed"; a notice does not make
the run fail. A final name that is not a regular file (a directory, any
symlink, a FIFO) is a failure: nothing is made for that episode and the run
exits nonzero. To have a file transcribed again, delete it yourself.

How: each attempt works in a new folder `catalog/spaces/transcripts/.work/<pid>.XXXXXX`
(hidden, ignored by git, holding the WAV and whisper's output), and a missing
file is added with a plain hard link (`ln`, never `ln -f`), which either makes
the whole file appear under its final name or, if a person or another run has
saved that name meanwhile, does nothing and keeps theirs. After each link the
final name is checked again: a regular file someone saved meanwhile is kept
(with the empty-file notice if it is empty); anything else is a saving failure.
A failed or interrupted run leaves every saved file as it was. The run removes
only the work folder it made, by its exact path, when it ends, and only if it
is still that folder (same device and inode, and neither it nor `.work` is now
a symlink); otherwise it leaves everything and reports it. It never touches
anything else in `.work`, and refuses to work if `.work` is a symlink. A run stopped by
`kill -9` leaves its folder behind: when no run is going, you can empty
`catalog/spaces/transcripts/.work/` by hand. The transcripts folder must allow
hard links (any normal Mac disk does); if it does not, the run reports a saving
failure and changes nothing.

`bash catalog/scripts/generate-episode-pages.sh` preserves existing pages by
matching the catalog post's `space_id` to page `spaceId`, then by exact filename.
Both IDs are read only from the YAML frontmatter at the top of the file (bare,
single- or double-quoted, optional trailing comment), never from the body. A
page with the same date and no readable `spaceId` is still kept, as before; a
same-day page naming a different Space is not, so two Spaces on one day can
each have a page.

For isolated tooling, `WHISPER_MODEL` overrides the usual model file and
`EPISODE_TOOL_PATH` overrides the generator's default tool search path. Normal
runs keep their existing defaults. The hermetic tests require Python 3.10 or
newer and use fake tools, audio, and a model placeholder:

```bash
python3 -m unittest discover -s catalog/scripts/tests -v
```

Pull requests run these tests and the site checks on macOS, matching the
scripts' BSD `stat` and `date` commands. No media tools or model downloads are
needed for tests.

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
