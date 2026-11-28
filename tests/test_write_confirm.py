"""--dry-run and confirmation prompts for write commands (upstream PR #19)."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from twitter_cli import cli as cli_mod
from twitter_cli.cli import cli
from twitter_cli.config import load_config


class FakeClient:
    def __init__(self) -> None:
        self.calls = []

    def create_tweet(self, text, reply_to_id=None, media_ids=None):
        self.calls.append(("create_tweet", text, reply_to_id))
        return "999"

    def quote_tweet(self, tweet_id, text, media_ids=None):
        self.calls.append(("quote_tweet", tweet_id, text))
        return "998"

    def like_tweet(self, tweet_id):
        self.calls.append(("like_tweet", tweet_id))

    def delete_tweet(self, tweet_id):
        self.calls.append(("delete_tweet", tweet_id))

    def resolve_user_id(self, screen_name):
        self.calls.append(("resolve_user_id", screen_name))
        return "42"

    def follow_user(self, user_id):
        self.calls.append(("follow_user", user_id))


@pytest.fixture
def fake_client(monkeypatch):
    client = FakeClient()
    monkeypatch.setattr(cli_mod, "_get_client", lambda config=None, quiet=False: client)
    monkeypatch.setattr(cli_mod, "load_config", lambda: {"confirm": True, "rateLimit": {}})
    return client


def _interactive(monkeypatch, value=True):
    monkeypatch.setattr(cli_mod, "_stdin_is_interactive", lambda: value)


@pytest.mark.parametrize(
    "args,expected",
    [
        (["post", "hello", "--dry-run", "--json"], {"action": "post", "text": "hello", "longForm": False}),
        (
            ["reply", "https://x.com/a/status/123", "hi", "--dry-run", "--json"],
            {"action": "reply", "replyTo": "123", "text": "hi"},
        ),
        (["quote", "123", "look", "--dry-run", "--json"], {"action": "quote", "quotedId": "123"}),
        (["like", "123", "--dry-run", "--json"], {"action": "liking_tweet", "id": "123"}),
        (["follow", "@alice", "--dry-run", "--json"], {"action": "follow", "screenName": "alice"}),
        (["delete", "123", "--dry-run", "--json"], {"action": "deleting_tweet", "id": "123"}),
    ],
)
def test_dry_run_sends_nothing(monkeypatch, fake_client, args, expected) -> None:
    _interactive(monkeypatch)  # a dry run never prompts, even in a terminal
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)["data"]
    assert data["dryRun"] is True
    for key, value in expected.items():
        assert data[key] == value
    assert fake_client.calls == []


def test_dry_run_reports_long_form_routing(fake_client) -> None:
    result = CliRunner().invoke(cli, ["post", "x" * 300, "--dry-run", "--json"])
    data = json.loads(result.output)["data"]
    assert data["weightedLength"] == 300
    assert data["longForm"] is True


def test_dry_run_human_output(fake_client) -> None:
    result = CliRunner().invoke(cli, ["post", "hello", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "Dry run: nothing was sent." in result.output
    assert "text: hello" in result.output
    assert fake_client.calls == []


def test_post_asks_and_cancels(monkeypatch, fake_client) -> None:
    _interactive(monkeypatch)
    result = CliRunner().invoke(cli, ["post", "hello"], input="n\n")
    assert result.exit_code == 1
    assert "Send?" in result.output
    assert "Cancelled; nothing was sent." in result.output
    assert fake_client.calls == []


def test_post_asks_and_sends(monkeypatch, fake_client) -> None:
    _interactive(monkeypatch)
    result = CliRunner().invoke(cli, ["post", "hello"], input="\n")
    assert result.exit_code == 0, result.output
    assert fake_client.calls == [("create_tweet", "hello", None)]


@pytest.mark.parametrize(
    "interactive,extra,config_confirm",
    [
        (True, ["--yes"], True),
        (True, ["-y"], True),
        (True, [], False),  # confirm: false in config
        (False, [], True),  # piped/agent use never prompts for sends
        (True, ["--json"], True),  # structured output never prompts
    ],
)
def test_post_skips_prompt(monkeypatch, fake_client, interactive, extra, config_confirm) -> None:
    _interactive(monkeypatch, interactive)
    monkeypatch.setattr(cli_mod, "load_config", lambda: {"confirm": config_confirm, "rateLimit": {}})
    result = CliRunner().invoke(cli, ["post", "hello", *extra])
    assert result.exit_code == 0, result.output
    assert "Send?" not in result.output
    assert fake_client.calls == [("create_tweet", "hello", None)]


def test_simple_actions_never_prompt(monkeypatch, fake_client) -> None:
    _interactive(monkeypatch)
    result = CliRunner().invoke(cli, ["like", "123"])
    assert result.exit_code == 0, result.output
    assert fake_client.calls == [("like_tweet", "123")]


def test_delete_defaults_to_no(monkeypatch, fake_client) -> None:
    _interactive(monkeypatch)
    result = CliRunner().invoke(cli, ["delete", "123"], input="\n")
    assert result.exit_code == 1
    assert "Are you sure? [y/N]" in result.output
    assert fake_client.calls == []


def test_delete_confirmed(monkeypatch, fake_client) -> None:
    _interactive(monkeypatch)
    result = CliRunner().invoke(cli, ["delete", "123"], input="y\n")
    assert result.exit_code == 0, result.output
    assert fake_client.calls == [("delete_tweet", "123")]


def test_delete_non_interactive_requires_yes(monkeypatch, fake_client) -> None:
    _interactive(monkeypatch, False)
    result = CliRunner().invoke(cli, ["delete", "123", "--json"])
    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["error"]["code"] == "invalid_input"
    assert "--yes" in payload["error"]["message"]
    assert fake_client.calls == []

    result = CliRunner().invoke(cli, ["delete", "123", "--yes", "--json"])
    assert result.exit_code == 0, result.output
    assert fake_client.calls == [("delete_tweet", "123")]


@pytest.mark.parametrize(
    "raw,expected",
    [("confirm: false", False), ("confirm: 'no'", False), ("confirm: true", True), ("{}", True)],
)
def test_confirm_config_key(tmp_path, raw, expected) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(raw + "\n", encoding="utf-8")
    assert load_config(str(path))["confirm"] is expected
