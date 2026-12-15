"""Resolve Space ownership before saving audio or starting transcription."""

import fcntl
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from datetime import date, datetime
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

SCRIPT_DIR = Path(__file__).resolve().parent
CATALOG = SCRIPT_DIR.parent
AUDIO = CATALOG / "spaces/audio"
TRANSCRIPTS = CATALOG / "spaces/transcripts"
POSTS = CATALOG / "posts"
EPISODES = CATALOG.parent / "site/src/content/episodes"
WORK = AUDIO / ".intake"
SPACE_ID = re.compile(r"[A-Za-z0-9_-]+")
POST_SUFFIX = "-space.md"
SCALAR = re.compile(r"""(?:"([^"]*)"|'([^']*)'|([^\s"'#]+))(?:[ \t]+#.*)?""")


class IntakeError(Exception):
    pass


class Collision(IntakeError):
    pass


def valid_id(value):
    return bool(value and value != "NA" and SPACE_ID.fullmatch(value))


def frontmatter(path, *fields):
    """Read the catalog's plain or quoted one-line identity fields."""
    values = {}
    with path.open(encoding="utf-8") as file:
        if file.readline().strip() != "---":
            return {}
        for line in file:
            if line.strip() in ("---", "..."):
                return values
            key, _, value = line.partition(":")
            key = key.rstrip()
            if key in fields:
                match = SCALAR.fullmatch(value.strip())
                values[key] = (
                    next(value for value in match.groups() if value is not None)
                    if match and key not in values else None
                )
    return {}


def regular_file(path):
    return not path.is_symlink() and path.is_file()


def present(path):
    return path.is_symlink() or path.exists()


def relative(path):
    return path.relative_to(CATALOG.parent)


def refuse(base, incoming, path, owner=None):
    claim = f"Space {owner}" if owner else "no trustworthy Space ID"
    raise Collision(
        f"Filename collision for {base}. Incoming Space {incoming} conflicts with "
        f"{relative(path)} ({claim})."
    )


def existing_base(space_id, proposed):
    matches = [
        path for path in sorted(POSTS.glob(f"*{POST_SUFFIX}"))
        if regular_file(path) and frontmatter(path, "space_id").get("space_id") == space_id
    ]
    if len(matches) > 1:
        paths = ", ".join(str(relative(path)) for path in matches)
        raise Collision(
            f"Filename collision for {proposed}. Space {space_id} has multiple "
            f"catalog records ({paths})."
        )
    return matches[0].name.removesuffix(POST_SUFFIX) if matches else proposed


def check_ownership(base, space_id):
    post = POSTS / f"{base}{POST_SUFFIX}"
    has_post = present(post)
    if has_post:
        owner = frontmatter(post, "space_id").get("space_id") if regular_file(post) else None
        if owner != space_id:
            refuse(base, space_id, post, owner if valid_id(owner) else None)

    for path in sorted(EPISODES.rglob("*.md")):
        fields = frontmatter(path, "spaceId", "audioUrl")
        owner = fields.get("spaceId")
        url = urlsplit(fields.get("audioUrl") or "")
        if not url.netloc or url.scheme not in ("https", "http"):
            raise IntakeError(f"Cannot verify the enclosure name in {relative(path)}.")
        enclosure = PurePosixPath(unquote(url.path))
        reserved = (path.stem.casefold(), enclosure.stem.casefold())
        if base.casefold() in reserved and owner != space_id:
            refuse(base, space_id, path, owner if valid_id(owner) else None)

    for path in (AUDIO / f"{base}.m4a", TRANSCRIPTS / f"{base}.txt",
                 TRANSCRIPTS / f"{base}.vtt"):
        if present(path) and (not has_post or not regular_file(path)):
            refuse(base, space_id, path)


@contextmanager
def lock(kind, value):
    # Keep the lock file so waiters always lock the same inode. The OS releases
    # the lock on exit, including after interruption.
    with (WORK / f"{kind}-{value.casefold()}.lock").open("ab") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        yield


def resolve(url):
    # Keep the title last because it can contain the field separator.
    template = "%(id)s|%(release_timestamp)s|%(upload_date)s|%(title)s"
    result = subprocess.run(
        ["yt-dlp", "--print", template, "--skip-download", "--", url],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, check=True,
    )
    lines = result.stdout.splitlines()
    if not lines:
        return None
    space_id, _, metadata = lines[-1].partition("|")
    if not space_id:
        return None
    try:
        started, upload_date, title = metadata.split("|", 2)
        if not valid_id(space_id):
            raise ValueError
        # A scheduled Space can be created days before it goes live.
        if started not in ("", "NA"):
            day = datetime.fromtimestamp(float(started), ZoneInfo("America/New_York")).date()
            return space_id, title, day.isoformat()
        if not re.fullmatch(r"[0-9]{8}", upload_date):
            raise ValueError
        date_iso = date.fromisoformat(
            f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:]}"
        ).isoformat()
    except (ValueError, OverflowError, OSError):
        raise IntakeError(f"Could not read the Space ID and date from {url}.") from None
    print(
        f"Warning: Space {space_id} has no start time. "
        f"New records use the creation date {date_iso} (unverified).",
        file=sys.stderr,
    )
    return space_id, title, date_iso


def write_post(post, base, space_id, title, date_iso, url, size, transcribe):
    escaped_title = title.replace('"', r'\"')
    audio_label = "audio archived locally at" if transcribe else "audio at"
    # Create the stub before making audio visible. The watcher can see the final
    # M4A as soon as it lands, and a retry needs the stub if intake stops there.
    with tempfile.TemporaryDirectory(prefix=".intake-", dir=POSTS) as folder:
        draft = Path(folder) / post.name
        draft.write_text(f"""---
date: {date_iso}
author: "@McCarthy_JT"
type: space
space_id: {space_id}
space_url: https://x.com/i/spaces/{space_id}
space_title: "{escaped_title}"
audio: ../spaces/audio/{base}.m4a
audio_bytes: {size}
transcript: ../spaces/transcripts/{base}.txt
source_tweet: {url}
topics: [spaces]
source: yt-dlp
---

# {title}

**X Space**, {date_iso}.

[Listen on X](https://x.com/i/spaces/{space_id}) · {audio_label} `catalog/spaces/audio/{base}.m4a` · transcript at `catalog/spaces/transcripts/{base}.txt`.

## Notes

<!-- catalog: pending-notes -->
""", encoding="utf-8")
        os.link(draft, post)
    print(f"[{base}] stub post created")


def save_space(url, space_id, title, date_iso, transcribe):
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    legacy = slug[:60]
    proposed = f"{date_iso}-{legacy.rstrip('-') or space_id}"
    with lock("id", space_id), ExitStack() as locks:
        base = existing_base(space_id, proposed)
        # The old slug rule could end in a dash (or be empty). Check both
        # names before choosing the cleaned-up name for a new import.
        legacy_base = f"{date_iso}-{legacy}"
        keys = [base]
        if base == proposed and legacy_base != base:
            keys.append(legacy_base)
        for key in sorted(keys, key=str.casefold):
            locks.enter_context(lock("key", key))
        for key in keys:
            check_ownership(key, space_id)

        post = POSTS / f"{base}{POST_SUFFIX}"
        audio = AUDIO / f"{base}.m4a"
        if audio.is_file():
            print(f"[{base}] audio already present, skipping download")
        else:
            print(f"[{base}] downloading Space {space_id}")
            with tempfile.TemporaryDirectory(prefix="download-", dir=WORK) as folder:
                staged = Path(folder) / audio.name
                subprocess.run(["yt-dlp", "-q", "-o", str(staged), "--", url], check=True)
                if not regular_file(staged) or staged.stat().st_size == 0:
                    raise IntakeError(f"[{base}] yt-dlp did not produce a nonempty M4A.")
                if not post.is_file():
                    write_post(
                        post, base, space_id, title, date_iso, url, staged.stat().st_size,
                        transcribe,
                    )
                os.link(staged, audio)
            print(f"[{base}] downloaded")
        if transcribe:
            subprocess.run(
                ["bash", str(SCRIPT_DIR / "transcribe-pending.sh"), "--file", str(audio)],
                check=True,
            )


def batch_urls(args):
    if args[:1] == ["-f"]:
        if len(args) < 2:
            raise IntakeError("Usage: process-spaces.sh -f urls.txt")
        lines = Path(args[1]).read_text(encoding="utf-8").splitlines()
        return [url for line in lines if (url := line.partition("#")[0].strip())]
    return args


def main(mode, args):
    batch = mode == "batch"
    try:
        urls = batch_urls(args) if batch else args[:1]
        if not urls:
            raise IntakeError("No URLs given." if batch else "Usage: download-space.sh <url>")
        if batch:
            model = Path(os.environ.get(
                "WHISPER_MODEL", Path.home() / ".whisper-models/ggml-large-v3-turbo.bin"
            ))
            if not model.is_file():
                raise IntakeError(f"Missing whisper model at {model}")
            for command in ("yt-dlp", "ffmpeg", "whisper-cli"):
                if not shutil.which(command):
                    raise IntakeError(f"Missing: {command} (install with brew)")
        if WORK.is_symlink():
            raise IntakeError(f"Use a local work folder in place of the symlink at {relative(WORK)}.")
        for folder in (WORK, POSTS):
            folder.mkdir(parents=True, exist_ok=True)

        collisions = 0
        for url in urls:
            if batch:
                print(f"=== {url}")
            metadata = resolve(url)
            if metadata is None:
                print(f"[{url}] could not resolve, skipping")
                continue
            try:
                save_space(url, *metadata, batch)
            except Collision as error:
                print(error, file=sys.stderr)
                collisions += 1
        if batch and collisions:
            print(
                f"Batch finished with {collisions} filename collision(s) "
                f"after checking {len(urls)} URL(s).",
                file=sys.stderr,
            )
        elif batch:
            print(f"Done. {len(urls)} URL(s) processed.")
            print("Fill in the notes and remove the pending marker before adding posts to catalog/README.md.")
        return 1 if collisions else 0
    except (IntakeError, OSError, subprocess.CalledProcessError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2:]))
