import { readdirSync, readFileSync } from "node:fs";
import { basename, dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { marked } from "marked";

const siteRoot = join(dirname(fileURLToPath(import.meta.url)), "..");
const episodesDir = join(siteRoot, "src/content/episodes");
const transcriptsDir = join(siteRoot, "../catalog/spaces/transcripts");
// Apostrophes and hyphens inside words do not make a sound standalone.
const fillerSound = /(?<![\p{L}\p{N}]['’\u002D\u2010\u2011]?)(?:uh|um|er|ah|hmm)(?!['’\u002D\u2010\u2011]?[\p{L}\p{N}])/giu;

function words(text) {
  return text.toLowerCase().replaceAll("’", "'").match(/[\p{L}\p{N}]+(?:'[\p{L}\p{N}]+)*/gu) ?? [];
}

function matchingPassage(quote, transcript) {
  // A marked omission can bridge up to 25 words. Keep longer excerpts separate.
  const parts = quote.split(/\u2026|\.{3,}/).map(words).filter(part => part.length > 0);
  if (!parts.length) return false;
  const escapedParts = parts.map(part => part.join(" "));
  const gap = " (?:[^ ]+ ){0,25}";
  return new RegExp(`(?:^| )${escapedParts.join(gap)}(?: |$)`, "u").test(transcript);
}

const failures = [];
let checked = 0;
let episodes = 0;
for (const file of readdirSync(episodesDir).filter(file => file.endsWith(".md")).sort()) {
  const page = readFileSync(join(episodesDir, file), "utf8");
  const [, frontmatter = "", body = page] = page.match(/^---\r?\n([\s\S]*?)\r?\n---\r?\n([\s\S]*)$/) ?? [];
  let inQuotes = false;
  const quotes = [];
  for (const token of marked.lexer(body)) {
    if (token.type === "heading" && token.depth <= 2) {
      inQuotes = token.depth === 2 && /^(?:notable )?quotes$/i.test(token.text);
    } else if (inQuotes && token.type === "blockquote") {
      quotes.push(token.text);
    } else if (inQuotes && token.type !== "space") {
      failures.push(`${file}: use Markdown blockquotes in the quotes section`);
    }
  }
  if (!quotes.length) continue;

  const audioUrl = frontmatter.match(/^audioUrl:[ \t]*["']?(https?:\/\/[^"'\s]+)/m)?.[1];
  const audioFile = audioUrl ? basename(new URL(audioUrl).pathname) : "";
  if (!audioFile.endsWith(".m4a")) {
    failures.push(`${file}: no .m4a audioUrl to identify the transcript`);
    continue;
  }
  const transcriptFile = audioFile.replace(/\.m4a$/, ".txt");
  let transcript;
  try {
    transcript = words(readFileSync(join(transcriptsDir, transcriptFile), "utf8")
      .replace(fillerSound, " ")).join(" ");
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
    failures.push(`${file}: missing transcript ${transcriptFile}`);
    continue;
  }

  episodes++;
  for (const quote of quotes) {
    checked++;
    // Speaker labels are editorial metadata. This check verifies the spoken words.
    const spoken = quote.match(/^(?:[^"“\n]+: )?["“]([\s\S]*)["”](?: \([^"“”()\n]+\)| \u2014 [^"“”\n]+)?$/)?.[1] ?? quote;
    if (spoken.search(fillerSound) !== -1) {
      failures.push(`${file}: quote contains a filler sound: ${quote}`);
    } else if (!matchingPassage(spoken, transcript)) {
      failures.push(`${file}: quote has no matching passage in ${transcriptFile}: ${quote}`);
    }
  }
}

if (failures.length || checked === 0) {
  for (const failure of failures) console.error(`FAIL: ${failure}`);
  console.error(`${failures.length} errors after checking ${checked} quotes across ${episodes} episodes`);
  process.exitCode = 1;
} else {
  console.log(`ok: ${checked} quotes match their transcripts across ${episodes} episodes`);
}
