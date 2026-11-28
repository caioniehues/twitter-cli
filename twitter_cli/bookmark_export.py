"""Resumable bookmark export to JSONL, with optional linked-page capture via defuddle.

Each bookmark is appended to the output file as one JSON object per line as soon
as its page arrives. After every page, the continuation cursor is saved next to
the output (``<output>.state.json``), so an interrupted export (rate limit,
network error, Ctrl-C) continues where it stopped when rerun.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set

from .models import Tweet
from .serialization import tweet_to_dict

logger = logging.getLogger(__name__)

_STATE_VERSION = 1
_X_HOSTS = ("x.com", "twitter.com", "t.co")
_DEFUDDLE_TIMEOUT = 60
_MAX_LINK_ERROR = 300


def state_path_for(output_path: str) -> str:
    return output_path + ".state.json"


def load_state(output_path: str) -> Optional[Dict[str, Any]]:
    path = state_path_for(output_path)
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("Ignoring unreadable export state %s: %s", path, exc)
        return None
    return data if isinstance(data, dict) else None


def save_state(output_path: str, state: Dict[str, Any]) -> None:
    """Write the state file atomically so a crash never leaves it half-written."""
    path = state_path_for(output_path)
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(state, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, path)


def read_exported_ids(output_path: str) -> Set[str]:
    """Return tweet IDs already in the export, dropping a torn trailing line.

    A crash mid-write can leave a final line without a newline; appending after
    it would corrupt the next record, so the file is truncated back to the last
    complete line first.
    """
    ids: Set[str] = set()
    try:
        with open(output_path, "rb+") as handle:
            data = handle.read()
            if data and not data.endswith(b"\n"):
                keep = data.rfind(b"\n") + 1
                logger.warning("Dropping incomplete last line of %s", output_path)
                handle.seek(keep)
                handle.truncate()
                data = data[:keep]
    except FileNotFoundError:
        return ids
    for raw_line in data.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("id"):
            ids.add(str(record["id"]))
    return ids


def external_links(tweet: Tweet) -> List[str]:
    """Return unique http(s) links from a tweet, excluding X/Twitter's own URLs."""
    links: List[str] = []
    for url in tweet.urls:
        parsed = urllib.parse.urlparse(url or "")
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in ("http", "https") or not host:
            continue
        if any(host == x_host or host.endswith("." + x_host) for x_host in _X_HOSTS):
            continue
        if url not in links:
            links.append(url)
    return links


def find_defuddle() -> Optional[str]:
    return shutil.which("defuddle")


def fetch_link_markdown(url: str, defuddle: str, timeout: int = _DEFUDDLE_TIMEOUT) -> Dict[str, Any]:
    """Fetch *url* with the defuddle CLI and return its title and Markdown content."""
    try:
        proc = subprocess.run(
            [defuddle, "parse", url, "--markdown", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {"url": url, "error": "timed out after %ds" % timeout}
    except OSError as exc:
        return {"url": url, "error": str(exc)[:_MAX_LINK_ERROR]}
    if proc.returncode != 0:
        message = (proc.stderr or proc.stdout or "").strip() or "exit code %d" % proc.returncode
        return {"url": url, "error": message[:_MAX_LINK_ERROR]}
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return {"url": url, "error": "defuddle returned invalid JSON"}
    if not isinstance(data, dict):
        return {"url": url, "error": "defuddle returned unexpected output"}
    return {
        "url": url,
        "title": data.get("title") or "",
        "domain": data.get("domain") or "",
        "markdown": data.get("content") or "",
    }


@dataclass
class BookmarkExporter:
    """Append bookmark pages to a JSONL file and checkpoint the cursor after each page."""

    output_path: str
    seen_ids: Set[str]
    defuddle: Optional[str] = None
    on_progress: Optional[Callable[[int, int, int], None]] = None
    written: int = 0
    pages: int = 0
    total: int = 0
    complete: bool = False
    _link_cache: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.total = len(self.seen_ids)

    def _links_for(self, tweet: Tweet) -> List[Dict[str, Any]]:
        assert self.defuddle is not None
        results = []
        for url in external_links(tweet):
            if url not in self._link_cache:
                self._link_cache[url] = fetch_link_markdown(url, self.defuddle)
            results.append(self._link_cache[url])
        return results

    def handle_page(self, tweets: List[Tweet], next_cursor: Optional[str]) -> None:
        new_lines = []
        for tweet in tweets:
            if not tweet.id or tweet.id in self.seen_ids:
                continue
            record = tweet_to_dict(tweet)
            if self.defuddle:
                record["links"] = self._links_for(tweet)
            new_lines.append(json.dumps(record, ensure_ascii=False) + "\n")
            self.seen_ids.add(tweet.id)
        if new_lines:
            with open(self.output_path, "a", encoding="utf-8") as handle:
                handle.writelines(new_lines)
                handle.flush()
                os.fsync(handle.fileno())
        self.pages += 1
        self.written += len(new_lines)
        self.total += len(new_lines)
        self.complete = next_cursor is None
        save_state(
            self.output_path,
            {
                "version": _STATE_VERSION,
                "cursor": next_cursor,
                "complete": self.complete,
                "exported": self.total,
            },
        )
        if self.on_progress:
            self.on_progress(self.pages, len(new_lines), self.total)
