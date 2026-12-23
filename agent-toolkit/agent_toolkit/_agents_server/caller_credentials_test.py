"""runnerの担当へ、DBに残さず渡す値と、課金先を決める値の見分け。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit._agents_server import caller_credentials
from agent_toolkit._common import agents_db, claude_connection, delegated_session, runtime_environment, state_paths

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_KEY = "ANTHROPIC_API_KEY"


@pytest.fixture(autouse=True)
def _without_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(caller_credentials.claude_settings, "managed", lambda: False)


@pytest.mark.parametrize(
    ("name", "value", "saved"),
    [
        ("GITHUB_TOKEN", "dummy", False),
        ("PGPASSWORD", "dummy", False),
        ("MYSQL_PWD", "dummy", False),
        ("GITHUB_PAT", "dummy", False),
        ("STRIPE_KEY", "dummy", False),
        ("DATABASE_URL", "postgres://u:dummy@h/db", False),
        ("PWD", "/work", True),
        ("SSH_AUTH_SOCK", "/run/agent.sock", True),
        ("HTTPS_PROXY", "http://proxy.example:8080", True),
    ],
)
def test_credentials_are_never_kept_for_the_runner(tmp_path: pathlib.Path, name: str, value: str, saved: bool) -> None:
    payload, withheld = caller_credentials.split(runtime_environment.CallerContext({"PATH": "/bin", name: value}, tmp_path))
    assert withheld == ({} if saved else {name: value})
    assert saved or value not in json.dumps(payload)


@pytest.mark.parametrize("managed", [False, True])
@pytest.mark.parametrize("context", ["agent", "orchestrator-outside-the-runner"])
def test_authentication_follows_the_session_unless_a_connection_added_it(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, managed: bool, context: str
) -> None:
    """接続を設定したホストの担当の中の鍵だけは、その担当の接続が足した値なので、子へ渡さない。  pyfltr: allow-comment"""
    monkeypatch.setattr(caller_credentials.claude_settings, "managed", lambda: managed)
    mark = {agents_db.AGENT_ENV: "a2-parent"} if context == "agent" else {delegated_session.RERUN_CALLER: "conversation"}
    environment = {"PATH": "/bin", _KEY: "dummy", **mark}
    payload, withheld = caller_credentials.split(runtime_environment.CallerContext(environment, tmp_path))
    assert withheld == ({} if managed and context == "agent" else {_KEY: "dummy"})
    assert payload["required"] == ([] if managed else [_KEY])


@pytest.mark.parametrize(
    ("environment", "required"),
    [
        pytest.param(
            {"CLAUDE_CODE_USE_BEDROCK": "1", "AWS_SECRET_ACCESS_KEY": "dummy"}, ["AWS_SECRET_ACCESS_KEY"], id="bedrock"
        ),
        pytest.param({"AWS_SECRET_ACCESS_KEY": "dummy", "AWS_PROFILE": "work"}, [], id="aws-for-other-tools"),
        pytest.param({"ANTHROPIC_CUSTOM_HEADERS": "x: dummy"}, ["ANTHROPIC_CUSTOM_HEADERS"], id="header"),
        pytest.param({"ANTHROPIC_MODEL": "m"}, [], id="model"),
        pytest.param({"OPENAI_API_KEY": "dummy"}, [], id="another-engine"),
        pytest.param({"CLAUDE_CODE_OAUTH_TOKEN": "dummy"}, ["CLAUDE_CODE_OAUTH_TOKEN"], id="subscription-token"),
    ],
)
def test_only_values_that_decide_who_pays_are_required(
    tmp_path: pathlib.Path, environment: dict[str, str], required: list[str]
) -> None:
    payload, withheld = caller_credentials.split(runtime_environment.CallerContext(environment, tmp_path))
    assert payload["required"] == required
    assert "dummy" not in json.dumps(payload)
    kept = {name: value for name, value in environment.items() if name not in withheld}
    assert payload["environment"] == kept
    assert environment.get("ANTHROPIC_MODEL") == kept.get("ANTHROPIC_MODEL")


@pytest.mark.parametrize(
    ("settings", "required"),
    [
        pytest.param({"apiKeyHelper": "print dummy"}, True, id="helper"),
        pytest.param({"env": {_KEY: "dummy"}}, True, id="key"),
        pytest.param({"env": {"SERVICE": "dummy"}}, False, id="other-variable"),
    ],
)
def test_settings_given_as_text_are_passed_without_being_stored(
    tmp_path: pathlib.Path, settings: dict[str, object], required: bool
) -> None:
    text = json.dumps(settings)
    caller = runtime_environment.CallerContext({}, tmp_path, parent_settings=text)
    payload, withheld = caller_credentials.split(caller)
    assert withheld == {caller_credentials.SETTINGS: text} and "dummy" not in json.dumps(payload)
    assert (caller_credentials.SETTINGS in payload["required"]) is required
    assert caller_credentials.resupplied(payload, {}, caller) == withheld
    other = runtime_environment.CallerContext({}, tmp_path)
    assert caller_credentials.resupplied(payload, {}, other) == {}
    assert caller_credentials.lost(payload, other, {}) == ([caller_credentials.SETTINGS] if required else [])


@pytest.mark.parametrize("temporary", [False, True])
def test_authentication_command_survives_the_end_of_the_parent(tmp_path: pathlib.Path, temporary: bool) -> None:
    """担当へ渡した一時の設定は担当の終わりに消えるため、場所でなく中身を子へ渡す。  pyfltr: allow-comment"""
    settings: str | None = json.dumps({"apiKeyHelper": "print dummy"})
    path = tmp_path / "settings.json"
    if temporary:
        path = pathlib.Path(claude_connection.merge_settings(settings, {}, "root", force_file=True, isolate_auth=False))
        assert path.is_relative_to(state_paths.state_dir())
    else:
        path.write_text(settings or "", encoding="utf-8")
    caller = runtime_environment.CallerContext({}, tmp_path, parent_settings=str(path))
    payload, withheld = caller_credentials.split(caller)
    assert (payload["parent_settings"], bool(withheld)) == ((None, True) if temporary else (str(path), False))
    assert payload["required"] == ([caller_credentials.SETTINGS] if temporary else [])
