import { readdirSync, readFileSync } from "node:fs";
import { join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import { parse } from "parse5";

const dist = process.argv[2] ?? fileURLToPath(new URL("../dist/", import.meta.url));

function htmlFiles(directory) {
  return readdirSync(directory, { withFileTypes: true })
    .flatMap((entry) => {
      const path = join(directory, entry.name);
      if (entry.isDirectory()) return htmlFiles(path);
      return entry.isFile() && entry.name.endsWith(".html") ? [path] : [];
    })
    .sort();
}

function elements(node) {
  return (node.childNodes ?? []).flatMap((child) =>
    child.tagName ? [child, ...elements(child)] : elements(child)
  );
}

function attr(node, name) {
  return node.attrs?.find((attribute) => attribute.name === name)?.value;
}

function hidden(node) {
  return attr(node, "hidden") !== undefined ||
    attr(node, "aria-hidden")?.toLowerCase() === "true";
}

// These checks cover names available in the markup. Browser checks handle CSS,
// computed accessibility names and controls added or changed by scripts.
function nameFromContent(node, includeHidden = false) {
  if ((!includeHidden && hidden(node)) || ["script", "style"].includes(node.tagName)) return "";
  if (node.nodeName === "#text") return node.value;
  if (node.tagName === "img") return attr(node, "alt") ?? "";
  return attr(node, "aria-label")?.trim() ||
    (node.childNodes ?? []).map((child) => nameFromContent(child, includeHidden)).join(" ").trim();
}

function validLanguage(value) {
  if (!value?.trim()) return false;
  try {
    new Intl.Locale(value.trim());
    return true;
  } catch {
    return false;
  }
}

function checkPage(document, fail) {
  const nodes = elements(document);
  const byId = new Map(nodes.filter((node) => attr(node, "id")).map((node) => [attr(node, "id"), node]));
  const labels = nodes.filter((node) => node.tagName === "label");

  function ariaName(node) {
    const references = attr(node, "aria-labelledby")?.trim().split(/\s+/) ?? [];
    const referencedName = references.map((id) => {
      const target = byId.get(id);
      return target ? nameFromContent(target, hidden(target)) : "";
    }).join(" ").trim();
    return referencedName || attr(node, "aria-label")?.trim();
  }

  function hasLabel(node) {
    const id = attr(node, "id");
    for (let parent = node.parentNode; parent; parent = parent.parentNode) {
      if (parent.tagName === "label" && attr(parent, "for") === undefined &&
        nameFromContent(parent, true)) return true;
    }
    return Boolean(id && labels.some((label) =>
      attr(label, "for") === id && nameFromContent(label, true)
    ));
  }

  const html = nodes.find((node) => node.tagName === "html");
  if (!validLanguage(attr(html, "lang"))) fail("document needs a valid html lang");

  const headings = nodes.filter((node) => /^h[1-6]$/.test(node.tagName));
  const h1Count = headings.filter((node) => node.tagName === "h1").length;
  if (h1Count !== 1) fail(`expected one h1, found ${h1Count}`);

  let previousLevel = 0;
  for (const heading of headings) {
    const level = Number(heading.tagName[1]);
    if (level > previousLevel + 1) {
      const previous = previousLevel ? `h${previousLevel}` : "page start";
      fail(`heading order skips from ${previous} to ${heading.tagName}`, heading);
    }
    previousLevel = level;
  }

  for (const node of nodes) {
    const tag = node.tagName;
    const type = attr(node, "type")?.toLowerCase();
    const role = attr(node, "role")?.toLowerCase();
    if ((tag === "img" || (tag === "input" && type === "image")) &&
      attr(node, "alt") === undefined) {
      fail("image is missing alt (use alt=\"\" for decorative images)", node);
    }

    if ((tag === "a" && attr(node, "href") !== undefined) || tag === "button" ||
      role === "button" || role === "link") {
      if (!ariaName(node) && !nameFromContent(node, hidden(node)) &&
        !attr(node, "title")?.trim() && !(tag === "button" && hasLabel(node))) {
        fail("link or button needs a name", node);
      }
    }

    // Neither of these stops a keyboard: Tab still lands on the link, Enter still follows it.
    if (tag === "a" && ["", "#"].includes(attr(node, "href")?.trim())) {
      fail("link goes nowhere (show a destination that isn't ready as a <span class=\"is-soon\">)", node);
    } else if (tag === "a" && attr(node, "href") !== undefined &&
      attr(node, "aria-disabled")?.toLowerCase() === "true") {
      fail("aria-disabled does not disable a link (remove the href or use a <span>)", node);
    }

    // A cover, title and icon that share a destination need only one keyboard stop.
    if (tag === "li") {
      const stops = elements(node).filter((link) => link.tagName === "a" &&
        attr(link, "href") !== undefined && !(Number(attr(link, "tabindex")) < 0));
      const seen = new Set();
      for (const link of stops) {
        const href = attr(link, "href");
        if (seen.has(href)) {
          fail(`list item repeats the keyboard stop for ${href} (add tabindex="-1" to pointer-only copies)`, link);
        }
        seen.add(href);
      }
    }

    if (tag === "input" && type === "hidden") continue;
    if (tag === "input" && ["button", "submit", "reset", "image"].includes(type)) {
      const name = attr(node, type === "image" ? "alt" : "value")?.trim();
      const defaultName = ["submit", "reset"].includes(type) && attr(node, "value") === undefined;
      if (!name && !defaultName && !ariaName(node) && !hasLabel(node)) {
        fail("input button needs a name", node);
      }
    } else if (["input", "select", "textarea"].includes(tag) && !ariaName(node) && !hasLabel(node)) {
      fail("form control needs an associated label or ARIA name", node);
    }
  }
}

const files = htmlFiles(dist);
if (!files.length) throw new Error(`No built HTML pages in ${dist}. Run npm run build first.`);

const failures = [];
for (const file of files) {
  const document = parse(readFileSync(file, "utf8"), { sourceCodeLocationInfo: true });
  checkPage(document, (message, node) => {
    const source = node?.sourceCodeLocation;
    const location = source ? `:${source.startLine}:${source.startCol}` : "";
    failures.push(`${relative(dist, file)}${location}: ${message}`);
  });
}

if (failures.length) {
  console.error(failures.join("\n"));
  process.exitCode = 1;
} else {
  console.log(`OK: accessibility markup checks passed on all ${files.length} built pages`);
}
