#!/usr/bin/env node
/**
 * Regression: every mention in src/data/topics.ts must point at a real moment.
 *
 * For each mention:
 *   - the episode page exists and is not a draft;
 *   - the time (whole seconds) equals the start of a cue in the episode's
 *     transcript (catalog/spaces/transcripts/<audio-slug>.vtt) cut down to the
 *     whole second (floor, not rounded);
 *   - the time is inside the episode's durationSeconds.
 *
 * A cue start alone does not prove a link opens on the passage its note
 * describes. For links checked by reading the transcript, PINNED fixes the
 * words each must open on and any claim cut from its note because the
 * transcript does not carry it near the link.
 *
 * The transcript is found through the episode page's audioUrl, because two
 * episodes have a page name that differs from their audio name.
 *
 * Run with: npm run test:topics
 */

import { readFileSync, existsSync } from "node:fs";
import { dirname, join, basename } from "node:path";
import { fileURLToPath } from "node:url";

const siteRoot = join(dirname(fileURLToPath(import.meta.url)), "..");
const repoRoot = join(siteRoot, "..");
const { TOPICS } = await import(join(siteRoot, "src/data/topics.ts"));

function frontmatterValue(text, key) {
  const m = text.match(new RegExp(`^${key}:\\s*"?([^"\\n]+?)"?\\s*$`, "m"));
  return m ? m[1] : null;
}

// Seconds -> text of the first cue starting in that second.
function cueStarts(vtt) {
  const starts = new Map();
  const re = /^(\d+):(\d{2}):(\d{2})\.\d{3}\s+-->[^\n]*\n([^\n]*)/gm;
  let m;
  while ((m = re.exec(vtt))) {
    const t = Number(m[1]) * 3600 + Number(m[2]) * 60 + Number(m[3]);
    if (!starts.has(t)) starts.set(t, m[4].trim());
  }
  return starts;
}

// [topic, episode slug, seconds, words the first cue at that second opens with,
//  phrase the note must no longer contain (or null)]
const PINNED = [
  ["psychic-gene", "2026-01-27-the-empire-never-ended-secret-of-the-psychic-gene", 202, "So there's, and I'll repeat it", null],
  ["saturn-neptune", "2026-01-20-thunderdome-saturn-neptune-and-the-archons", 6670, "Everyone is going to think they're awakening.", null],
  ["astro-rv", "2025-05-31-astro-rv-project-morgan-farrell", 3970, "Um, and at that time, you know, I was really interested in the idea of merging astrology and RV", "event detail"],
  ["archons", "2025-07-16-human-nature-and-the-paranormal", 10010, "Um, I don't support worshiping planets", "toll houses"],
  ["simulation", "2026-07-05-american-disclosure", 3381, "Talking about", null],
  ["technical-remote-viewing", "2026-04-25-technical-remote-viewing", 387, "So, that having been said, I finally said", null],
  ["astro-rv", "2026-03-19-the-long-emergency", 5814, "What I am saying is that they see", null],
  ["disclosure", "2026-05-08-disclosure-and-technical-remote-viewing", 4038, "The reason that what Morgan said made me think of that", null],
  ["archons", "2026-05-08-disclosure-and-technical-remote-viewing", 10997, "I don't have", "space dicks"],
  ["technical-remote-viewing", "2025-05-28-bigfoot-state-of-reality-morgan-dan", 16287, "the big", null],
  ["the-hierarchy", "2026-04-29-oriental-archons", 5013, "Uh, when we talk about like immortals", null],
  ["ufox", "2026-05-08-disclosure-and-technical-remote-viewing", 528, "So, yeah, he was doing some work", null],
  ["simulation", "2025-05-31-astro-rv-project-morgan-farrell", 5870, "And really, astrology was developed in Mesopotamia", "Sentient World Simulation"],
  ["technical-remote-viewing", "2026-09-02-technical-remote-viewing-and-the-kill-shot", 1344, "Uh, the original structured method was called CRV", null],
  ["vedic-astrology", "2026-09-16-the-world-tree-and-the-eclipse-in-leo", 4848, "i've mentioned this i think in our first podcast episode", null],
  ["technical-remote-viewing", "2025-06-27-thinking-about-world-war-3", 9453, "This is, um, the future forecasting group.", null],
  ["technical-remote-viewing", "2026-04-05-astro-rv-alert", 1250, "As soon as, um, Bark Like told me", "WAR data"],
  ["archons", "2025-05-28-bigfoot-state-of-reality-morgan-dan", 9829, "we have", null],
  ["archons", "2026-04-02-the-against-the-archons-emergent-archetype-in-media", 874, "And the, against the Archon's name", "Dungeon Crawler Carl"],
];

const episodeCache = new Map();
function loadEpisode(slug) {
  if (episodeCache.has(slug)) return episodeCache.get(slug);
  let info = { error: null };
  const page = join(siteRoot, "src/content/episodes", `${slug}.md`);
  if (!existsSync(page)) {
    info.error = `no episode page ${slug}.md`;
  } else {
    const text = readFileSync(page, "utf8");
    const audioUrl = frontmatterValue(text, "audioUrl");
    const duration = Number(frontmatterValue(text, "durationSeconds"));
    const draft = frontmatterValue(text, "draft") === "true";
    const audioSlug = audioUrl ? basename(audioUrl).replace(/\.m4a$/, "") : null;
    const vttPath = audioSlug
      ? join(repoRoot, "catalog/spaces/transcripts", `${audioSlug}.vtt`)
      : null;
    if (draft) info.error = "episode is a draft";
    else if (!audioSlug || !duration) info.error = "missing audioUrl or durationSeconds";
    else if (!existsSync(vttPath)) info.error = `no transcript at ${vttPath}`;
    else info = { error: null, duration, starts: cueStarts(readFileSync(vttPath, "utf8")) };
  }
  episodeCache.set(slug, info);
  return info;
}

let checked = 0;
const failures = [];
for (const topic of TOPICS) {
  for (const ep of topic.episodes) {
    const info = loadEpisode(ep.slug);
    for (const m of ep.mentions) {
      checked++;
      const where = `${topic.id} / ${ep.slug} @ ${m.t}s`;
      if (info.error) failures.push(`${where}: ${info.error}`);
      else if (!Number.isInteger(m.t) || m.t < 0) failures.push(`${where}: time is not a whole number of seconds`);
      else if (m.t > info.duration) failures.push(`${where}: past durationSeconds (${info.duration})`);
      else if (!info.starts.has(m.t)) failures.push(`${where}: no transcript cue starts at this second`);
    }
  }
}

let pinned = 0;
for (const [topicId, slug, t, opensWith, cut] of PINNED) {
  pinned++;
  const where = `pinned ${topicId} / ${slug} @ ${t}s`;
  const ep = TOPICS.find((x) => x.id === topicId)?.episodes.find((e) => e.slug === slug);
  const mention = ep?.mentions.find((m) => m.t === t);
  const cue = loadEpisode(slug).starts?.get(t) ?? "";
  if (!mention) failures.push(`${where}: no mention at this time`);
  else if (cut && mention.note.includes(cut)) failures.push(`${where}: note still says "${cut}"`);
  if (!cue.startsWith(opensWith)) failures.push(`${where}: transcript opens on "${cue}", expected "${opensWith}"`);
}

if (failures.length) {
  for (const f of failures) console.error(`FAIL: ${f}`);
  console.error(`${failures.length} failures across ${checked} mentions and ${pinned} pinned links`);
  process.exit(1);
}
console.log(`ok: all ${checked} topic mentions point at a cue start inside the episode; ${pinned} pinned links open on their recorded words`);
