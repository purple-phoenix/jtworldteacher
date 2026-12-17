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
 * Episode metadata (draft, audioUrl, durationSeconds) is read only from the
 * delimited frontmatter at the top of the Markdown file, never from body text.
 * The transcript is found through the episode page's audioUrl, because two
 * episodes have a page name that differs from their audio name.
 *
 * Run with: npm run test:topics
 */

import { readFileSync, existsSync, realpathSync } from "node:fs";
import { dirname, join, basename, resolve } from "node:path";
import { fileURLToPath } from "node:url";
// js-yaml is already in Astro's locked dependency tree (see test-head.mjs).
import { load } from "js-yaml";

const siteRoot = join(dirname(fileURLToPath(import.meta.url)), "..");
const repoRoot = join(siteRoot, "..");
const defaultEpisodesDir = join(siteRoot, "src/content/episodes");
const defaultTranscriptsDir = join(repoRoot, "catalog/spaces/transcripts");

export function extractFrontmatter(text) {
  const normalized = text.startsWith("\uFEFF") ? text.slice(1) : text;
  const lines = normalized.split(/\r?\n/);
  if (!/^---[ \t]*$/.test(lines[0] ?? "")) return null;
  for (let i = 1; i < lines.length; i++) {
    if (/^---[ \t]*$/.test(lines[i])) {
      return lines.slice(1, i).join("\n");
    }
  }
  return null;
}

export function parseEpisodeFrontmatter(text) {
  const frontmatter = extractFrontmatter(text);
  if (frontmatter === null) {
    return { error: "missing or unterminated frontmatter" };
  }
  let data;
  try {
    data = load(frontmatter);
  } catch (err) {
    return { error: `invalid frontmatter: ${err.reason || err.message}` };
  }
  if (data === undefined) {
    data = {};
  } else if (typeof data !== "object" || data === null || Array.isArray(data)) {
    return { error: "invalid frontmatter: expected key-value mapping" };
  }

  let draft = false;
  if (Object.hasOwn(data, "draft") && data.draft !== undefined) {
    if (typeof data.draft !== "boolean") {
      return { error: `invalid draft value: ${String(data.draft)}` };
    }
    draft = data.draft;
  }

  let audioUrl = "";
  let audioUrlInvalid = false;
  if (Object.hasOwn(data, "audioUrl") && data.audioUrl !== undefined && data.audioUrl !== null) {
    if (typeof data.audioUrl !== "string") {
      audioUrlInvalid = true;
    } else {
      audioUrl = data.audioUrl.trim();
    }
  }

  let duration = null;
  let durationInvalid = false;
  if (
    Object.hasOwn(data, "durationSeconds") &&
    data.durationSeconds !== undefined &&
    data.durationSeconds !== null &&
    data.durationSeconds !== ""
  ) {
    if (
      typeof data.durationSeconds !== "number" ||
      !Number.isSafeInteger(data.durationSeconds) ||
      data.durationSeconds <= 0
    ) {
      durationInvalid = true;
    } else {
      duration = data.durationSeconds;
    }
  }

  return { error: null, draft, audioUrl, audioUrlInvalid, duration, durationInvalid };
}

function cueStarts(vtt) {
  const starts = new Set();
  const re = /^(\d+):(\d{2}):(\d{2})\.\d{3}\s+-->/gm;
  let m;
  while ((m = re.exec(vtt))) {
    starts.add(Number(m[1]) * 3600 + Number(m[2]) * 60 + Number(m[3]));
  }
  return starts;
}

export function loadEpisode(
  slug,
  { episodesDir = defaultEpisodesDir, transcriptsDir = defaultTranscriptsDir, cache = null } = {},
) {
  if (cache?.has(slug)) return cache.get(slug);
  let info = { error: null };
  const page = join(episodesDir, `${slug}.md`);
  if (!existsSync(page)) {
    info.error = `no episode page ${slug}.md`;
  } else {
    const text = readFileSync(page, "utf8");
    const meta = parseEpisodeFrontmatter(text);
    if (meta.error) {
      info.error = meta.error;
    } else if (meta.draft) {
      info.error = "episode is a draft";
    } else {
      const missing = [];
      if (!meta.audioUrl && !meta.audioUrlInvalid) missing.push("audioUrl");
      if (meta.duration === null && !meta.durationInvalid) missing.push("durationSeconds");
      if (missing.length) {
        info.error = `missing ${missing.join(" and ")}`;
      } else if (meta.audioUrlInvalid) {
        info.error = "invalid audioUrl";
      } else if (meta.durationInvalid) {
        info.error = "invalid durationSeconds";
      } else {
        const audioSlug = basename(meta.audioUrl).replace(/\.m4a$/, "");
        const vttPath = audioSlug ? join(transcriptsDir, `${audioSlug}.vtt`) : null;
        if (!audioSlug) info.error = "invalid audioUrl";
        else if (!existsSync(vttPath)) info.error = `no transcript at ${vttPath}`;
        else info = { error: null, duration: meta.duration, starts: cueStarts(readFileSync(vttPath, "utf8")) };
      }
    }
  }
  cache?.set(slug, info);
  return info;
}

export function checkTopics(
  topics,
  { episodesDir = defaultEpisodesDir, transcriptsDir = defaultTranscriptsDir } = {},
) {
  const episodeCache = new Map();
  let checked = 0;
  const failures = [];
  for (const topic of topics) {
    for (const ep of topic.episodes) {
      const info = loadEpisode(ep.slug, { episodesDir, transcriptsDir, cache: episodeCache });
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
  return { checked, failures };
}

const isMain =
  Boolean(process.argv[1]) &&
  existsSync(process.argv[1]) &&
  realpathSync(resolve(process.argv[1])) === realpathSync(fileURLToPath(import.meta.url));

if (isMain) {
  const { TOPICS } = await import(join(siteRoot, "src/data/topics.ts"));
  const { checked, failures } = checkTopics(TOPICS);
  if (failures.length) {
    for (const f of failures) console.error(`FAIL: ${f}`);
    console.error(`${failures.length} of ${checked} mentions failed`);
    process.exit(1);
  }
  console.log(`ok: all ${checked} topic mentions point at a cue start inside the episode`);
}
