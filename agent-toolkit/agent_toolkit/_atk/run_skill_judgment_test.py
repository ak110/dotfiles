"""`atk run-skill --result-file`がprocess-loopの判断の結果を成功の条件にすることを検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import time

import pytest

from agent_toolkit._atk.loop import judgments, model
from agent_toolkit._testing.process_loop_support import set_orchestrate_environment
from agent_toolkit._testing.run_skill_support import _engine_env, _Env, _records, _run

__all__ = ["_engine_env"]

_ACCEPT = json.dumps({"verdict": "accept", "reasons": ["完成条件ごとに確認の証拠がある"]})


def _accept_input(judgment_id: str = "accept-lane-01-1") -> str:
    judgments.write_input(
        model.AcceptInput(
            judgment_id=judgment_id,
            kind="accept",
            created_at=time.time(),
            stage="integration",
            lane={"lane_id": "lane-01"},
            report={"phase": "integration_ready"},
            diff_stat="1 file changed",
            checks={"head_matches": True},
        )
    )
    return judgment_id


def _judge(engine_env: _Env, capsys: pytest.CaptureFixture[str], judgment_id: str, *extra: str) -> tuple[int, str, str]:
    return _run(
        [
            "--target-repo",
            str(engine_env.repo),
            "--args",
            f"accept {judgment_id}",
            *extra,
            "agent-toolkit:process-loop",
        ],
        capsys,
    )


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_judgment_succeeds_only_with_result_written_by_this_run(engine_env, monkeypatch, capsys, engine):
    set_orchestrate_environment(monkeypatch, f"{engine}:test-model/low")
    monkeypatch.setenv("FAKE_REPORT_MODE", "missing")
    monkeypatch.setenv("FAKE_JUDGMENT_RESULT", _ACCEPT)
    judgment_id = _accept_input()

    code, out, err = _judge(engine_env, capsys, judgment_id, "--result-file", str(judgments.result_path(judgment_id)))

    assert code == 0, err
    assert f"判断{judgment_id}の結果を検証した" in out
    session = _records(engine_env, "session")[0]
    assert session["env"]["AGENT_TOOLKIT_LOOP_JUDGMENT"] == judgment_id
    goal = session["argv"][-1]
    assert f"decision-submit --judgment {judgment_id}" in goal
    assert pathlib.Path(goal.split("`")[3]).is_file()
    saved = judgments.read_result(judgment_id, run_id=session["env"]["AGENT_TOOLKIT_RUN_SKILL_ID"])
    assert isinstance(saved, model.AcceptResult) and saved.verdict == "accept"


@pytest.mark.parametrize("stale", [False, True])
def test_judgment_fails_without_result_from_this_run(engine_env, monkeypatch, capsys, stale):
    monkeypatch.setenv("FAKE_REPORT_MODE", "missing")
    monkeypatch.delenv("FAKE_JUDGMENT_RESULT", raising=False)
    judgment_id = _accept_input()
    if stale:
        judgments.submit(judgment_id, _ACCEPT, run_id="0" * 32)

    code, _out, err = _judge(engine_env, capsys, judgment_id, "--result-file", str(judgments.result_path(judgment_id)))

    assert code == 1
    assert f"判断{judgment_id}の正しい結果をこの実行が書いていない" in err
    assert ("別の実行" in err) is stale


@pytest.mark.parametrize(
    ("arguments", "result_file", "message"),
    [
        ("accept missing-judgment", "default", "入力が無い"),
        ("select {id}", "default", "入力はacceptで、起動のselectと異なる"),
        ("accept {id}", None, "--result-file"),
        ("accept {id}", "/tmp/other.json", "--result-file"),
        ("inspect", "default", "--result-fileはprocess-loopの判断"),
    ],
)
def test_judgment_preflight_rejects_inconsistent_launch(engine_env, capsys, arguments, result_file, message):
    judgment_id = _accept_input()
    path = str(judgments.result_path(judgment_id)) if result_file == "default" else result_file
    code, _out, err = _run(
        [
            "--target-repo",
            str(engine_env.repo),
            "--args",
            arguments.format(id=judgment_id),
            *(["--result-file", path] if path else []),
            "agent-toolkit:process-loop",
        ],
        capsys,
    )
    assert code == 2
    assert message in err
    assert not _records(engine_env, "session")
