# Peak Mind shorts

Vertical (1080x1920) videos for X and YouTube Shorts, made from the approved clips in `../clips/`.

The look is type only, with no generated imagery: the voice is JT's and real, and AI art next to it reads as "AI slop" (decided with Matt on 2026-11-01).
Each video has a headline, word-by-word captions with the spoken word highlighted, "Recorded live on X" with the date, a live waveform and @PeakMindShow.

- `align_words.py`: word timings from whisper.cpp DTW, shifted 0.05 s earlier and snapped out of pauses. The default timestamps drifted, putting 18 of 119 words inside pauses on clip #1.
- `render_short.py`: draws frames with Pillow and pipes them to ffmpeg, because the Homebrew ffmpeg has no libass or drawtext. `--bleep` puts a tone over swears and masks them in the captions. Filler words stay in the audio but are left out of the captions.
- `week.py render|kit <week-NN.json>`: renders a week's clips into `~/Downloads/JT social clips/Shorts/` and writes `week-NN-kit.md`, which holds the X post text, YouTube title and description, and post date for each clip. Every link points to the Peak Mind Spotify show (Matt, 2026-11-01).

Clips that swear get two files: an uncensored one for X and a bleeped one for YouTube.
Nothing posts automatically. Each week's kit is approved by Matt before anything is scheduled.

The swear check matches whole caption tokens after stripping punctuation and ignoring case. It covers the existing words, common plurals and inflections such as `shits`, `bitches`, `assholes`, `fuckin'`, and `goddamned`, plus selected compounds such as `motherfuckers`, `shithead`, and `cluster-fuck`. Clean lookalikes such as `assess`, `classic`, and `shitake` pass. The same check selects timed words to bleep and masks all but their first letter in the bleeped captions.

Run the catalog tests from the repo root with `python3.13 -m unittest discover -s catalog/scripts/tests`. The shorts tests use synthetic word timings and stub the renderer dependencies and subprocesses.

Set `output_subdir` on each clip (for example, `week-03`) to keep its videos below the Shorts folder; rendering, kit paths and staging all use that subfolder. `audio` may be an absolute path to a saved isolated cut.

Week files may include `caption`, `episode_title` and `hashtags` for transcript-grounded copy from Studio, plus `review_url`, `duration_seconds` and `why` for review. Set `promote_live: false` to omit live-show promotion. List optional `spare: true` clips after the dated slots with `post_on: null`; the kit labels them as undated spares. Staging requires approved dated clips. With `--dated-only`, it skips spares and undated clips.

The `week-NN-dropped.json` files record clips removed from the week's schedule. The `week-NN-held.json` files record clips held for a decision. The kit writes local review copy for both without scheduling or posting anything. It labels clips without a posting date as `UNDATED` or `SPARE`.

When the kit reads a clip note, it looks up the moment by its heading number. It reads Caption and Hashtags fields on plain lines, list items starting with `-`, `*` or a number, and blockquotes starting with `>`.

## Scheduling (after Matt approves the week's kit)

Stage the approved clips with `week.py stage <week.json>` on the mini (see below). Wait until nobody else is using the shared browser, including for Spotify. In Bash at the repo root, run `source catalog/social/shorts/browser/x.sh`. This loads `youtube.sh`, runs `mini-browser start peak-mind-social` and sets AXI to attach at `http://127.0.0.1:9338` in session `pm-shorts`. For YouTube alone, source `youtube.sh` directly. If the launcher is missing or fails, stop. Do not start a separate Chrome or stop the shared browser. Delete `.upload-tmp/` when finished.

For the first approved YouTube clip, check `$A pages` for the intended browser, then run `upload_new "$PWD/.upload-tmp/yt-02.mp4"` (replace `02` with its staged number). Check the filename and the title field in Studio before filling in details. Selecting the file starts an upload. The helper waits for the title field and leaves the video unscheduled.

All three helpers try AXI first and look for the YouTube title field, X video scrubber or TikTok “Uploaded” message. If selection fails or goes unconfirmed, they check that the same single file input is empty and has not reported a selection on the expected page (inside the composer dialog on X) before trying `node catalog/scripts/cdp_set_file_input.mjs` once on port 9338. The script needs Node with built-in WebSocket support and exactly one matching tab. If the helper stops, check for an existing upload or draft before retrying.

Week 1 was scheduled this way on 2026-11-01: 7 YouTube Shorts and 7 X posts, Mon/Wed/Fri at 12:00 PM ET. Week 2 was scheduled the same way on 2026-11-16: 8 YouTube Shorts and 8 X posts from Nov 18 to Dec 4 (Letting go of resentment held while Matt checks with JT). Week 3 (eleven daily slots from Nov 17 to Dec 6, Dec 5 left empty) was scheduled on 2026-11-15: all 11 on X, but only 2 on YouTube before the daily upload limit stopped it.

- **YouTube Studio:** upload, then fill in title, description and "not made for kids". Click Next three times, open **Schedule**, then set the date and time.
  - The time options use a narrow no-break space ("12:00 PM"), so typing a time doesn't work.
  - On some screens the time list saves one slot off from the option clicked. `set_noon` keeps trying until the field reads 12:00 PM.
  - Confirm success with the "will be set to public on …" message (it also has a narrow no-break space before PM, and may end "after the standard definition (SD) finishes processing"), not by reading the page summary, which gets cut off when the Shorts list is behind the dialog.
  - If a run leaves drafts, finish them from the video's own page (`studio.youtube.com/video/<id>/edit` → **Edit draft**).
  - **Daily upload limit:** the channel is unverified, and about 10 uploads in 24 hours trips "Daily upload limit reached. Upload more videos daily after a one-time verification or wait 24 hours." It shows only in the upload dialog's file row, after the title is already filled in, and the upload is discarded silently, so `finish` reports UNCONFIRMED and no draft appears. Check the dialog text for it before scheduling, never click **Verify** (it is Matt's call), and split a big week across two days.
  - `set_noon` can loop on "12:00 AM" when the time reads back with an escaped narrow no-break space. Clicking the input, then the visible `tp-yt-paper-item` whose text is "12:00 PM", and checking the value in the page works. Don't press Escape to recover: it closes the dialog and leaves a draft.
- **X:** the composer's **Schedule post** panel (`data-testid=scheduleOption`) has six selects (Month, Day, Year, Hour, Minute, AM/PM). Set them with the native value setter and a `change` event. `xpost <n> <day> '<expected date text>' [month]` uploads, types and schedules one post; month defaults to 11, so pass 12 for December slots.
  - Only click the button when it reads **Schedule** and the panel says "Will send on <date> at 12:00 PM". Never click it while it says **Post**.
  - Check the result at `x.com/compose/post/unsent/scheduled`.
  - Editing a scheduled post doesn't save, so to change one, make a new scheduled post and delete the old one (Edit, tick it, Delete). X drops a typed opening quotation mark; `xtype` puts it back.
- **TikTok Studio** (signed in as peakmindshow): `source catalog/social/shorts/browser/tiktok.sh` after `x.sh`, then `tslot <n> <YYYY-MM-DD>` per post. It uploads the YouTube file (bleeped where a clip has one), uses the X post text as the caption, picks **Schedule**, the date and 12:00, and confirms the row in the content list. To stage two weeks at once, stage each, keep the first `posts.json` aside, and merge the two lists. Week 2 and week 3 (19 posts, Nov 17 to Dec 6) were scheduled this way on 2026-11-16.
  - The schedule window runs about 30 days ahead (on Nov 16 the last selectable day was Dec 15).
  - Times are 24-hour in the browser's zone ("(GMT-5) Local Time"); the list shows "Nov 17, 12:00 PM (GMT-5) New York" with a narrow no-break space before PM, so normalise whitespace before matching.
  - Dismiss "Turn on automatic content checks?" with **Cancel** and "New editing features added" with **Got it**. Choosing Schedule asks "Allow your video to be saved for scheduled posting?": **Allow**.
  - Wait for the helper to confirm "Uploaded" before continuing. If the Mac sleeps mid-run the schedule is lost silently, so keep it awake (`caffeinate`).
  - The content list is virtualised (about nine rows render at a time). Scroll its container in steps to see every row.
- **Instagram:** instagram.com's composer has no scheduling for Reels (Advanced settings has only hide counts and comments), only **Share**, which posts at once. Meta Business Suite would schedule, but it needs a separate Meta login, which is Matt's call. Nothing is scheduled on Instagram yet.

## Mac mini review batches

Set `PEAK_MIND_SHORTS_DIR=/Users/mtmccarthy/peak-mind-shorts` for both `week.py render` and `week.py kit`. Output subfolders and word caches then stay on the mini. The mini's existing renderer environment is `/Users/mtmccarthy/astroai-social-studio/venv/bin/python` (Pillow and NumPy); use that Python for `week.py`.

Week 4 lives in `/Users/mtmccarthy/peak-mind-shorts/week-04/`. The read-only `review_server.py` supports byte ranges for seeking and listens only on `127.0.0.1:5490`. Its installed copy is `/Users/mtmccarthy/peak-mind-shorts/.server/review_server.py`, started by `~/Library/LaunchAgents/com.peakmind.shorts-review.plist` at login and restarted on failure. Restart it with `launchctl kickstart -k gui/$(id -u)/com.peakmind.shorts-review`. After a cold reboot, the user's GUI login is required for LaunchAgents.

Tailscale Serve exposes only port 5490 to the tailnet at <https://matts-mac-mini.tailebcf61.ts.net:5490/>. Existing Serve and Funnel routes are left alone. Nothing in this workflow posts or schedules clips.

## Scheduling from the Mac mini

Scheduling moved to the mini on 2026-11-16 because it never sleeps. Run the browser helpers there with `mini-browser` and `chrome-devtools-axi` on PATH.

- Home is `/Users/mtmccarthy` (the MacBook's is `/Users/mattmccarthy`). Videos live in `/Users/mtmccarthy/peak-mind-shorts/`: week 2 at its top level, weeks 3 and 4 in `week-03/` and `week-04/`. Week 2 and 3 were copied there on 2026-11-16 from the MacBook's `~/Downloads/JT social clips/Shorts/` with Taildrop (`tailscale file cp` on the MacBook, `tailscale file get <dir>` on the mini, then sorted into folders by clip number). Taildrop is flat, so check sizes and move files by hand. SSH from the mini to the MacBook is refused, and the MacBook does not yet trust the mini's host key, so rsync was not used.
- Run `week.py` with the renderer venv and the Shorts folder set, from the repo root:
  `PEAK_MIND_SHORTS_DIR=/Users/mtmccarthy/peak-mind-shorts /Users/mtmccarthy/astroai-social-studio/venv/bin/python -I catalog/social/shorts/week.py stage catalog/social/shorts/week-NN.json`. `PEAK_MIND_CLIPS_SRC` overrides the source-audio folder for `render`, though recent week files give absolute audio paths.
- A week file with undated spares (week 4 has three) needs `stage ... --dated-only` once Matt has approved exactly the dated slots. Without the flag `stage` still refuses, so a spare is never staged by accident.
- Check the signed-in account before selecting any files. If a site shows a sign-in or 2FA screen, stop and ask Matt.
- Wrap long runs in `caffeinate -dimsu` so the display and disk stay awake while Chrome uploads.
- `xpost` now reads the zero-padded staged file (`x-02.mp4`), matching what `stage` writes, so single-digit clip numbers work.
