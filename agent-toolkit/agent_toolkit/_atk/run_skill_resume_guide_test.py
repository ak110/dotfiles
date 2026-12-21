"""run-skillの起動の入力が、報告用UWIへコピーする再開の手順を含むことを確かめる。

手順はホスト・作業ディレクトリ・再開コマンドである。  pyfltr: allow-comment
"""

from __future__ import annotations

import pathlib

import pytest

from agent_toolkit._atk import run_skill_execution
from agent_toolkit._testing.run_skill_support import _engine_env, _Env, _records, _run, set_orchestrate_environment

__all__ = ["_engine_env"]

_WORK = pathlib.Path("/work/my repo")


@pytest.mark.parametrize(
    ("opus", "command"),
    [(True, "cd '/work/my repo' && opus --resume sid-1"), (False, "cd '/work/my repo' && claude --resume sid-1")],
)
def test_claude_guide_resumes_the_session_id_in_the_work_directory(opus: bool, command: str) -> None:
    guide = run_skill_execution.resume_guide("claude", "sid-1", _WORK, host="host-a", opus_available=opus, os_name="posix")

    assert guide.startswith(run_skill_execution.RESUME_GUIDE_LEAD)
    assert "ホスト`host-a`" in guide and "作業ディレクトリ`/work/my repo`" in guide
    assert f"再開コマンド`{command}`" in guide


@pytest.mark.parametrize(
    ("engine", "variable", "resume"),
    [("codex", "CODEX_THREAD_ID", "codex resume"), ("agy", "ANTIGRAVITY_CONVERSATION_ID", "agy --conversation")],
)
def test_engines_without_a_known_id_read_it_from_the_environment(engine: str, variable: str, resume: str) -> None:
    guide = run_skill_execution.resume_guide(engine, None, _WORK, host="host-a", os_name="posix")

    assert f"再開コマンド`cd '/work/my repo' && {resume} <セッションID>`" in guide
    assert f"環境変数`{variable}`の値に置き換える" in guide
    assert "ホスト`host-a`" in guide


def test_windows_guide_quotes_the_directory_for_the_shell() -> None:
    guide = run_skill_execution.resume_guide(
        "claude", "sid-1", pathlib.Path("C:/work/repo"), host="host-a", opus_available=True, os_name="nt"
    )

    assert '再開コマンド`cd "C:/work/repo" && opus --resume sid-1`' in guide


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_launched_goal_carries_the_guide_for_the_launched_session(
    engine_env: _Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], engine: str
) -> None:
    set_orchestrate_environment(monkeypatch, f"{engine}:test-model/low")

    code, _out, error = _run(["--target-repo", str(engine_env.repo), "my-skill"], capsys)

    assert code == 0, error
    argv = _records(engine_env, "session")[0]["argv"]
    goal = argv[-1]
    assert run_skill_execution.RESUME_GUIDE_LEAD in goal
    assert f"作業ディレクトリ`{engine_env.repo.resolve()}`" in goal or f"作業ディレクトリ`{engine_env.repo}`" in goal
    if engine == "claude":
        assert f"--resume {argv[argv.index('--session-id') + 1]}`" in goal
    else:
        assert "codex resume <セッションID>" in goal and "CODEX_THREAD_ID" in goal
