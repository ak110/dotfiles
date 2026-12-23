import json
import pathlib
import subprocess
from typing import Any

import pytest

from agent_toolkit._atk import claude_connection, orchestrator
from agent_toolkit._testing import git_repository


def _probe(tmp_path: pathlib.Path, environment: dict[str, str]) -> None:
    orchestrator.select_available(
        [("claude", "model", "low")], environment, tmp_path, orchestrator.ProbeContext("test", "確認")
    )


@pytest.mark.parametrize("kind", ["subscription", "payg"])
@pytest.mark.parametrize("source", ["none", "user", "project", "local"])
def test_cli_descendants_receive_only_configured_empty_keys(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, kind: claude_connection.ConnectionKind, source: str
) -> None:
    git_repository.init_repository(tmp_path)
    api = tmp_path / "api.env"
    api.write_text("ANTHROPIC_API_KEY=key\nAWS_PROFILE=profile\nCUSTOM_CONNECTION=api\n")
    user = tmp_path / "user"
    user.mkdir()
    (tmp_path / ".claude").mkdir()
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "unlimited")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(user))
    locations = {
        "user": user / "settings.json",
        "project": tmp_path / ".claude/settings.json",
        "local": tmp_path / ".claude/settings.local.json",
    }
    if source != "none":
        locations[source].write_text(json.dumps({"env": {"AWS_PROFILE": "source-profile"}}))
    credits_path = tmp_path / "credits.env"
    credits_path.write_text("ANTHROPIC_API_KEY=credits-key\nCREDITS_CONNECTION=credits\n", encoding="utf-8")
    selected = claude_connection.Connection(kind, str(api) if kind == "payg" else None, (str(credits_path), str(api)))
    monkeypatch.setattr(claude_connection, "candidates", lambda *_args, **_kwargs: claude_connection.Candidates((selected,)))
    monkeypatch.setattr(orchestrator, "_probe_model", lambda *_args, **_kwargs: "model")
    effective: list[dict[str, str]] = []

    def launched(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[0] == "git":
            return subprocess.CompletedProcess(argv, 0, str(tmp_path) + "\n", "")
        if argv[1:] == ["auth", "status"]:
            return subprocess.CompletedProcess(argv, 0, '{"authMethod": "claude.ai"}', "")
        value = argv[argv.index("--settings") + 1]
        settings = json.loads(value if value.startswith("{") else pathlib.Path(value).read_text())
        effective.append({**kwargs["env"], **settings["env"]})
        return subprocess.CompletedProcess(argv, 0, "OK", "")

    monkeypatch.setattr(subprocess, "run", launched)
    environment = {
        "AWS_PROFILE": "parent",
        "CUSTOM_CONNECTION": "parent",
        "ANTHROPIC_API_KEY": "parent",
        "CREDITS_CONNECTION": "parent-credits",
    }
    _probe(tmp_path, environment)
    assert len(effective) == 1
    values = effective[0]
    assert values.get("AWS_PROFILE") == ("profile" if kind == "payg" else "" if source != "none" else None)
    assert values.get("CUSTOM_CONNECTION") == ("api" if kind == "payg" else None)
    assert "CREDITS_CONNECTION" not in values
    assert not any(value == "" for key, value in values.items() if key in {"CUSTOM_CONNECTION", "ANTHROPIC_API_KEY"})


@pytest.mark.parametrize("content", ["# empty\n", "invalid", "ANTHROPIC_API_KEY=\n", "ANTHROPIC_API_KEY=key\n"])
def test_api_only_has_no_implicit_authentication(monkeypatch: pytest.MonkeyPatch, content: str) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_ENV", content)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "unlimited")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_WEEKLY_BUDGET_USD", "unlimited")
    monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_CLAUDE_CREDITS_ENV", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "parent-api")
    choices = claude_connection.candidates("delegate")
    if content == "ANTHROPIC_API_KEY=key\n":
        assert [value.kind for value in choices.connections] == ["payg"]
    else:
        with pytest.raises(ValueError, match="Claude接続候補がありません"):
            choices.require_first()


@pytest.mark.usefixtures("subscription_only_backend")
def test_subscription_with_disallowed_payg_reaches_cli_isolated(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_ENV", "ANTHROPIC_API_KEY=payg-key")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "0")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_WEEKLY_BUDGET_USD", "0")
    monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_CLAUDE_CREDITS_ENV", raising=False)
    monkeypatch.setattr(orchestrator, "_probe_model", lambda *_args, **_kwargs: "model")
    observed: list[dict[str, str]] = []

    def launched(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[0] == "git":
            return subprocess.CompletedProcess(argv, 0, str(tmp_path) + "\n", "")
        if argv[1:] == ["auth", "status"]:
            return subprocess.CompletedProcess(argv, 0, '{"authMethod": "claude.ai", "loggedIn": true}', "")
        value = argv[argv.index("--settings") + 1]
        selected = json.loads(value if value.startswith("{") else pathlib.Path(value).read_text(encoding="utf-8"))
        effective = {**kwargs["env"], **selected["env"]}
        observed.append(effective)
        assert effective["CLAUDE_CODE_OAUTH_TOKEN"] == "subscription"
        assert not effective.get("ANTHROPIC_API_KEY")
        assert not selected.get("apiKeyHelper")
        return subprocess.CompletedProcess(argv, 0, "OK", "")

    monkeypatch.setattr(subprocess, "run", launched)
    environment = {
        "ANTHROPIC_API_KEY": "parent-api",
        "CLAUDE_CODE_OAUTH_TOKEN": "subscription",
    }
    _probe(tmp_path, environment)
    assert len(observed) == 1
