"""Timeline count ceiling, per-page callbacks, and resumable `bookmarks export`."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from twitter_cli import bookmark_export
from twitter_cli import cli as cli_mod
from twitter_cli import client as client_mod
from twitter_cli.bookmark_export import external_links, fetch_link_markdown, read_exported_ids
from twitter_cli.cli import cli
from twitter_cli.client import TwitterClient
from twitter_cli.exceptions import TwitterAPIError


def _client(max_count=200):
    client = TwitterClient.__new__(TwitterClient)
    client._request_delay = 0
    client._max_count = max_count
    return client


def _paged_timeline(monkeypatch, tweet_factory, pages):
    """Serve ``pages`` (lists of ids) one per request; cursors are 'c1', 'c2', ..."""
    requests = []

    def fake_get(operation, variables, features, field_toggles=None):
        requests.append(variables.get("cursor"))
        index = 0 if variables.get("cursor") is None else int(variables["cursor"][1:])
        return {"index": index}

    def fake_parse(data, get_instructions):
        index = data["index"]
        if isinstance(pages[index], Exception):
            raise pages[index]
        tweets = [tweet_factory(str(tweet_id)) for tweet_id in pages[index]]
        next_cursor = "c%d" % (index + 1) if index + 1 < len(pages) else None
        return tweets, next_cursor

    monkeypatch.setattr(client_mod, "parse_timeline_response", fake_parse)
    return fake_get, requests


def test_timeline_honours_explicit_count_beyond_max_count(monkeypatch, tweet_factory) -> None:
    pages = [list(range(start, start + 20)) for start in range(0, 100, 20)]
    client = _client(max_count=30)
    client._graphql_get, requests = _paged_timeline(monkeypatch, tweet_factory, pages)
    tweets = client.fetch_bookmarks(70)
    assert len(tweets) == 70  # previously clamped to rateLimit.maxCount (30)
    assert len(requests) == 4


def test_timeline_count_capped_at_safety_ceiling(monkeypatch, tweet_factory) -> None:
    monkeypatch.setattr(client_mod, "_ABSOLUTE_MAX_COUNT", 25)
    client = _client()
    client._graphql_get, _ = _paged_timeline(monkeypatch, tweet_factory, [list(range(20)), list(range(20, 40))])
    assert len(client.fetch_bookmarks(1000)) == 25


def test_on_page_receives_new_tweets_and_continuation(monkeypatch, tweet_factory) -> None:
    client = _client()
    client._graphql_get, _ = _paged_timeline(monkeypatch, tweet_factory, [[1, 2], [2, 3], [4]])
    seen = []
    client.fetch_bookmarks(100, on_page=lambda tweets, cursor: seen.append(([t.id for t in tweets], cursor)))
    assert seen == [(["1", "2"], "c1"), (["3"], "c2"), (["4"], None)]


# ── export helpers ──────────────────────────────────────────────────────


def test_read_exported_ids_drops_torn_last_line(tmp_path) -> None:
    path = tmp_path / "bm.jsonl"
    path.write_text('{"id": "1"}\n{"id": "2"}\n{"id": "3", "te', encoding="utf-8")
    assert read_exported_ids(str(path)) == {"1", "2"}
    assert path.read_text(encoding="utf-8") == '{"id": "1"}\n{"id": "2"}\n'


def test_external_links_skips_x_and_non_http(tweet_factory) -> None:
    tweet = tweet_factory(
        "1",
        urls=[
            "https://example.com/a",
            "https://x.com/u/status/2",
            "https://mobile.twitter.com/u",
            "https://t.co/abc",
            "ftp://example.com/file",
            "-rf",
            "https://example.com/a",
        ],
    )
    assert external_links(tweet) == ["https://example.com/a"]


def test_fetch_link_markdown(monkeypatch) -> None:
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        if "https://bad" in cmd:
            return SimpleNamespace(returncode=1, stdout="", stderr="Error: fetch failed")
        if "https://slow" in cmd:
            raise subprocess.TimeoutExpired(cmd, 1)
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"title": "T", "domain": "ok", "content": "# Hi"}),
            stderr="",
        )

    monkeypatch.setattr(bookmark_export.subprocess, "run", run)
    assert fetch_link_markdown("https://ok", "defuddle") == {
        "url": "https://ok",
        "title": "T",
        "domain": "ok",
        "markdown": "# Hi",
    }
    assert calls[0] == ["defuddle", "parse", "https://ok", "--markdown", "--json"]
    assert fetch_link_markdown("https://bad", "defuddle")["error"] == "Error: fetch failed"
    assert "timed out" in fetch_link_markdown("https://slow", "defuddle", timeout=1)["error"]


# ── `twitter bookmarks export` ──────────────────────────────────────────


class ExportClient:
    """Fake client: serves pages via on_page, optionally failing after N pages."""

    def __init__(self, tweet_factory, pages, fail_after=None, fail_exc=None):
        self.tweet_factory = tweet_factory
        self.pages = pages
        self.fail_after = fail_after
        self.fail_exc = fail_exc or TwitterAPIError(429, "Rate limited")
        self.calls = []

    def fetch_bookmarks(self, count, cursor=None, return_cursor=False, on_page=None):
        self.calls.append({"count": count, "cursor": cursor})
        index = 0 if cursor is None else int(cursor[1:])
        served = 0
        while index < len(self.pages):
            if self.fail_after is not None and served >= self.fail_after:
                raise self.fail_exc
            tweets = [self.tweet_factory(str(i), urls=["https://example.com/%s" % i]) for i in self.pages[index]]
            index += 1
            on_page(tweets, "c%d" % index if index < len(self.pages) else None)
            served += 1
        return []


@pytest.fixture
def export_env(monkeypatch, tmp_path):
    monkeypatch.setattr(cli_mod, "load_config", lambda: {"rateLimit": {}})
    out = tmp_path / "bm.jsonl"

    def use(client):
        monkeypatch.setattr(cli_mod, "_get_client", lambda config=None, quiet=False: client)
        return client

    return out, use


def _ids(path):
    return [json.loads(line)["id"] for line in path.read_text(encoding="utf-8").splitlines()]


def _state(path):
    return json.loads((path.parent / (path.name + ".state.json")).read_text(encoding="utf-8"))


def test_export_resumes_after_rate_limit(export_env, tweet_factory) -> None:
    out, use = export_env
    pages = [[1, 2], [3, 4], [5]]
    use(ExportClient(tweet_factory, pages, fail_after=1))

    result = CliRunner().invoke(cli, ["bookmarks", "export", str(out), "--json"])
    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["error"]["code"] == "rate_limited"
    assert "run the same command again to resume" in payload["error"]["message"].lower()
    assert payload["error"]["details"]["added"] == 2
    assert _ids(out) == ["1", "2"]
    assert _state(out) == {"version": 1, "cursor": "c1", "complete": False, "exported": 2}

    client = use(ExportClient(tweet_factory, pages))
    result = CliRunner().invoke(cli, ["bookmarks", "export", str(out), "--json"])
    assert result.exit_code == 0, result.output
    assert client.calls[0]["cursor"] == "c1"
    data = json.loads(result.output)["data"]
    assert data["added"] == 3 and data["total"] == 5 and data["complete"] is True
    assert _ids(out) == ["1", "2", "3", "4", "5"]
    assert _state(out)["complete"] is True


def test_export_rerun_after_complete_appends_only_new(export_env, tweet_factory) -> None:
    out, use = export_env
    use(ExportClient(tweet_factory, [[1, 2], [3]]))
    assert CliRunner().invoke(cli, ["bookmarks", "export", str(out), "--json"]).exit_code == 0

    client = use(ExportClient(tweet_factory, [[9, 1], [2, 3]]))
    result = CliRunner().invoke(cli, ["bookmarks", "export", str(out), "--json"])
    assert result.exit_code == 0, result.output
    assert client.calls[0]["cursor"] is None  # full rescan from the top
    assert _ids(out) == ["1", "2", "3", "9"]


def test_export_restart_discards_previous(export_env, tweet_factory) -> None:
    out, use = export_env
    use(ExportClient(tweet_factory, [[1, 2], [3]], fail_after=1))
    CliRunner().invoke(cli, ["bookmarks", "export", str(out), "--json"])
    client = use(ExportClient(tweet_factory, [[7]]))
    result = CliRunner().invoke(cli, ["bookmarks", "export", str(out), "--restart", "--json"])
    assert result.exit_code == 0, result.output
    assert client.calls[0]["cursor"] is None
    assert _ids(out) == ["7"]


def test_export_interrupt_keeps_progress(export_env, tweet_factory) -> None:
    out, use = export_env
    use(ExportClient(tweet_factory, [[1], [2]], fail_after=1, fail_exc=KeyboardInterrupt()))
    result = CliRunner().invoke(cli, ["bookmarks", "export", str(out)])
    assert result.exit_code == 130
    assert "Run the same command again to resume" in " ".join(result.output.split())
    assert _ids(out) == ["1"]
    assert _state(out)["cursor"] == "c1"


def test_export_max_and_invalid_max(export_env, tweet_factory) -> None:
    out, use = export_env
    client = use(ExportClient(tweet_factory, [[1]]))
    assert CliRunner().invoke(cli, ["bookmarks", "export", str(out), "-n", "5"]).exit_code == 0
    assert client.calls[0]["count"] == 5
    result = CliRunner().invoke(cli, ["bookmarks", "export", str(out), "-n", "0", "--json"])
    assert result.exit_code == 1


def test_export_fetch_links(monkeypatch, export_env, tweet_factory) -> None:
    out, use = export_env
    use(ExportClient(tweet_factory, [[1, 2]]))
    monkeypatch.setattr(bookmark_export, "find_defuddle", lambda: "/usr/bin/defuddle")
    monkeypatch.setattr(
        bookmark_export,
        "fetch_link_markdown",
        lambda url, defuddle: {"url": url, "title": "T", "markdown": "md"},
    )
    result = CliRunner().invoke(cli, ["bookmarks", "export", str(out), "--fetch-links", "--json"])
    assert result.exit_code == 0, result.output
    records = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert records[0]["links"] == [{"url": "https://example.com/1", "title": "T", "markdown": "md"}]
    assert json.loads(result.output)["data"]["linksFetched"] is True


def test_export_fetch_links_without_defuddle_warns(monkeypatch, export_env, tweet_factory) -> None:
    out, use = export_env
    use(ExportClient(tweet_factory, [[1]]))
    monkeypatch.setattr(bookmark_export, "find_defuddle", lambda: None)
    result = CliRunner().invoke(cli, ["bookmarks", "export", str(out), "--fetch-links"])
    assert result.exit_code == 0, result.output
    assert "defuddle not found" in result.output
    assert "links" not in json.loads(out.read_text(encoding="utf-8").splitlines()[0])
