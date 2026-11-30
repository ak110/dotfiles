from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._atk import run_skill, run_skill_lookup
from agent_toolkit._testing.process_loop_support import set_orchestrate_environment
from agent_toolkit._testing.run_skill_support import _engine_env, _Env, _records, _run

__all__ = ["_engine_env"]


def _skill(directory: pathlib.Path, name: str) -> None:
    (directory / name).mkdir(parents=True)
    (directory / name / "SKILL.md").write_text(f"# {name}\n", encoding="utf-8")


@pytest.fixture(name="repo")
def _repo(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    return repo


@pytest.mark.parametrize(
    "skill",
    [
        "agent-toolkit:atk-mode",
        "agent-toolkit:review-session",
        "agent-toolkit:process-wi",
        "agent-basics:bugfix",
        "bugfix",
        "example-plugin:check-logs",
    ],
)
def test_existing_or_unverifiable_skill_passes(repo: pathlib.Path, skill: str) -> None:
    assert run_skill_lookup.unknown_skill(skill, repo) is None


@pytest.mark.parametrize(
    "directory",
    [
        pathlib.Path(".claude/skills"),
        pathlib.Path(".agents/skills"),
        pathlib.Path("~/.claude/skills"),
        pathlib.Path("~/.agents/skills"),
        pathlib.Path("~/.codex/skills"),
    ],
)
def test_project_and_user_skill_passes(repo: pathlib.Path, directory: pathlib.Path) -> None:
    base = pathlib.Path.home() / directory.relative_to("~") if directory.parts[0] == "~" else repo / directory
    _skill(base, "check-logs")
    assert run_skill_lookup.unknown_skill("check-logs", repo) is None


def test_unknown_skill_suggests_close_name(repo: pathlib.Path) -> None:
    _skill(repo / ".claude" / "skills", "check-logs")
    assert run_skill_lookup.unknown_skill("agent-toolkit:session-review", repo) == (
        "スキル`agent-toolkit:session-review`が見つからないため起動しなかった",
        "候補（`agent-toolkit:review-session`）から選んで再実行する",
    )
    message, action = run_skill_lookup.unknown_skill("check-log", repo) or ("", "")
    assert message == "スキル`check-log`が見つからないため起動しなかった"
    assert "`check-logs`" in action
    assert run_skill_lookup.unknown_skill("agent-basics:bugfx", repo) is not None


def test_unknown_skill_without_close_name_shows_where_to_look(repo: pathlib.Path) -> None:
    assert run_skill_lookup.unknown_skill("zzzz", repo) == (
        "スキル`zzzz`が見つからないため起動しなかった",
        "対象リポジトリの`.claude/skills/`かプラグインの`skills/`にあるスキル名を指定して再実行する",
    )


def test_run_skill_does_not_launch_unknown_skill(engine_env: _Env, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, err = _run(["--target-repo", str(engine_env.repo), "agent-toolkit:session-review"], capsys)
    assert code == 2
    assert not out
    assert "スキル`agent-toolkit:session-review`が見つからないため起動しなかった" in err
    assert "`agent-toolkit:review-session`" in err
    assert not _records(engine_env, "session")
    assert not _records(engine_env, "probe")


def test_unknown_skill_stops_before_resolving_model_candidates(
    engine_env: _Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    set_orchestrate_environment(monkeypatch, "claude:sonnet/high,codex:sol/low")
    calls: list[object] = []

    def record_call(**kwargs: object) -> list[tuple[str, str, str]]:
        calls.append(kwargs)
        return []

    monkeypatch.setattr(run_skill._orchestrator, "resolve_specs", record_call)
    code, out, err = _run(["--target-repo", str(engine_env.repo), "zzzz-no-such-skill"], capsys)
    assert code == 2
    assert not out
    assert "スキル`zzzz-no-such-skill`が見つからないため起動しなかった" in err
    assert not calls
    assert not list(engine_env.records.glob("*.json"))
