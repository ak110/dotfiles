from __future__ import annotations

import pathlib
import subprocess

import pytest
import review_eval
from _review_eval_test_helpers import _cleanup_argv, _results
from _review_eval_test_helpers import _trial_root as _trial_root  # noqa: F401  # pytestがfixtureとして収集する。
from agent_toolkit._atk import trial_worktree
from agent_toolkit._atk.managed_temp import paths as trial_paths
from agent_toolkit._common import commit_hook_environment

_CASE = "small-known-consumer-tests"


def _prepare(out: pathlib.Path) -> int:
    return review_eval.main(["prepare", "--out", str(out), "--case", _CASE])


def test_prepare_passes_a_contract_without_case_identity(capsys) -> None:
    assert _prepare(trial_paths.temp_root() / "out") == 0
    (prepared,) = _results(capsys)
    contract = pathlib.Path(prepared["start"]["whole_contract_path"])
    try:
        assert contract.parent == pathlib.Path(prepared["start"]["cwd"]).parent
        text = contract.read_text(encoding="utf-8")
        assert text.startswith("# 作業契約\n") and "## 目的" in text and "## 守る制約" in text
        assert not [cue for cue in (_CASE, prepared["kind"], "評価", "見逃し", "誤指摘") if cue in text], text
    finally:
        subprocess.run(_cleanup_argv(prepared), check=True, capture_output=True)


def test_prepare_and_cleanup_accept_hooks_path_only_git_config(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", commit_hook_environment.config_parameter(tmp_path / "hooks"))
    assert _prepare(trial_paths.temp_root() / "out") == 0
    (prepared,) = _results(capsys)
    worktree = pathlib.Path(prepared["start"]["cwd"])
    assert worktree.is_dir()
    subprocess.run(_cleanup_argv(prepared), check=True, capture_output=True)
    assert not worktree.exists()


def test_prepare_reruns_with_the_same_out_after_failing_before_the_trial(monkeypatch, capsys) -> None:
    create = trial_worktree.create

    def reject(*_args, **_kwargs):
        raise ValueError("Gitのリポジトリ選択を上書きする環境変数を解除してから再実行する")

    monkeypatch.setattr(trial_worktree, "create", reject)
    out = trial_paths.temp_root() / "out"
    assert _prepare(out) == 1
    assert "環境変数を解除" in capsys.readouterr().err
    assert not list(out.glob("*"))

    monkeypatch.setattr(trial_worktree, "create", create)
    assert _prepare(out) == 0
    (prepared,) = _results(capsys)
    subprocess.run(_cleanup_argv(prepared), check=True, capture_output=True)


def test_prepare_keeps_an_existing_out(capsys) -> None:
    out = trial_paths.temp_root() / "out"
    assert _prepare(out) == 0
    (prepared,) = _results(capsys)
    case_dir = pathlib.Path(prepared["start"]["cwd"]).parent
    try:
        assert _prepare(out) == 1
        assert "出力先が既にある" in capsys.readouterr().err
        assert pathlib.Path(prepared["start"]["whole_contract_path"]).is_file()
        assert case_dir.is_dir()
    finally:
        subprocess.run(_cleanup_argv(prepared), check=True, capture_output=True)


@pytest.fixture(autouse=True)
def _no_inherited_git_config(monkeypatch) -> None:
    monkeypatch.delenv("GIT_CONFIG_PARAMETERS", raising=False)
