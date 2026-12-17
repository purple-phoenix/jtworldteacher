import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, it } from "node:test";
import {
  checkTopics,
  extractFrontmatter,
  loadEpisode,
  parseEpisodeFrontmatter,
} from "./test-topic-timestamps.mjs";

const SAMPLE_VTT = [
  "WEBVTT",
  "",
  "00:00:10.000 --> 00:00:15.000",
  "Opening remark.",
  "",
  "00:01:05.500 --> 00:01:10.000",
  "Second cue at 65 seconds.",
  "",
].join("\n");

function withFixtures(files, run) {
  const root = mkdtempSync(join(tmpdir(), "peak-mind-topics-"));
  const episodesDir = join(root, "episodes");
  const transcriptsDir = join(root, "transcripts");
  mkdirSync(episodesDir);
  mkdirSync(transcriptsDir);
  try {
    for (const [name, content] of Object.entries(files.episodes ?? {})) {
      writeFileSync(join(episodesDir, `${name}.md`), content, "utf8");
    }
    for (const [name, content] of Object.entries(files.transcripts ?? {})) {
      writeFileSync(join(transcriptsDir, `${name}.vtt`), content, "utf8");
    }
    return run({ episodesDir, transcriptsDir });
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
}

describe("topic checker frontmatter parsing", () => {
  it("ignores draft: true in body prose when optional draft flag is omitted", () => {
    const markdown = [
      "---",
      'title: "Published Episode"',
      'audioUrl: "https://media.example.test/episodes/sample-audio.m4a"',
      "durationSeconds: 300",
      "---",
      "",
      "## Show notes",
      "",
      "Example metadata discussed in prose:",
      "draft: true",
      "",
      "---",
      "draft: true",
      "---",
      "",
    ].join("\n");

    const result = withFixtures(
      {
        episodes: { "published-episode": markdown },
        transcripts: { "sample-audio": SAMPLE_VTT },
      },
      (dirs) =>
        checkTopics(
          [
            {
              id: "sample-topic",
              episodes: [{ slug: "published-episode", mentions: [{ t: 10 }, { t: 65 }] }],
            },
          ],
          dirs,
        ),
    );

    assert.equal(result.checked, 2);
    assert.deepEqual(result.failures, []);
  });

  it("fails clearly when durationSeconds is missing from frontmatter even if prose contains it", () => {
    const markdown = [
      "---",
      'title: "Missing Duration"',
      'audioUrl: "https://media.example.test/episodes/sample-audio.m4a"',
      "draft: false",
      "---",
      "",
      "durationSeconds: 300",
      "",
    ].join("\n");

    const result = withFixtures(
      {
        episodes: { "missing-duration": markdown },
        transcripts: { "sample-audio": SAMPLE_VTT },
      },
      (dirs) =>
        checkTopics(
          [
            {
              id: "sample-topic",
              episodes: [{ slug: "missing-duration", mentions: [{ t: 10 }] }],
            },
          ],
          dirs,
        ),
    );

    assert.equal(result.checked, 1);
    assert.equal(result.failures.length, 1);
    assert.match(result.failures[0], /missing durationSeconds$/);
  });

  it("fails clearly when audioUrl is missing from frontmatter even if prose contains it", () => {
    const markdown = [
      "---",
      'title: "Missing Audio"',
      "durationSeconds: 300",
      "---",
      "",
      'audioUrl: "https://media.example.test/episodes/sample-audio.m4a"',
      "",
    ].join("\n");

    const info = withFixtures(
      {
        episodes: { "missing-audio": markdown },
        transcripts: { "sample-audio": SAMPLE_VTT },
      },
      (dirs) => loadEpisode("missing-audio", dirs),
    );

    assert.equal(info.error, "missing audioUrl");
  });

  it("rejects an actual draft declared in frontmatter", () => {
    const markdown = [
      "---",
      'title: "Actual Draft"',
      'audioUrl: "https://media.example.test/episodes/sample-audio.m4a"',
      "durationSeconds: 300",
      "draft: true",
      "---",
      "",
      "draft: false",
      "",
    ].join("\n");

    const result = withFixtures(
      {
        episodes: { "actual-draft": markdown },
        transcripts: { "sample-audio": SAMPLE_VTT },
      },
      (dirs) =>
        checkTopics(
          [
            {
              id: "sample-topic",
              episodes: [{ slug: "actual-draft", mentions: [{ t: 10 }] }],
            },
          ],
          dirs,
        ),
    );

    assert.equal(result.checked, 1);
    assert.equal(result.failures.length, 1);
    assert.match(result.failures[0], /episode is a draft$/);
  });

  it("handles double-quoted, single-quoted and unquoted headers with CRLF and preserves audioUrl transcript lookup", () => {
    const doubleQuotedCrlf = [
      "---",
      'title: "Double Quoted"',
      'audioUrl: "https://media.example.test/episodes/renamed-audio.m4a" # edited file',
      "durationSeconds: 300 # five minutes",
      "draft: false # published",
      "---",
      "",
      "Body with CRLF.",
      "",
    ].join("\r\n");

    const singleQuotedCrlf = [
      "---",
      "title: 'Single Quoted'",
      "audioUrl: 'https://media.example.test/episodes/renamed-audio.m4a' # single quotes",
      "durationSeconds: 300",
      "draft: false",
      "---",
      "",
      "draft: true",
      "",
    ].join("\r\n");

    const unquotedBom =
      "\uFEFF" +
      [
        "---",
        "title: Unquoted",
        "audioUrl: https://media.example.test/episodes/renamed-audio.m4a",
        "durationSeconds: 300",
        "---",
        "",
        "Body text.",
        "",
      ].join("\n");

    const result = withFixtures(
      {
        episodes: {
          "double-quoted-page": doubleQuotedCrlf,
          "single-quoted-page": singleQuotedCrlf,
          "unquoted-bom-page": unquotedBom,
        },
        transcripts: { "renamed-audio": SAMPLE_VTT },
      },
      (dirs) =>
        checkTopics(
          [
            {
              id: "sample-topic",
              episodes: [
                { slug: "double-quoted-page", mentions: [{ t: 10 }] },
                { slug: "single-quoted-page", mentions: [{ t: 65 }] },
                { slug: "unquoted-bom-page", mentions: [{ t: 10 }] },
              ],
            },
          ],
          dirs,
        ),
    );

    assert.equal(result.checked, 3);
    assert.deepEqual(result.failures, []);
  });

  it("ignores indented block-scalar lines inside frontmatter", () => {
    const markdown = [
      "---",
      "description: |",
      "  Notes about YAML:",
      "  ---",
      "  draft: true",
      'audioUrl: "https://media.example.test/episodes/sample-audio.m4a"',
      "durationSeconds: 300",
      "---",
      "",
      "Body text.",
      "",
    ].join("\n");

    const meta = parseEpisodeFrontmatter(markdown);
    assert.equal(meta.error, null);
    assert.equal(meta.draft, false);
    assert.equal(meta.audioUrl, "https://media.example.test/episodes/sample-audio.m4a");
    assert.equal(meta.duration, 300);
  });

  it("fails clearly on missing, unterminated, empty or malformed frontmatter", () => {
    assert.equal(
      extractFrontmatter("Body first\n---\ndraft: false\n---\n"),
      null,
    );
    assert.equal(
      parseEpisodeFrontmatter("---\naudioUrl: \"https://media.example.test/episodes/a.m4a\"\n").error,
      "missing or unterminated frontmatter",
    );

    const emptyHeaderWithBody = "---\n---\ndraft: true\n---\n";
    const emptyInfo = withFixtures(
      { episodes: { "empty-header": emptyHeaderWithBody } },
      (dirs) => loadEpisode("empty-header", dirs),
    );
    assert.equal(emptyInfo.error, "missing audioUrl and durationSeconds");

    const badDuration = withFixtures(
      {
        episodes: {
          "bad-duration": [
            "---",
            'audioUrl: "https://media.example.test/episodes/sample.m4a"',
            'durationSeconds: "300"',
            "---",
          ].join("\n"),
        },
      },
      (dirs) => loadEpisode("bad-duration", dirs),
    );
    assert.equal(badDuration.error, "invalid durationSeconds");

    const badDraft = parseEpisodeFrontmatter(
      [
        "---",
        'audioUrl: "https://media.example.test/episodes/sample.m4a"',
        "durationSeconds: 300",
        'draft: "true"',
        "---",
      ].join("\n"),
    );
    assert.equal(badDraft.error, "invalid draft value");

    const objectDraft = parseEpisodeFrontmatter(
      [
        "---",
        'audioUrl: "https://media.example.test/episodes/sample.m4a"',
        "durationSeconds: 300",
        "draft: {toString: false}",
        "---",
      ].join("\n"),
    );
    assert.equal(objectDraft.error, "invalid draft value");

    const unclosedQuote = parseEpisodeFrontmatter(
      [
        "---",
        'audioUrl: "https://media.example.test/episodes/sample.m4a',
        "durationSeconds: 300",
        "---",
      ].join("\n"),
    );
    assert.match(unclosedQuote.error, /^invalid frontmatter:/);

    const duplicateKey = parseEpisodeFrontmatter(
      [
        "---",
        'audioUrl: "https://media.example.test/episodes/sample.m4a"',
        "durationSeconds: 300",
        "draft: false",
        "draft: true",
        "---",
      ].join("\n"),
    );
    assert.match(duplicateKey.error, /^invalid frontmatter:.*duplicated mapping key/);

    const nonMapping = parseEpisodeFrontmatter("---\n- item-one\n---\n");
    assert.equal(nonMapping.error, "invalid frontmatter: expected key-value mapping");
  });

  it("rejects quoted draft keys and malformed YAML lines in frontmatter", () => {
    const doubleQuotedDraftKey = [
      "---",
      '"draft": true',
      'audioUrl: "https://media.example.test/episodes/sample-audio.m4a"',
      "durationSeconds: 300",
      "---",
    ].join("\n");

    const singleQuotedDraftKey = [
      "---",
      "'draft': true",
      'audioUrl: "https://media.example.test/episodes/sample-audio.m4a"',
      "durationSeconds: 300",
      "---",
    ].join("\n");

    const brokenYamlSequence = [
      "---",
      "title: [oops",
      'audioUrl: "https://media.example.test/episodes/sample-audio.m4a"',
      "durationSeconds: 300",
      "---",
    ].join("\n");

    const missingColon = [
      "---",
      "draft true",
      'audioUrl: "https://media.example.test/episodes/sample-audio.m4a"',
      "durationSeconds: 300",
      "---",
    ].join("\n");

    withFixtures(
      {
        episodes: {
          "double-quoted-draft": doubleQuotedDraftKey,
          "single-quoted-draft": singleQuotedDraftKey,
          "broken-yaml": brokenYamlSequence,
          "missing-colon": missingColon,
        },
        transcripts: { "sample-audio": SAMPLE_VTT },
      },
      (dirs) => {
        assert.equal(loadEpisode("double-quoted-draft", dirs).error, "episode is a draft");
        assert.equal(loadEpisode("single-quoted-draft", dirs).error, "episode is a draft");
        assert.match(loadEpisode("broken-yaml", dirs).error, /^invalid frontmatter:/);
        assert.match(loadEpisode("missing-colon", dirs).error, /^invalid frontmatter:/);
      },
    );
  });
});
