#!/usr/bin/env node
// Checks the built pages: in both menus, the link styled as the current section
// must tell screen readers so with aria-current, and no other link may.
// The expected section is worked out here from the page address, not from Nav.astro.
// Preview build: NAV_BASE=/night/jtworldteacher/ node scripts/test-nav-current.mjs /path/to/build
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { resolve, relative, dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parse } from 'parse5';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const dist = resolve(process.argv[2] || join(root, 'dist'));
const base = (process.env.NAV_BASE || '/').replace(/\/?$/, '/');

// Top-level folders that have their own menu link. Pages elsewhere (the topic
// hubs, for example) belong to no menu section, so no link is current there.
const sections = ['about', 'writing', 'podcast', 'consultations'];
const mustCheck = ['index.html', 'about/index.html', 'writing/index.html', 'podcast/index.html', 'topics/index.html', 'consultations/index.html'];

function walk(dir) {
  return readdirSync(dir, { withFileTypes: true }).flatMap((e) =>
    e.isDirectory() ? walk(join(dir, e.name)) : [join(dir, e.name)]);
}
function elements(node) {
  return [node, ...(node.childNodes || []).flatMap(elements)];
}
const attrsOf = (n) => Object.fromEntries((n.attrs || []).map((a) => [a.name, a.value]));
const classes = (a) => (a.class || '').split(/\s+/);

function expected(path) {
  if (path === 'index.html') return { href: base, current: 'page' };
  const top = path.split('/')[0];
  if (!sections.includes(top)) return null;
  const href = base + top + '/';
  return { href, current: path === `${top}/index.html` ? 'page' : 'true' };
}

const files = walk(dist).filter((f) => f.endsWith('.html'));
assert(files.length > 0, 'build first: no HTML found');
const paths = files.map((f) => relative(dist, f).replaceAll('\\', '/'));
for (const p of mustCheck) assert(paths.includes(p), `missing built page ${p}`);
const episodePage = paths.find((p) => /^podcast\/[^/]+\/index\.html$/.test(p));
assert(episodePage, 'no episode page built');

const problems = [];
let checked = 0;
for (const path of paths) {
  const nodes = elements(parse(readFileSync(join(dist, path), 'utf8'))).filter((n) => n.tagName === 'a').map(attrsOf);
  const menus = {
    'top menu': nodes.filter((a) => classes(a).includes('nav__link')),
    'overlay menu': nodes.filter((a) => classes(a).includes('nav__overlay-link')),
  };
  if (!menus['top menu'].length && !menus['overlay menu'].length) {
    if (mustCheck.includes(path) || path === episodePage) problems.push(`${path}: no menu found`);
    continue;
  }
  checked++;
  const want = expected(path);
  const marked = {};
  for (const [name, links] of Object.entries(menus)) {
    if (!links.length) { problems.push(`${path}: ${name} missing`); continue; }
    const styled = links.filter((a) => classes(a).includes('is-active'));
    const announced = links.filter((a) => 'aria-current' in a);
    marked[name] = announced.map((a) => `${a.href}=${a['aria-current']}`).join(',');
    if (!want) {
      if (styled.length || announced.length) problems.push(`${path}: ${name} marks a link current on a page outside every section`);
      continue;
    }
    if (styled.length !== 1 || styled[0].href !== want.href) {
      problems.push(`${path}: ${name} styles ${styled.map((a) => a.href).join(',') || 'nothing'} as current, expected ${want.href}`);
    }
    if (announced.length !== 1 || announced[0].href !== want.href || announced[0]['aria-current'] !== want.current) {
      problems.push(`${path}: ${name} has aria-current on [${marked[name] || 'nothing'}], expected ${want.href}=${want.current}`);
    }
    // Two links can share an address, so compare the elements, not their hrefs.
    if (announced.length === 1 && styled.length === 1 && announced[0] !== styled[0]) {
      problems.push(`${path}: ${name} announces a different link from the one it styles as current`);
    }
  }
  if (marked['top menu'] !== marked['overlay menu']) {
    problems.push(`${path}: menus disagree (top [${marked['top menu']}], overlay [${marked['overlay menu']}])`);
  }
}

if (problems.length) {
  console.error(`Current-section check failed on ${problems.length} point(s):\n- ${problems.join('\n- ')}`);
  process.exit(1);
}
console.log(`Current section announced correctly in both menus on ${checked} pages (including ${episodePage}).`);
