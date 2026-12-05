"""`atk run-skill --result-file`がprocess-loopの判断の結果を成功の条件にすることを検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import time

import pytest

from agent_toolkit._atk import run_skill, run_skill_execution
from agent_toolkit._atk.loop import judgments, model
from agent_toolkit._common import process_tree
from agent_toolkit._testing import git_repository, loop_support
from agent_toolkit._testing.run_skill_support import _engine_env, _Env, _records, _run, set_orchestrate_environment

__all__ = ["_engine_env"]

_ACCEPT = json.dumps({"verdict": "accept", "reasons": ["完成条件ごとに確認の証拠がある"]})


def _accept_input(judgment_id: str = "accept-lane-01-1") -> str:
    judgments.write_input(loop_support.accept_input(judgment_id, stage="integration"))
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
    monkeypatch.setenv("AGENT_TOOLKIT_LOOP_LAUNCH", "launch-1")
    judgment_id = _accept_input()

    code, out, err = _judge(engine_env, capsys, judgment_id, "--result-file", str(judgments.result_path(judgment_id)))

    assert code == 0, err
    assert f"判断{judgment_id}の結果を検証した" in out
    session = _records(engine_env, "session")[0]
    assert session["env"]["AGENT_TOOLKIT_LOOP_JUDGMENT"] == judgment_id
    assert "AGENT_TOOLKIT_LOOP_LAUNCH" not in session["env"]
    goal = session["argv"][-1]
    assert f"decision-submit --judgment {judgment_id}" in goal
    assert pathlib.Path(goal.split("`")[3]).is_file()
    schema, submitted = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((engine_env.records.parent / "judgment-submits").glob("*.json"))
    ]
    assert schema["argv"] == ["--schema"] and schema["returncode"] == 0, schema
    assert json.loads(schema["stdout"])["kind"] == "accept"
    assert submitted["argv"] == ["--file", "-"] and submitted["returncode"] == 0, submitted
    assert json.loads(submitted["stdout"])["result"] == str(judgments.result_path(judgment_id))
    saved = judgments.read_confirmed(judgment_id, launch="launch-1")
    assert isinstance(saved, model.AcceptResult) and saved.verdict == "accept"


def test_same_judgment_is_locked_across_targets_and_other_judgment_runs(engine_env, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("FAKE_REPORT_MODE", "missing")
    monkeypatch.setenv("FAKE_JUDGMENT_RESULT", _ACCEPT)
    held = _accept_input("accept-lane-01-1")
    other = _accept_input("accept-lane-02-1")
    other_target = git_repository.init_repository(tmp_path / "other-target")
    started = tmp_path / "started"
    release = tmp_path / "release"
    env = {**os.environ, "FAKE_SESSION_STARTED_FILE": str(started), "FAKE_SESSION_HOLD_FILE": str(release)}
    launch = [sys.executable, "-c", "import sys; from agent_toolkit import atk; atk.main(sys.argv[1:])", "run-skill"]
    first_args = ["--target-repo", str(engine_env.repo), "--args", f"accept {held}"]
    first_args += ["--result-file", str(judgments.result_path(held)), "agent-toolkit:process-loop"]
    with process_tree.process_scope([*launch, *first_args], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as first:
        try:
            deadline = time.monotonic() + 60
            while not started.exists():
                assert first.poll() is None, first.communicate()
                assert time.monotonic() < deadline, "1回目の判断が開始しなかった"
                time.sleep(0.05)

            code, _out, err = _run(
                [
                    "--target-repo",
                    str(other_target),
                    "--args",
                    f"accept {held}",
                    "--result-file",
                    str(judgments.result_path(held)),
                    "agent-toolkit:process-loop",
                ],
                capsys,
            )
            assert code == run_skill.CONCURRENT_EXIT_CODE, err

            code, _out, err = _judge(engine_env, capsys, other, "--result-file", str(judgments.result_path(other)))
            assert code == 0, err
        finally:
            release.write_text("release")
            first.communicate(timeout=60)
    assert first.returncode == 0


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
    assert not judgments.confirmed_path(judgment_id).exists()


@pytest.mark.parametrize(
    ("arguments", "result_file", "message"),
    [
        ("accept missing-judgment", "default", "入力が無い"),
        ("select {id}", "default", "入力はacceptで、起動のselectと異なる"),
        ("accept {id}", None, "--result-file"),
        ("accept {id}", "/tmp/other.json", "--result-file"),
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


def test_judgment_submits_with_the_launcher_of_the_schedulers_own_distribution() -> None:
    """判断の結果は、ユーザーが導入した別版でなく、スケジューラーと同じ配布物のatkで提出する。  pyfltr: allow-comment"""
    goal = run_skill_execution.build_goal("agent-toolkit:process-loop", "escalate escalate-loop-1-1")
    launcher = run_skill_execution.JUDGMENT_LAUNCHER
    root = pathlib.Path(run_skill_execution.__file__).resolve().parents[2]
    assert launcher.is_file() and launcher.parent == root / "scripts"
    assert f"{launcher} wi process-loop decision-submit --judgment escalate-loop-1-1" in goal
    assert "`atk wi process-loop decision-submit" not in goal


def test_judgment_runs_in_its_own_directory_against_private_notes_without_origin(engine_env, monkeypatch, tmp_path, capsys):
    """originの無いローカル管理のprivate-notesでも、専用ディレクトリの判断が提出まで通る。  pyfltr: allow-comment"""
    monkeypatch.setenv("FAKE_REPORT_MODE", "missing")
    monkeypatch.setenv("FAKE_JUDGMENT_RESULT", _ACCEPT)
    monkeypatch.setenv("AGENT_TOOLKIT_LOOP_LAUNCH", "launch-1")
    notes = git_repository.init_repository(tmp_path / "private-notes")
    subprocess.run(["git", "-C", str(notes), "remote", "remove", "origin"], check=False, capture_output=True)
    assert subprocess.run(["git", "-C", str(notes), "remote"], check=True, capture_output=True, text=True).stdout == ""
    work = tmp_path / "work"
    work.mkdir()
    judgment_id = _accept_input()

    code, out, err = _run(
        [
            "--target-repo",
            str(notes),
            "--work-dir",
            str(work),
            "--args",
            f"accept {judgment_id}",
            "--result-file",
            str(judgments.result_path(judgment_id)),
            "agent-toolkit:process-loop",
        ],
        capsys,
    )

    assert code == 0, err
    assert f"判断{judgment_id}の結果を検証した" in out
    saved = judgments.read_confirmed(judgment_id, launch="launch-1")
    assert isinstance(saved, model.AcceptResult) and saved.verdict == "accept"
