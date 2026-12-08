#!/usr/bin/env node
import { existsSync, readFileSync, readdirSync } from 'node:fs';
import { join, relative } from 'node:path';

const [before, after, ...extra] = process.argv.slice(2);
if (!before || !after || extra.length) {
  console.error('Usage: node scripts/compare-builds.mjs <before-output> <after-output>');
  process.exit(2);
}

function pagesAndXml(root) {
  return readdirSync(root, { recursive: true, withFileTypes: true })
    .filter((entry) => entry.isFile())
    .map((entry) => relative(root, join(entry.parentPath, entry.name)))
    .filter((path) => path.endsWith('.html') || path === 'feed.xml' || /^sitemap(?:-[\w-]+)?\.xml$/.test(path));
}

function hashedAssets(root) {
  const dir = join(root, '_astro');
  const assets = new Map();
  if (!existsSync(dir)) return assets;

  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    if (!entry.isFile()) continue;
    const match = /^(.+)\.[\w-]{8}(\.[\w]+)$/.exec(entry.name);
    if (!match) continue;
    const name = match[1] + '.[hash]' + match[2];
    const files = assets.get(name) ?? [];
    files.push(entry.name);
    assets.set(name, files);
  }
  return assets;
}

function normalizeAssets(contents, names) {
  return contents.replace(/\/_astro\/([\w.-]+)/g, (path, file) =>
    names.has(file) ? '/_astro/' + names.get(file) : path);
}

const beforeFiles = new Set(pagesAndXml(before));
const afterFiles = new Set(pagesAndXml(after));
const beforeAssets = hashedAssets(before);
const afterAssets = hashedAssets(after);
const beforeNames = new Map();
const afterNames = new Map();

// A shared stem only identifies an asset when each build emitted exactly one match.
for (const [name, files] of beforeAssets) {
  const matches = afterAssets.get(name);
  if (files.length === 1 && matches?.length === 1) {
    beforeNames.set(files[0], name);
    afterNames.set(matches[0], name);
  }
}

const paths = [...new Set([...beforeFiles, ...afterFiles])].sort();
const htmlCount = paths.filter((path) => path.endsWith('.html')).length;
if (!htmlCount || !paths.includes('feed.xml') ||
    !paths.some((path) => path.startsWith('sitemap') && path.endsWith('.xml'))) {
  throw new Error('Expected built output with HTML, feed.xml and a sitemap');
}

let differences = 0;
for (const path of paths) {
  let change;
  if (!beforeFiles.has(path)) {
    change = 'Added';
  } else if (!afterFiles.has(path)) {
    change = 'Removed';
  } else {
    const original = normalizeAssets(readFileSync(join(before, path), 'utf8'), beforeNames);
    const updated = normalizeAssets(readFileSync(join(after, path), 'utf8'), afterNames);
    if (original !== updated) change = 'Changed';
  }
  if (change) {
    console.error(change + ': ' + path);
    differences++;
  }
}

console.log('Compared ' + htmlCount + ' HTML paths and ' + (paths.length - htmlCount) +
  ' feed/sitemap paths. Differences: ' + differences + '.');
process.exitCode = differences ? 1 : 0;
