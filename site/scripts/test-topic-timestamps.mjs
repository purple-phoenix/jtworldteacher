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

const siteRoot = join(dirname(fileURLToPath(import.meta.url)), "..");
const repoRoot = join(siteRoot, "..");
const defaultEpisodesDir = join(siteRoot, "src/content/episodes");
const defaultTranscriptsDir = join(repoRoot, "catalog/spaces/transcripts");
const TARGET_KEYS = new Set(["draft", "audioUrl", "durationSeconds"]);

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

function parseScalar(raw) {
  const trimmed = raw.trimStart();
  if (!trimmed || trimmed.startsWith("#")) {
    return { ok: true, value: "", quoted: false };
  }
  if (trimmed.startsWith('"')) {
    let out = "";
    let i = 1;
    let closed = false;
    while (i < trimmed.length) {
      const ch = trimmed[i];
      if (ch === "\\") {
        if (i + 1 >= trimmed.length) {
          return { ok: false, error: "unterminated escape in double-quoted value" };
        }
        const next = trimmed[i + 1];
        const escapes = { '"': '"', "\\": "\\", "/": "/", n: "\n", r: "\r", t: "\t" };
        out += escapes[next] ?? next;
        i += 2;
      } else if (ch === '"') {
        closed = true;
        i++;
        break;
      } else {
        out += ch;
        i++;
      }
    }
    if (!closed || !/^[ \t]*(?:#.*)?$/.test(trimmed.slice(i))) {
      return { ok: false, error: "invalid double-quoted value" };
    }
    return { ok: true, value: out, quoted: true };
  }
  if (trimmed.startsWith("'")) {
    let out = "";
    let i = 1;
    let closed = false;
    while (i < trimmed.length) {
      const ch = trimmed[i];
      if (ch === "'") {
        if (trimmed[i + 1] === "'") {
          out += "'";
          i += 2;
        } else {
          closed = true;
          i++;
          break;
        }
      } else {
        out += ch;
        i++;
      }
    }
    if (!closed || !/^[ \t]*(?:#.*)?$/.test(trimmed.slice(i))) {
      return { ok: false, error: "invalid single-quoted value" };
    }
    return { ok: true, value: out, quoted: true };
  }
  const value = trimmed.replace(/[ \t]+#.*$/, "").trim();
  return { ok: true, value, quoted: false };
}

export function parseEpisodeFrontmatter(text) {
  const frontmatter = extractFrontmatter(text);
  if (frontmatter === null) {
    return { error: "missing or unterminated frontmatter" };
  }
  const fields = new Map();
  // Match top-level keys only so indented YAML block scalars and nested maps cannot spoof fields.
  for (const line of frontmatter.split("\n")) {
    const match = line.match(/^([A-Za-z_][A-Za-z0-9_-]*)[ \t]*:[ \t]*(.*)$/);
    if (!match) continue;
    const [, key, raw] = match;
    if (!TARGET_KEYS.has(key)) continue;
    if (fields.has(key)) {
      return { error: `duplicate frontmatter key: ${key}` };
    }
    const parsed = parseScalar(raw);
    if (!parsed.ok) {
      return { error: `invalid ${key}: ${parsed.error}` };
    }
    fields.set(key, parsed);
  }

  let draft = false;
  if (fields.has("draft")) {
    const entry = fields.get("draft");
    if (entry.quoted || !/^(?:true|false)$/i.test(entry.value)) {
      return { error: `invalid draft value: ${entry.value || "(empty)"}` };
    }
    draft = entry.value.toLowerCase() === "true";
  }

  const audioUrl = fields.get("audioUrl")?.value ?? "";
  const rawDuration = fields.get("durationSeconds");
  let duration = null;
  let durationInvalid = false;
  if (rawDuration && rawDuration.value !== "") {
    const parsedDuration = Number(rawDuration.value);
    if (
      rawDuration.quoted ||
      !/^\d+$/.test(rawDuration.value) ||
      !Number.isSafeInteger(parsedDuration) ||
      parsedDuration <= 0
    ) {
      durationInvalid = true;
    } else {
      duration = parsedDuration;
    }
  }

  return { error: null, draft, audioUrl, duration, durationInvalid };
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
      if (!meta.audioUrl) missing.push("audioUrl");
      if (meta.duration === null && !meta.durationInvalid) missing.push("durationSeconds");
      if (missing.length) {
        info.error = `missing ${missing.join(" and ")}`;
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
