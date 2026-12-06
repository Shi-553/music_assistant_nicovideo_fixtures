"""Check whether a fixture commit only replaces Niconico image URLs, and that the new ones serve.

Niconico occasionally changes the shape of its image URLs (new CDN host, new extension, newly
signed key). Such a change is permanent rather than fluctuating, so it is not stabilized, but it
needs no investigation either as long as every new URL still serves an image.

Usage:
    python scripts/check_image_url_changes.py [COMMIT]

COMMIT defaults to HEAD and should be a fixture update commit.

Exit codes:
    0  The commit only replaces image URLs, and every new URL serves an image.
    1  The commit only replaces image URLs, but at least one new URL does not serve an image.
    2  The commit changes something other than image URLs.
"""

# A standalone CLI script: its report goes to stdout, and scripts/ is not a package
# ruff: noqa: T201, INP001

from __future__ import annotations

import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from http import HTTPStatus
from urllib.parse import urlparse

FIXTURE_DIR = "src/fixture_data/"
FIXTURE_JSON_PREFIX = "src/fixture_data/fixtures/"
IMAGE_HOST_SUFFIX = ".nimg.jp"
REQUEST_TIMEOUT_SECONDS = 15

EXIT_HEALTHY = 0
EXIT_UNHEALTHY = 1
EXIT_NOT_IMAGE_ONLY = 2

URL_LINE_PATTERN = re.compile(r'^"(?P<key>[^"]+)": "(?P<url>https://[^"]+)",?$')


@dataclass
class Hunk:
    """Lines removed and added by one diff hunk."""

    path: str
    removed: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)


def read_fixture_diff(commit: str) -> str:
    """Return the zero-context diff of the fixture data introduced by the commit."""
    return subprocess.run(  # noqa: S603
        ["git", "diff", "--unified=0", f"{commit}^", commit, "--", FIXTURE_DIR],  # noqa: S607
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def parse_hunks(diff: str) -> list[Hunk]:
    """Split a unified diff into hunks of removed and added lines."""
    hunks: list[Hunk] = []
    path = ""
    for line in diff.splitlines():
        if line.startswith("+++ "):
            path = line.removeprefix("+++ b/")
        elif line.startswith("@@"):
            hunks.append(Hunk(path))
        elif line.startswith("-") and not line.startswith("--- "):
            hunks[-1].removed.append(line[1:].strip())
        elif line.startswith("+"):
            hunks[-1].added.append(line[1:].strip())
    return hunks


def image_url_entry(line: str) -> tuple[str, str] | None:
    """Return (key, url) if the JSON line is a string field holding a Niconico image URL."""
    match = URL_LINE_PATTERN.match(line)
    if match is None:
        return None
    host = urlparse(match["url"]).hostname or ""
    if not host.endswith(IMAGE_HOST_SUFFIX):
        return None
    return match["key"], match["url"]


def find_non_image_changes(hunks: list[Hunk]) -> list[str]:
    """Describe every change that is not a one-to-one replacement of image URLs."""
    problems: list[str] = []
    for hunk in hunks:
        if not hunk.path.startswith(FIXTURE_JSON_PREFIX) or not hunk.path.endswith(".json"):
            problems.append(f"{hunk.path}: not a fixture JSON file")
            continue
        removed = [image_url_entry(line) for line in hunk.removed]
        added = [image_url_entry(line) for line in hunk.added]
        non_image = [
            line
            for line, entry in zip(hunk.removed + hunk.added, removed + added, strict=True)
            if entry is None
        ]
        if non_image:
            problems.extend(f"{hunk.path}: non-image line {line}" for line in non_image)
            continue
        removed_keys = Counter(entry[0] for entry in removed if entry)
        added_keys = Counter(entry[0] for entry in added if entry)
        if removed_keys != added_keys:
            problems.append(
                f"{hunk.path}: keys differ between removed {dict(removed_keys)} "
                f"and added {dict(added_keys)}"
            )
    return problems


def collect_new_urls(hunks: list[Hunk]) -> dict[str, set[str]]:
    """Map each newly added image URL to the keys it appears under."""
    urls: dict[str, set[str]] = {}
    for hunk in hunks:
        for line in hunk.added:
            entry = image_url_entry(line)
            if entry:
                urls.setdefault(entry[1], set()).add(entry[0])
    return urls


def fetch_status_and_content_type(url: str, method: str) -> tuple[int, str]:
    """Request the URL without reading the body and return its status and content type."""
    request = urllib.request.Request(url, method=method)  # noqa: S310 - https only
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:  # noqa: S310
        return response.status, response.headers.get_content_type()


def probe_image(url: str) -> str | None:
    """Return None if the URL serves an image, otherwise a description of what it served."""
    try:
        try:
            status, content_type = fetch_status_and_content_type(url, "HEAD")
        except urllib.error.HTTPError as err:
            # Some image endpoints (e.g. goptim.video.nimg.jp) only accept GET
            if err.code != HTTPStatus.METHOD_NOT_ALLOWED:
                raise
            status, content_type = fetch_status_and_content_type(url, "GET")
    except urllib.error.HTTPError as err:
        return f"HTTP {err.code}"
    except (urllib.error.URLError, TimeoutError) as err:
        return f"request failed: {err}"
    if status != HTTPStatus.OK:
        return f"HTTP {status}"
    if not content_type.startswith("image/"):
        return f"content type {content_type}"
    return None


def main() -> int:
    """Classify the commit's fixture diff and probe the new image URLs."""
    commit = sys.argv[1] if len(sys.argv) > 1 else "HEAD"
    hunks = parse_hunks(read_fixture_diff(commit))
    if not hunks:
        print(f"{commit}: no fixture changes")
        return EXIT_NOT_IMAGE_ONLY

    problems = find_non_image_changes(hunks)
    if problems:
        print(f"{commit}: changes other than image URLs")
        for problem in problems:
            print(f"  {problem}")
        return EXIT_NOT_IMAGE_ONLY

    exit_code = EXIT_HEALTHY
    print(f"{commit}: only image URLs changed")
    for url, keys in sorted(collect_new_urls(hunks).items()):
        failure = probe_image(url)
        status = "OK" if failure is None else f"NG ({failure})"
        print(f"  {status} [{', '.join(sorted(keys))}] {url}")
        if failure is not None:
            exit_code = EXIT_UNHEALTHY
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
