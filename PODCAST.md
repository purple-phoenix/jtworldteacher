# Podcast publishing workflow

How "JT — Astrology & Simulation Theory" gets from a downloaded X Space → public podcast episode.

## One-time setup (do this before first publish)

### 1. Audio hosting — Cloudflare R2

GitHub Pages can't serve large media files at scale. Audio lives on R2.

1. Sign up at <https://dash.cloudflare.com/> (free).
2. R2 → Create bucket. The live bucket is named `jtworldteacher-podcast`. Always address it by that exact name: the local token can't list buckets, so a wrong name fails with misleading errors (see AGENTS.md).
3. Settings → "Public access" → "Connect custom domain" → enter `media.jtworldteacher.com`. (Cloudflare will give you a CNAME target to add at Porkbun — already covered in §4 below.) The audio URL pattern becomes `https://media.jtworldteacher.com/episodes/<slug>.m4a`.
4. Generate an API token (R2 → Manage R2 API Tokens → "Object Read & Write" on this bucket). Save the **Access Key ID** + **Secret** somewhere safe (1Password). You'll only need these locally to upload — they don't go in the repo.
5. After uploading the first audio file, update `audioUrl` in each `site/src/content/episodes/*.md` to point at `https://media.jtworldteacher.com/episodes/<slug>.m4a`.

### 2. Cover art

Apple Podcasts requires square JPG/PNG, **3000 × 3000 px**, sRGB, < 500 KB.

- Drop it at `site/public/podcast-cover.jpg`.
- Same image gets used for every episode unless an episode sets its own `image:` frontmatter (also a path relative to `site/public/`).
- For the show artwork on R2 (some directories prefer the cover art served from the same origin as the audio), upload a copy to R2 too at `cover.jpg`.

### 3. Owner email + show metadata

Show metadata lives in the `SHOW` constant at the top of `site/src/pages/feed.xml.ts` (title, `ownerEmail`, category, etc.). It's already filled in; `ownerEmail` is currently `josephtimothymccarthy@gmail.com`. Apple Podcasts emails this address for verification.

### 4. Custom domain

Site domain: **`jtworldteacher.com`** (registered at Porkbun).

The site URL is configured in `site/astro.config.mjs` (`site: 'https://jtworldteacher.com'`) and a `CNAME` file lives at `site/public/CNAME` so GitHub Pages picks it up on deploy.

**DNS is managed at Cloudflare.** The domain is still registered at Porkbun, but its nameservers were switched to Cloudflare during setup, so add or edit records in the Cloudflare dashboard. Today the apex and `media` resolve to Cloudflare (proxied), and `www` is a CNAME to `purple-phoenix.github.io`. The records used at setup were:

| Type | Host | Answer | TTL |
|------|------|--------|-----|
| ALIAS | (blank) | `purple-phoenix.github.io` | 600 |
| CNAME | `www` | `purple-phoenix.github.io` | 600 |
| CNAME | `media` | `<R2 bucket public hostname>` (set after R2 setup, see step 1) | 600 |

If an apex ALIAS/CNAME doesn't work cleanly, use 4 A records on apex instead:
- `185.199.108.153`
- `185.199.109.153`
- `185.199.110.153`
- `185.199.111.153`
(and optionally the matching AAAA records: `2606:50c0:8000::153` through `2606:50c0:8003::153`)

**Then in the GitHub repo settings:**
1. Settings → Pages → Custom domain → enter `jtworldteacher.com` → Save.
2. Wait ~1-5 min for DNS to propagate and GH Pages to provision HTTPS.
3. Check the "Enforce HTTPS" box once it's offered.

**Audio host:** Set the R2 bucket's public custom domain to `media.jtworldteacher.com` (Cloudflare R2 → Settings → Custom Domains). Episode `audioUrl`s in the markdown should then look like `https://media.jtworldteacher.com/episodes/<slug>.m4a`. Keeping audio on its own subdomain means we can swap hosts later (move from R2 to S3, etc.) by changing one DNS record — episode URLs stay valid forever.

## Per-episode workflow

For each Space you want to publish:

### 1. Download + transcribe

See [`catalog/WORKFLOW.md`](catalog/WORKFLOW.md). Whisper needs a 16 kHz mono WAV, not the `.m4a`. You'll end up with:
- `catalog/spaces/audio/YYYY-MM-DD-slug.m4a`
- `catalog/spaces/transcripts/YYYY-MM-DD-slug.txt` and `.vtt`

Then trim the audio to the show (hold music and pre-show chatter at the start, dead air at the end, nothing inside), and shift the transcript to match. The procedure is in AGENTS.md, "Episodes are edited to the show". Every later step uses the edited file.

### 2. Upload audio to R2

Easiest is the dashboard: R2 → bucket → Upload → drop the `.m4a` into an `episodes/` folder. Or use `rclone`:

```bash
# one-time rclone config
rclone config   # follow prompts: New remote → name "r2" → S3 → Cloudflare R2 → paste keys

# upload (keep the MP4 MIME type; rclone on macOS would otherwise send audio/mp4a-latm)
rclone copy catalog/spaces/audio/YYYY-MM-DD-slug.m4a r2:jtworldteacher-podcast/episodes/ \
  --metadata --metadata-set content-type=audio/mp4
```

The final URL will be `https://media.jtworldteacher.com/episodes/YYYY-MM-DD-slug.m4a`. After uploading and building the feed with the episode included (steps 3 and 4), run this from the repository root:

```bash
python3.13 catalog/scripts/check_feed_audio.py site/dist/feed.xml
```

The read-only check compares the declared type and byte length with each enclosure's HTTP headers (the `HEAD` response must carry exactly one `Content-Length`, and it must equal the declared length; two `Content-Length` headers fail in either order, and so does the same value sent twice) and checks that a one-byte range request (`bytes=0-0`) returns `206` with `Content-Range: bytes 0-0/<length>` (and `Content-Length: 1` when supplied). The range response may leave out `Content-Type`, but if it sends one it must match the declared audio type, the same way the `HEAD` type is compared below; a `206` labelled `text/html`, another audio format or any other type fails, and so do two `Content-Type` headers, even matching ones, because that response is what a podcast player receives. It requires each checked episode item to have exactly one enclosure, continues checking other valid items in whole-feed mode when an item fails that count, and exits nonzero if any item or enclosure fails. Run the same command without the path to check the live feed.
The declared type must name one audio format, such as `audio/mp4` or `audio/mpeg`, and the server must send exactly one `Content-Type` that matches it; case and anything after a `;` are ignored. A type such as `text/html`, `audio/*` or `audio/` fails even if the server sends the same value, and the check reports it without contacting the audio host:

```text
FAIL https://media.example.com/episode.m4a
  enclosure type must name one audio format, such as audio/mp4, not 'text/html'
```

To fix it, correct `audioType` in the episode's markdown, rebuild the feed and run the check again.

A range response that names a different format is reported on the `range:` part of the line, after any byte-range problem:

```text
FAIL https://media.example.com/episode.m4a
  type: audio/mp4 -> audio/mp4 | length: 1234 -> 1234 | HEAD: HTTP 200 | range: HTTP 206 (bytes 0-0/1234; conflicting Content-Type: 'text/html; charset=utf-8', expected audio/mp4)
```

This usually means the host or a proxy sent an error page for range requests. Fix the type set on the object or the rule that rewrites it, then run the check again.

Add `--episode SLUG_OR_URL` to check a single episode by its page slug or full enclosure URL. For example, run `python3.13 catalog/scripts/check_feed_audio.py site/dist/feed.xml --episode YYYY-MM-DD-slug` after adding an episode.
Each episode needs its own audio file. If two or more episode items list the same enclosure URL (for example, a copied episode page whose `audioUrl` was never changed), the check fails and names every item that uses it, before contacting the audio host:

```text
FAIL shared audio https://media.example.com/episodes/2026-01-07-first.m4a
  used by item 1 (2026-01-07-first) and item 2 (2026-01-14-second); each episode needs its own audio file
```

URLs must match exactly to count as shared, so a different query string is a different file, and a page slug does not have to match its audio file name. With `--episode`, the check fails only when the selected episode is one of the items sharing a URL; a shared URL elsewhere in the feed does not stop a single-episode check.
For each enclosure with a valid URL, type and byte length, the check sends one HEAD request and one one-byte range request to the live audio host. It writes nothing.

### 3. Create the episode markdown

`bash catalog/scripts/generate-episode-pages.sh` creates a stub page for every audio file that doesn't have one yet; it never overwrites. Or create `site/src/content/episodes/YYYY-MM-DD-slug.md` by hand. Follow the existing episodes:

```markdown
---
title: "Episode title"
pubDate: 2026-04-01
description: "Short one-line description for the RSS feed."
audioUrl: "https://media.jtworldteacher.com/episodes/YYYY-MM-DD-slug.m4a"
audioLength: 64460131   # exact bytes of the edited file — `stat -f "%z" file.m4a` on macOS
audioType: "audio/mp4"   # m4a / aac is audio/mp4; mp3 is audio/mpeg
duration: "1:30:22"     # hh:mm:ss
durationSeconds: 5422
episodeType: "full"     # full | trailer | bonus
explicit: false
draft: false            # set to true to keep it out of the feed while drafting
spaceUrl: "https://x.com/i/spaces/..."
spaceId: "1XXXXXXXXXX"
---

## About this episode

A few paragraphs on what the episode is about.

## Show notes

- Bulleted rundown of the segments

## Notable quotes

> "A line from the transcript."
```

The house style omits `episode:` and `summary:` in the frontmatter, even though the schema allows them. Don't embed the transcript in the page; it stays committed under `catalog/spaces/transcripts/`. To list the episode on the topic hubs, add it to `site/src/data/topics.ts`. Timestamps there are seconds into the edited audio.

### 4. Build + preview locally

Run the same catalog and site checks as the [pull request workflow](.github/workflows/catalog-tests.yml).
Start at the repository root on macOS:

```bash
python3.13 -m unittest discover -s catalog/scripts/tests -v
cd site
npm ci
npm run build   # validates frontmatter against src/content.config.ts and the topic map; regenerates dist/feed.xml
npm run test:head
npm run test:pubdate-tz
npm run test:topics
npm run test:quotes
npm run test:a11y
npm run test:nav-current
```

For dependency updates, run `npm audit --package-lock-only` from `site/` and save a copy of `dist/` from each clean build. Run `node scripts/compare-builds.mjs <before-output> <after-output>` to compare the HTML, feed and sitemap.

Preview from `site/`:

```bash
npm run dev
# open http://localhost:4321/podcast/ to verify the episode appears
# open http://localhost:4321/feed.xml to verify the RSS is valid
```

Validate the feed:

```bash
curl -s http://localhost:4321/feed.xml > /tmp/feed.xml
# then paste into https://podba.se/validate/ or https://castfeedvalidator.com/
```

### 5. Deploy

Commit on a branch and open a PR. Merging to `main` (any change under `site/**`) runs `.github/workflows/deploy.yml`, which builds the site and deploys it to GitHub Pages.

```bash
git switch -c add-episode-YYYY-MM-DD
git add site/src/content/episodes/YYYY-MM-DD-slug.md catalog/
git commit -m "Add episode: <title>"
git push -u origin HEAD   # then open the PR
```

## First-time directory submission

Do this **once**, after the first non-draft episode is live and the feed validates.

| Directory | Where | How long |
|---|---|---|
| **Apple Podcasts** | <https://podcastsconnect.apple.com/> → New Show → paste your feed URL | 1–7 days manual review |
| **Spotify** | <https://podcasters.spotify.com/> → Add or claim podcast → paste feed URL | Usually < 24 hr |
| **YouTube Music** | <https://podcasters.youtube.com/> → Add or claim → paste feed URL | < 24 hr |
| **Amazon Music** | <https://podcasters.amazon.com/> | < 48 hr |
| **iHeartRadio** | <https://www.iheart.com/content/submit-your-podcast/> | Variable |
| **Overcast, Pocket Casts, Castro, Castbox** | Auto-discovered once Apple accepts | — |

Save the public Spotify / Apple / YouTube URLs after submission and paste them into the platform links in:
- `site/src/pages/index.astro`
- `site/src/pages/podcast/index.astro`
- `site/src/pages/podcast/[slug].astro`
- `site/src/components/Footer.astro`

Spotify is already wired (`https://open.spotify.com/show/033LHLE9BxNUNTLSzmDqfC`). No public Apple or YouTube show URL has been confirmed yet, so both are plain text with the "soon" treatment.

While a destination is unavailable, keep it as `<span class="… is-soon">`, or leave out its `href` in `Footer.astro`. An `<a href="#">` still takes Tab, and Enter jumps to the top of the page; `npm run test:a11y` rejects it. When the real URL is confirmed, change the `<span>` to `<a href="…" class="link-u …" rel="noopener">`, matching the Spotify link beside it, and update the expected labels and links in `site/scripts/test-unavailable-links.py`. That browser check needs Python with Playwright, so it runs locally rather than in GitHub Actions. From the repository root, after a build:

```bash
python3 site/scripts/test-unavailable-links.py
```

## Audio player

Each player in `site/src/components/AudioPlayer.astro` starts as the browser's own audio controls. Its script swaps in the custom Play button and slider only after it has set that player up, so an episode still plays and seeks when scripts are turned off, the script is blocked or its setup fails part way. Only one set of controls shows at a time, and timestamp links (`#t=`) cue the custom player as before. With scripts off or blocked, the fallback starts from the beginning; if setup fails after reading the link, the fallback may still start from it.

If an episode fails to load, stops part way or is refused by the browser, the player in `site/src/components/AudioPlayer.astro` returns to Play and shows "Couldn't play the audio. Press play to try again." Screen readers announce it.

- The next press of Play tries again without a page refresh, from the timestamp link, slider position or place where the audio broke. It downloads the file again only after a media error.
- Nothing restarts by itself. A failure that arrives after the listener has pressed Pause, or started another player, shows no message.
- A slow load is not treated as a failure.

If you change the player, run the three browser checks after a build. They need Python with Playwright and FFmpeg, and run locally, from the repository root. The audio is generated, so the real audio host is never contacted:

```bash
python3 site/scripts/test-audio-player.py
python3 site/scripts/test-audio-recovery.py
python3 site/scripts/test-audio-fallback.py
```

## Mobile menu

Below 768px the header links move into a full-screen menu, a modal `<dialog>` in `site/src/components/Nav.astro`. The browser keeps Tab inside it and closes it on Escape.

- Opening it moves focus to Close, locks page scrolling and sets `aria-expanded="true"` on Menu.
- Escape or Close returns focus to Menu and restores scrolling.
- Widening the window to 768px closes it and moves focus to the same link in the desktop header, or to the site logo if Close had focus. If Menu had focus with the menu closed, the logo takes it.

If you change the menu or that breakpoint, run the browser check after a build. Like the checks above, it needs Python with Playwright and runs locally, from the repository root:

```bash
python3 site/scripts/test-mobile-menu.py
```

## Episode rows

On `/podcast/`, the title is each row's one link for keyboards and screen readers. The cover and the play icon open the same page for pointers only, so they carry `tabindex="-1"` and `aria-hidden="true"`. `npm run test:a11y` rejects a row with any other number of keyboard stops. If you change the rows, also run the browser check after a build. It needs Python with Playwright and runs locally, from the repository root:

```bash
python3 site/scripts/test-podcast-rows.py
```

## Page for wrong addresses

GitHub Pages answers any address with no file behind it with `404.html`, built from `site/src/pages/404.astro`. Its links (home, all episodes, all topics) start from the build base, because the same file is served at every depth, such as `/podcast/nope/extra/`. The layout's `noindex` prop marks it for search engines and drops its canonical address, and `sitemap.xml.ts` leaves it out. `npm run test:head` fails if the file is missing, loses a link, loses `noindex` or enters the sitemap.

If you change that page, run its browser check after a build. It serves `404.html` for wrong addresses the way the host does, blocks every script and follows each link by keyboard at a phone and a desktop width. Like the checks above, it needs Python with Playwright and runs locally, from the repository root (add `--base /your/base/` for a build made with `--base`):

```bash
python3 site/scripts/test-not-found.py
```

## File layout

```
site/
├── astro.config.mjs           # site URL (https://jtworldteacher.com)
├── src/
│   ├── content.config.ts      # episode schema
│   ├── content/
│   │   └── episodes/
│   │       └── YYYY-MM-DD-slug.md     # one per episode
│   ├── data/
│   │   └── topics.ts                   # topic hubs: topic → episodes + timestamps
│   ├── layouts/
│   │   └── Layout.astro
│   └── pages/
│       ├── index.astro                 # home
│       ├── 404.astro                   # page for wrong addresses (noindex, not in the sitemap)
│       ├── feed.xml.ts                 # RSS feed (the podcast feed)
│       ├── podcast/
│       │   ├── index.astro             # episode list
│       │   └── [slug].astro            # episode detail page (#t=<seconds> cues the player)
│       └── topics/
│           ├── index.astro             # /topics/ index
│           └── [topic].astro           # one page per topic
└── public/
    ├── CNAME                           # custom domain for GH Pages
    └── podcast-cover.jpg               # 3000×3000 cover art
```

## Notes & gotchas

- **`audioLength` is required by Apple Podcasts** — it must be the exact byte count of the file on R2. Get it via `stat -f "%z" file.m4a` (macOS) or `wc -c < file.m4a`.
- **m4a/AAC mimetype is `audio/mp4`**, not `audio/m4a`. Don't change this.
- **Don't move audio URLs after publishing** — clients cache enclosure URLs; a moved file = no episode for some listeners.
- **Don't change the feed URL after submitting** — same reason, but worse: total subscriber loss. Use a custom domain from day one.
- **Episode `draft: true`** keeps an episode in the repo but out of the RSS feed and the site episode list. Useful for staging. A draft episode that is still listed in `site/src/data/topics.ts` fails the build, so remove it there first.
