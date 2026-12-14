#!/usr/bin/env node
/**
 * Regression: date-only episode pubDates must render the frontmatter calendar
 * day even when the build runs in a US timezone (UTC-offset).
 *
 * Reproduces the scout finding: pubDate 2026-07-05 rendered as July 4 under
 * America/New_York because Intl.DateTimeFormat used local time on a UTC-midnight Date.
 *
 * Run with: TZ=America/New_York npm run test:pubdate-tz
 * (or via npm run test:pubdate-tz, which sets TZ)
 */

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFileSync, readdirSync, existsSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { XMLParser } from "fast-xml-parser";
import { load } from "js-yaml";
import { parse } from "parse5";

const siteRoot = join(dirname(fileURLToPath(import.meta.url)), "..");
const tz = process.env.TZ || "";

function fail(msg) {
  console.error(`FAIL: ${msg}`);
  process.exit(1);
}

function ok(msg) {
  console.log(`ok: ${msg}`);
}

if (tz !== "America/New_York") {
  fail(
    `expected TZ=America/New_York (got ${JSON.stringify(tz)}). ` +
      `This test only proves the bug under a non-UTC offset.`,
  );
}

// Sanity: same Date coercion as Astro/z.coerce.date() for "2026-07-05"
const coerced = new Date("2026-07-05");
if (coerced.toISOString() !== "2026-07-05T00:00:00.000Z") {
  fail(`unexpected Date coercion: ${coerced.toISOString()}`);
}

const localShifted = new Intl.DateTimeFormat("en-US", {
  month: "long",
  day: "numeric",
  year: "numeric",
}).format(coerced);
if (localShifted !== "July 4, 2026") {
  fail(
    `environment did not reproduce local shift (got ${JSON.stringify(localShifted)}; expected "July 4, 2026")`,
  );
}
ok("local formatting still shifts date-only UTC midnight to July 4 (precondition)");

const build = spawnSync("npm", ["run", "build"], {
  cwd: siteRoot,
  env: { ...process.env, TZ: "America/New_York" },
  encoding: "utf8",
  stdio: ["ignore", "pipe", "pipe"],
});
if (build.status !== 0) {
  console.error(build.stdout);
  console.error(build.stderr);
  fail(`astro build exited ${build.status}`);
}
ok("astro build completed under TZ=America/New_York");

function readDist(rel) {
  const p = join(siteRoot, "dist", rel);
  if (!existsSync(p)) fail(`missing build output: dist/${rel}`);
  return readFileSync(p, "utf8");
}

const home = readDist("index.html");
const episode = readDist("podcast/2026-07-05-american-disclosure/index.html");
const podcastIndex = readDist("podcast/index.html");
const feed = readDist("feed.xml");

function elements(node) {
  return [node, ...(node.childNodes ?? []).flatMap(elements)];
}

function attr(node, name) {
  return node?.attrs?.find((a) => a.name === name)?.value;
}

function byClass(node, name) {
  const matches = elements(node).filter((n) => attr(n, "class")?.split(/\s+/).includes(name));
  assert.equal(matches.length, 1, `expected one .${name}`);
  return matches[0];
}

function text(node) {
  return elements(node).filter((n) => n.nodeName === "#text").map((n) => n.value).join("").trim();
}

// A nearby link can repeat an older episode's title and date. Check the
// featured link and date together, allowing ties on the newest published day.
function checkHome(html, sources) {
  const episodes = sources.map(([slug, source]) => {
    const { title, pubDate, draft } = load(source.split(/^---$/m)[1]);
    return { slug, title, date: new Date(pubDate), draft };
  }).filter((e) => !e.draft);
  const newest = Math.max(...episodes.map((e) => e.date.getTime()));
  const card = byClass(parse(html), "latest__card");
  const link = elements(byClass(card, "latest__title")).find((n) => n.tagName === "a");
  const latest = episodes.find((e) =>
    e.date.getTime() === newest && attr(link, "href") === `/podcast/${e.slug}/`
  );
  assert(latest, "homepage must link to a latest published episode");
  assert.equal(text(link), latest.title, "homepage latest title");
  const date = elements(byClass(card, "latest__meta")).find((n) => n.tagName === "span");
  assert(date, "missing homepage latest date");
  const expected = new Intl.DateTimeFormat("en-US", {
    month: "short", day: "numeric", year: "numeric", timeZone: "UTC",
  }).format(latest.date);
  assert.equal(text(date), expected, "homepage latest date");
  return `${latest.title} (${expected})`;
}

const sources = [
  ["older", '---\ntitle: "Older"\npubDate: 2026-10-10\n---'],
  ["newer", "---\ntitle: 'Newer'\npubDate: 2026-10-20\n---"],
];
const fixture = `<article class="latest__card">
  <div class="latest__meta"><span>Oct 19, 2026</span></div>
  <h2 class="latest__title"><a href="/podcast/newer/">Newer</a></h2>
</article><a href="/podcast/older/">Older</a> Oct 10, 2026`;
assert.throws(() => checkHome(fixture, sources), /homepage latest date/);
checkHome(fixture.replace("Oct 19", "Oct 20"), sources);

const episodesDir = join(siteRoot, "src", "content", "episodes");
const episodes = readdirSync(episodesDir)
  .filter((f) => f.endsWith(".md"))
  .map((f) => [f.slice(0, -3), readFileSync(join(episodesDir, f), "utf8")]);
ok(`homepage shows ${checkHome(home, episodes)}`);

// Episode page uses long format: "Sunday, July 5, 2026"
if (!episode.includes("Sunday, July 5, 2026")) {
  fail(`episode page missing "Sunday, July 5, 2026"`);
}
if (episode.includes("July 4, 2026") || episode.includes("Saturday, July 4")) {
  fail(`episode page still shows July 4, timezone shift not fixed`);
}
ok('episode page shows "Sunday, July 5, 2026"');

// Podcast index entry for American Disclosure (not the legitimate Jul 4 episode).
// It may be the featured card or a list row depending on what's newest; in both
// the date sits just before the title text, so scope to the window ending at the
// last occurrence of the title (the heading, after any aria-label on the cover).
const titleAt = podcastIndex.lastIndexOf("American Disclosure");
if (titleAt < 0) fail("podcast index missing American Disclosure");
const featuredCtx = podcastIndex.slice(Math.max(0, titleAt - 700), titleAt);
if (!featuredCtx.includes("Sunday, July 5, 2026") && !featuredCtx.includes("Jul 5, 2026")) {
  fail(`podcast index American Disclosure missing July 5 formatted date`);
}
if (featuredCtx.includes("Jul 4, 2026") || featuredCtx.includes("July 4, 2026") || featuredCtx.includes("Saturday, July 4")) {
  fail(`podcast index American Disclosure still shows July 4, timezone shift not fixed`);
}
ok("podcast index shows July 5 for American Disclosure");

// RSS must keep emitting the correct calendar day (already correct; guard against regressions)
function disclosureDate(xml) {
  const { item } = new XMLParser().parse(xml).rss.channel;
  const items = Array.isArray(item) ? item : [item].filter(Boolean);
  return items.find((entry) => /^American Disclosure\.?$/.test(entry.title))?.pubDate;
}

const july4 = "Sat, 04 Jul 2026 00:00:00 GMT";
const july5 = "Sun, 05 Jul 2026 00:00:00 GMT";
for (const title of ["American Disclosure", "<![CDATA[American Disclosure.]]>"]) {
  const sample = (date) => `<rss><channel>
    <item>${date}<title>${title}</title></item>
    <item><title>Other</title><pubDate>${july5}</pubDate></item>
  </channel></rss>`;
  assert.equal(disclosureDate(sample("")), undefined, "undated item borrowed its neighbor's date");
  assert.equal(disclosureDate(sample(`<pubDate>${july4}</pubDate>`)), july4);
  assert.equal(disclosureDate(sample(`<pubDate>${july5}</pubDate>`)), july5);
}

const pubDate = disclosureDate(feed);
if (!pubDate) fail("could not find American Disclosure pubDate in feed.xml");
// e.g. Sun, 05 Jul 2026 00:00:00 GMT
if (!/05 Jul 2026/.test(pubDate) && !/Jul 05 2026/.test(pubDate)) {
  fail(`RSS pubDate for American Disclosure is not July 5: ${JSON.stringify(pubDate)}`);
}
if (/04 Jul 2026/.test(pubDate) || /Jul 04 2026/.test(pubDate)) {
  fail(`RSS pubDate shifted to July 4: ${JSON.stringify(pubDate)}`);
}
ok(`RSS pubDate still July 5 (${pubDate})`);

console.log("All pubDate timezone regression checks passed.");
