"""統合時検証の再実行の絞り込みと、不安定な試験・止まった試験の表示を確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import sys

import pytest

from agent_toolkit._atk import verification_failures
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_integration_support import (
    _integration_args,
    _integration_selection,
    _write_empty_finalization_manifest,
)
from agent_toolkit._testing.lane_support import _create, _invoke

pytestmark = pytest.mark.usefixtures("own_process_tree")

# lintと試験の2段を持つ検証。前回の記録を受けたら、成功したlintを省いて試験だけをやり直す。  pyfltr: allow-comment
_TWO_STAGES = """
import json, os, pathlib, sys
calls = pathlib.Path(sys.argv[1])
done = calls.read_text().split() if calls.exists() else []
previous = os.environ.get("AGENT_TOOLKIT_PREVIOUS_VERIFICATION_RECORD")
if not (previous and json.loads(pathlib.Path(previous).read_text())["child_exit_code"]):
    done.append("lint")
done.append("tests")
calls.write_text(" ".join(done))
runs = done.count("tests")
if runs < 4:
    name = {1: "a_test.py::test_a[x y]", 2: "b_test.py::test_b", 3: "b_test.py::test_b"}[runs]
    print(f"FAILED {name} - AssertionError")
    raise SystemExit(1)
"""


def _project(worktree: pathlib.Path, argv: list[str]) -> str:
    (worktree / "pyproject.toml").write_text(
        "[tool.agent-toolkit.lane-integration]\nverification = " + json.dumps(argv) + "\n", encoding="utf-8"
    )
    return git_repository.commit_all(worktree, "必須検証")


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.cpu_limit(3.0, reason="同じHEADの統合時検証を4回やり直し、段の実行と失敗の表示を回ごとに比べる。")
def test_rerun_skips_passed_stage_and_reports_changing_failures(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], restart: bool
) -> None:
    repo, selection, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selection, monkeypatch, repo)
    calls = tmp_path / "calls"
    head = _project(pathlib.Path(record["worktree"]), [sys.executable, "-c", _TWO_STAGES, str(calls)])
    manifest = _write_empty_finalization_manifest(tmp_path)
    args = (*_integration_args(record, repo, manifest, head), "--run-verification")
    again = (*args, "--restart-review") if restart else args

    code, first, stderr = _invoke(capsys, *args)
    assert code != 0 and first["results"]["verification-project-0"]["failed_tests"] == ["a_test.py::test_a[x y]"], stderr
    assert calls.read_text() == "lint tests" and "不安定な試験" not in stderr

    code, second, stderr = _invoke(capsys, *again)
    assert code != 0 and calls.read_text() == "lint tests tests", stderr
    assert "不安定な試験の疑い）: 今回 b_test.py::test_b / 前の回 a_test.py::test_a[x y]" in second["error"]

    code, third, stderr = _invoke(capsys, *again)
    assert code != 0 and "不安定な試験" not in third["error"], stderr

    code, last, stderr = _invoke(capsys, *again)
    assert code == 0 and last["phase"] == "finalized", stderr
    assert calls.read_text() == "lint tests tests tests tests"
    assert "今回 失敗なし / 前の回 b_test.py::test_b" in stderr


@pytest.mark.parametrize("verbose", [True, False])
def test_timeout_names_running_tests_or_remaining_processes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], verbose: bool
) -> None:
    repo, selection, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selection, monkeypatch, repo)
    output = "a_test.py::test_done\n[gw0] [ 50%] PASSED a_test.py::test_done\nb_test.py::test_stuck" if verbose else "開始"
    source = f"import time; print({output!r}, flush=True); time.sleep(60)"
    head = _project(pathlib.Path(record["worktree"]), [sys.executable, "-c", source, "secret-token"])
    manifest = _write_empty_finalization_manifest(tmp_path)
    data = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(json.dumps({**data, "verification_timeout": 1}), encoding="utf-8")

    code, state, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head), "--run-verification")

    running = state["results"]["verification-project-0"]["running"]
    assert code != 0, stderr
    if verbose:
        assert running == {"tests": ["b_test.py::test_stuck"], "processes": []}
        assert "止めた時に実行中だった試験: b_test.py::test_stuck" in state["error"]
    else:
        assert running["tests"] == [] and running["processes"][0]["cpu_seconds"] >= 0
        assert "残っていたプロセス: " in state["error"]
    assert "secret-token" not in json.dumps(state, ensure_ascii=False)


def test_failed_tests_are_read_from_pytest_vitest_and_pyfltr(tmp_path: pathlib.Path) -> None:
    diagnostic = {
        "kind": "diagnostic",
        "command": "pytest",
        "file": "c_test.py",
        "messages": [{"line": 3, "msg": "test_c: assert False"}],
    }
    lines = [
        "FAILED a_test.py::test_a - boom",
        "\x1b[31m FAIL \x1b[0m web/b.test.ts > 一覧 > 並べ替える",
        "PASSED d_test.py::test_d",
        json.dumps(diagnostic),
    ]
    stdout = tmp_path / "stdout.bin"
    stdout.write_text("\n".join(lines), encoding="utf-8")

    assert verification_failures.failed_tests({"stdout_path": str(stdout), "stderr_path": None}) == [
        "a_test.py::test_a",
        "c_test.py::test_c",
        "web/b.test.ts > 一覧 > 並べ替える",
    ]


def test_summary_shows_exit_code_of_each_verification_on_failure_and_success(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """統合の出力だけで、検査ごとの終了コードを統合自体の終了コードと分けて読める。  pyfltr: allow-comment"""
    repo, selection, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selection, monkeypatch, repo)
    calls = tmp_path / "calls"
    source = "import pathlib, sys; p = pathlib.Path(sys.argv[1]); p.write_text(p.read_text() + 'x' if p.exists() else 'x'); "
    source += "raise SystemExit(3 if p.read_text() == 'x' else 0)"
    head = _project(pathlib.Path(record["worktree"]), [sys.executable, "-c", source, str(calls)])
    args = (*_integration_args(record, repo, _write_empty_finalization_manifest(tmp_path), head), "--run-verification")

    code, failed, stderr = _invoke(capsys, *args)
    assert code == 2 and failed["verification_summary"] == ["verification-0: rc=0", "verification-project-0: rc=3"], stderr

    code, passed, stderr = _invoke(capsys, *args)
    assert code == 0 and passed["phase"] == "finalized", stderr
    assert passed["verification_summary"][-1] == "verification-project-0: rc=0"
    assert not any("対象が空" in line for line in passed["verification_summary"])


def test_summary_tells_empty_range_apart_from_project_verification_that_ran(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """統合先が候補を含み差分が空なら、差分は検査なしと示し、起動した検査の終了コードは別の行に示す。  pyfltr: allow-comment"""
    repo, selection, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selection, monkeypatch, repo)
    calls = tmp_path / "calls"
    source = "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text(sys.argv[2])"
    head = _project(pathlib.Path(record["worktree"]), [sys.executable, "-c", source, str(calls)])
    git_repository.git_output(repo, "merge", "--ff-only", head)
    args = (*_integration_args(record, repo, _write_empty_finalization_manifest(tmp_path), head), "--run-verification")

    code, state, stderr = _invoke(capsys, *args)

    assert code == 0 and state["phase"] == "finalized", stderr
    assert calls.read_text(encoding="utf-8") == head
    assert state["verification_summary"] == [
        f"差分（{head}..{head}）: 対象が空で検査なし。差分によらない検査は各行のrcで示す",
        "verification-0: rc=0",
        "verification-project-0: rc=0",
    ]
    assert "verification-skipped" not in state["results"]
