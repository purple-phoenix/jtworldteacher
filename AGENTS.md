# Project agent memory

This file is the project's committed home for project-intrinsic agent knowledge: build, test, release, architecture, and sharp-edge notes that should travel with the code.

- Add durable project-specific notes here as they are discovered through real work.

## Podcast pipeline sharp edges

- **whisper-cli needs WAV, not `.m4a`.** The Homebrew `whisper-cli` build on this machine only reads WAV; feeding it a Space `.m4a` fails instantly with `error: failed to read audio data as wav` (exit 0 but no output files — easy to miss). `catalog/WORKFLOW.md` and `transcribe-pending.sh` already convert first; by hand: `ffmpeg -i audio/<slug>.m4a -ar 16000 -ac 1 -c:a pcm_s16le /tmp/<slug>.wav`, then `whisper-cli -m ~/.whisper-models/ggml-large-v3-turbo.bin -f /tmp/<slug>.wav -mc 0 -otxt -ovtt -of catalog/spaces/transcripts/<slug>`.
- **R2 bucket is `jtworldteacher-podcast`, not `jtworld-podcast`.** Upload with `rclone copy catalog/spaces/audio/<slug>.m4a r2:jtworldteacher-podcast/episodes/`. The `r2:` rclone remote's token cannot `ListBuckets` (`rclone lsd r2:` returns 403 AccessDenied) and `no_check_bucket = true` is set, so listing/probing a wrong bucket name returns misleading `directory not found` / `NoSuchBucket` — always address the bucket by its exact name. Public URLs are `https://media.jtworldteacher.com/episodes/<slug>.m4a` (serves HTTP 206 range requests). The astroai `~/github/astroai/.env` token is a *different* Cloudflare account (`astro-media` bucket) and cannot reach the podcast bucket.
- **Episode markdown convention** (see existing `site/src/content/episodes/*.md`): frontmatter has no `episode:` number and no `summary:`; body is `## About this episode` + `## Show notes` + `## Notable quotes` (older episodes use `## Topics` + `## Quotes`). The full transcript is NOT embedded in the episode body — it lives committed as `.txt`/`.vtt` under `catalog/spaces/transcripts/`. Validate with `cd site && npm run build` (checks the Zod schema in `src/content.config.ts` and regenerates `dist/feed.xml`).
- **Preserve the podcast M4A MIME type when uploading with rclone.** On macOS, rclone infers `.m4a` as `audio/mp4a-latm`, but these enclosures are MP4 containers and should serve as `audio/mp4`. Upload with `--metadata --metadata-set content-type=audio/mp4`. When correcting metadata on an otherwise unchanged object, also use `--ignore-times` so rclone processes it. After upload and a build that includes the episode, run `python3.13 catalog/scripts/check_feed_audio.py site/dist/feed.xml` from the repo root to verify the public type, length and byte-range response. Use `--episode SLUG_OR_URL` to check one episode by its page slug or full enclosure URL.
- **Episodes are edited to the show, and transcripts must match the edited audio.** Precedent (PR #2, and the Sept 2026 Peak Mind batch): cut X's hold music / pre-show chatter at the start and the dead-air tail at the end, never inside the show. Transcribe the *original* once, pick cut points at a real pause (`ffmpeg -af silencedetect`), trim with stream copy and input seek (`ffmpeg -ss <start> -t <len> -i orig.m4a -c copy`), then shift the `.vtt` cues by the start cut and drop the cut lines from the `.txt` (whisper emits one `.txt` line per cue) rather than re-transcribing. `audioLength`/`duration`/stub `audio_bytes` come from the edited file; record the cut points (original-recording time) in the catalog stub. Whisper renders dead air as repeated "Thank you." / "We'll be right back." lines — those go with the trim.
- **Display episode `pubDate` in UTC.** Date-only frontmatter (`pubDate: 2026-07-05`) becomes UTC midnight via `z.coerce.date()`; formatting with local `Intl.DateTimeFormat` shifts the day west of UTC (e.g. July 5 → July 4 in America/New_York). Page formatters use `timeZone: "UTC"`; regression: `cd site && npm run test:pubdate-tz`. Leave RSS alone — it already emits the correct day.
- **Topic hubs key on episode slug + seconds into the *edited* audio.** `site/src/data/topics.ts` drives `/topics/` and the episode-page topic tags; mentions link to `/podcast/<slug>/#t=<seconds>`, which `AudioPlayer` cues. The build fails if a listed episode is renamed, drafted, or a timestamp passes `durationSeconds`. If you re-trim an episode, shift its topic timestamps by the start cut, just like the `.vtt`.
- **Peak Mind's manual Spotify upload-kit workflow is separate from publication.** Follow `catalog/PEAK_MIND_SPOTIFY.md`; `catalog/scripts/prepare_peak_mind_kit.py` prepares and validates only the local kit after the Space and cut window have been approved. It never uploads or publishes.
- **Peak Mind publishing (weekly Spotify episodes, Studio, and shorts scheduling) runs on the Mac mini, not the MacBook (Matt, 2026-11-16).** The weekly run is `.claude/skills/peak-mind-weekly/SKILL.md`, scheduled Thursdays 10:00 ET in the mini's Peak Mind workspace. Mini paths: home `/Users/mtmccarthy`; Studio at https://matts-mac-mini.tailebcf61.ts.net:5480 (code from `purple-phoenix/peakmindshow` `studio/`, installed to `~/peak-mind-studio/app`, data `~/peak-mind-studio/data`, config `~/.config/peak-mind-studio/config.json`, LaunchAgent `com.peakmind.studio`); kits and covers `~/Downloads/peak-mind-spotify/`; scratch and the 14-character Space id `yt-dlp` wrapper `~/peak-mind-scratch/bin/`; Chrome profile `~/.peak-mind-social-chrome` (session `peak-mind-social`, headed). Run these scripts with `python3.13`: the mini's `/usr/bin/python3` is 3.9 and cannot import `prepare_peak_mind_kit.py`. The MacBook's Studio is stopped and kept only as a backup.
- **Peak Mind writing follows `catalog/PEAK_MIND_VOICE.md`.** Scripts, show prep, Spotify copy and clip titles must pass every rule there before Matt sees them (first rule: no "Not X. Y." reveals). When Matt edits a draft, add the rule there with his example. Show prep, scripts and clips live in Peak Mind Studio, never in .md files or Claude artifacts (Matt, 2026-11-11).

## Checks before opening a pull request

Match the [catalog and site checks](.github/workflows/catalog-tests.yml) by
running these commands from the repository root on macOS:

```bash
python3.13 -m unittest discover -s catalog/scripts/tests -v
cd site
npm ci
npm run build
npm run test:head
npm run test:pubdate-tz
npm run test:topics
npm run test:quotes
npm run test:a11y
npm run test:nav-current
```

## Pull requests

- **Every PR gives Matt a clickable preview that opens on the change, plus 2–4 numbered steps to see it.** The site deploys from `main` to GitHub Pages, so there are no branch previews: run `cd site && npm run build && npm run preview`, share it on the tailnet with Tailscale Serve, and link the `https://<machine>.tailebcf61.ts.net…` URL of the changed page (e.g. `/podcast/<slug>/`), not the home page and not `localhost`. Open the link yourself first. For catalog-only PRs with no site change, link the changed files on GitHub instead.

## Maintaining this file

Keep this file for knowledge useful to almost every future agent session in this project.
Do not repeat what the codebase already shows; point to the authoritative file or command instead.
Prefer rewriting or pruning existing entries over appending new ones.
When updating this file, preserve this bar for all agents and keep entries concise.
