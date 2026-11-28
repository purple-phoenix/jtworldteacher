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

A transcript is complete only when both `.txt` and `.vtt` are nonempty.
The transcriber checks conversion and transcription exit statuses and output
files, including whisper returning success without writing output. Each failed
file is tried once per invocation, remembered across watcher passes, and listed
with the failed step at the end. Other files still run. A pass or watcher with
failures exits nonzero, and the pipeline does too, without printing completion.
A failed downloader also stops and joins the watcher. Fix the reported cause
and rerun to retry; complete transcript pairs are skipped. A `.wav` already
beside the audio is never touched: the working WAV is
`catalog/spaces/audio/.<slug>.transcribe.wav`. How saved transcripts are kept
safe is described next.

#### Saving transcripts safely

A pair is complete only when `<slug>.txt` and `<slug>.vtt` both exist under
those names, are both nonempty, and no `.<slug>.commit` file exists. Anything
else is retried, without deleting what is there. For each episode the
transcriber uses these names, all in `catalog/spaces/transcripts/` so that the
last step is always a rename within one folder on one disk (a partial file can
never carry a saved name). Hidden names in that folder are ignored by git, and
nothing in `site/` reads them.

| Name | What it is |
|---|---|
| `<slug>.txt`, `<slug>.vtt` | The saved pair |
| `.<slug>.new.txt`, `.<slug>.new.vtt` | This attempt's output; whisper writes straight to these names |
| `.<slug>.old.txt`, `.<slug>.old.vtt` | The last saved TXT or VTT that a new one replaced. Kept permanently, one copy each; the next replacement of that file overwrites it |
| `.<slug>.commit` | Checksums (`cksum`) of the new pair; exists only while the save is under way |
| `.<slug>.lock` | Symlink naming the run working on the episode (`pid=N start=TIME`) |
| names ending `.tmp` | A copy or marker being written; renamed into place only when complete |

Only `.new` files, `.tmp` files, the working WAV and a run's own lock are ever
deleted, and only by the run holding the lock. Saved files and `.old` copies
are never deleted by a trap or clean-up; they are only replaced by a rename.

**One run per episode.** A run takes the lock before checking the episode and
holds it until the save ends. Creating a symlink fails if one exists, so two
runs cannot both take it. A lock is stale when no running process has the pid
and start time it names (from `ps -o lstart=` in the C locale and UTC; pid
alone can be reused). A
stale lock, for example after SIGKILL or power loss, is taken over inside a
short-lived `.<slug>.lock.reclaim` folder, so two runs cannot both take over.
A reclaim folder older than a minute is itself stale. If a live run holds the
lock, a one-shot pass reports the episode as in use and exits nonzero; the
watcher skips it until its final pass, which reports it.

**The save.** After whisper, both `.new` files must be nonempty. Then:

1. Each nonempty saved file is copied to `.old.*.tmp`, checked with `cmp`,
   renamed to `.old.*` and checked again. A failure here stops the save with
   nothing saved changed.
2. The checksums of the new pair are written to `.commit.tmp` and renamed to
   `.commit`, with `sync` before and after. From here the save only goes
   forward.
3. The new files are renamed over the saved names. The file whose saved copy
   is nonempty goes first and the empty or missing one last (the transcriber
   only replaces an incomplete pair, so one of them always is). Until the last
   rename the saved names never look like a complete pair.
4. The saved pair is checked against `.commit`, then `sync`, then `.commit` is
   removed.

**What the next run finds after an interruption, and what it does** (it holds
the lock while it does this):

| Found | Meaning | Next run |
|---|---|---|
| Lock whose run is not running | Run was killed | Takes the lock over |
| `.new` files, no `.commit` | Stopped while transcribing or before step 2; saved pair untouched | Deletes `.new` and `.tmp` files, transcribes again |
| `.old.*.tmp`, no `.commit` | Stopped while copying in step 1; saved pair untouched | Deletes the `.tmp`, transcribes again |
| `.commit` and both `.new` files | Stopped before the first rename; saved pair is the old one | Does both renames and step 4, no new transcription |
| `.commit` and one `.new` file | Stopped between the renames; one saved name holds the new file, the other is still empty or missing | Does the remaining rename and step 4 |
| `.commit`, no `.new` files | Stopped before removing `.commit`; new pair in place | Checks and removes `.commit` |
| `.commit` whose checksums do not match | Something changed a file during the save | Reports "check by hand" and changes nothing |
| A rename in step 3 or the recovery fails | Folder not writable, or similar | Reports it; `.commit` stays so a later run finishes the save |

To resolve "check by hand", compare `<slug>.txt` and `<slug>.vtt` with the
`.old` copies, keep the right ones under the saved names, and delete
`.<slug>.commit`. `sync` is the strongest flush a shell script has on macOS,
so after a power cut the `.commit` checksums are what tell a good pair from a
damaged one.

`bash catalog/scripts/generate-episode-pages.sh` preserves existing pages by
matching the catalog post's `space_id` to page `spaceId`, then by exact filename.
It never uses the date alone, so two Spaces on one day can each have a page.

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
