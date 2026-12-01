"""Check the catalog index and repository-local links in its posts."""

import re
import unittest
from pathlib import Path
from urllib.parse import unquote, urlsplit


CATALOG = Path(__file__).resolve().parents[2]
POSTS = CATALOG / "posts"
INDEX_ROW = re.compile(r"^\| [^|]+ \| \[[^\]]+\]\((posts/[^)]+)\) \|", re.MULTILINE)
INLINE_LINK = re.compile(r"\]\(<?([^\s)>]+)>?(?:\s+\"[^\"]*\")?\)")
WIKI_LINK = re.compile(r"\[\[([^\]#|]+)(?:[#|][^\]]*)?\]\]")
PENDING_NOTES = "<!-- catalog: pending-notes -->"
NOTES_SECTION = re.compile(
    r"^##[ \t]+Notes[ \t]*\n(.*?)(?=^#{1,2}(?:[ \t]|$)|\Z)",
    re.MULTILINE | re.DOTALL,
)


class CatalogIndexTests(unittest.TestCase):
    def test_index_lists_each_completed_post_once(self):
        index = (CATALOG / "README.md").read_text(encoding="utf-8")
        completed_posts = [
            post.relative_to(CATALOG).as_posix()
            for post in sorted(POSTS.glob("*.md"))
            if PENDING_NOTES not in post.read_text(encoding="utf-8").splitlines()
        ]
        self.assertCountEqual(
            INDEX_ROW.findall(index),
            completed_posts,
        )

    def test_posts_have_notes_or_only_the_pending_marker(self):
        for post in sorted(POSTS.glob("*.md")):
            content = post.read_text(encoding="utf-8")
            section = NOTES_SECTION.search(content)
            notes = section.group(1).strip() if section else ""
            with self.subTest(post=post.name):
                if PENDING_NOTES in content.splitlines():
                    self.assertTrue(
                        notes == PENDING_NOTES,
                        "Keep the pending marker alone under ## Notes while notes are "
                        "pending. If notes are written, remove the marker and add "
                        "the record to catalog/README.md.",
                    )
                else:
                    self.assertTrue(
                        notes,
                        "## Notes is missing or empty. Write notes and list the "
                        "record, or use the pending marker and leave it unlisted.",
                    )

    def test_posts_have_no_legacy_placeholder_and_working_local_links(self):
        for post in sorted(POSTS.glob("*.md")):
            content = post.read_text(encoding="utf-8")
            with self.subTest(post=post.name):
                self.assertNotIn("Add after listening", content)
            for target in INLINE_LINK.findall(content):
                link = urlsplit(target)
                if link.scheme or link.netloc or not link.path:
                    continue
                with self.subTest(post=post.name, target=target):
                    self.assertTrue(
                        (post.parent / unquote(link.path)).is_file(),
                        f"File linked from {post.name} is missing: {target}",
                    )
            for target in WIKI_LINK.findall(content):
                filename = target if target.endswith(".md") else f"{target}.md"
                with self.subTest(post=post.name, target=target):
                    self.assertTrue(
                        (post.parent / filename).is_file(),
                        f"Post linked from {post.name} is missing: {target}",
                    )
