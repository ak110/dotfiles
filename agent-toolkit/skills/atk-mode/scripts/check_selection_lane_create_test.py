import io
import json
import pathlib
import sys

import pytest
import yaml
from agent_toolkit._atk.wi.listing import selection_snapshot
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import _invoke
from agent_toolkit._testing.selection_check_support import _awi, _dispatch
from agent_toolkit._testing.selection_check_support import fixture_env as fixture_env


def test_lane_create_uses_bound_from_generated_and_merged_selection(
    env: tuple[pathlib.Path, pathlib.Path],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, notes = env
    git_repository.commit_all(repo, "初期状態")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "selection-lane-create")
    names = [f"20261204-100000-{index:03d}.md" for index in range(1, 12)]
    for name in names[:-1]:
        _awi(notes, name, "処理するWI", state="inbox")
    git_repository.init_repository(notes, initial_branch="main", commit_message="処理するWI")
    judgment = tmp_path / "judgment.yaml"
    judgment.write_text(
        yaml.safe_dump({"選定": [{"WI": name, "レーン": "lane-01"} for name in names[:-1]]}, allow_unicode=True),
        encoding="utf-8",
    )
    initial = tmp_path / "selected.yaml"
    args = ("--work-dir", str(repo))
    scope = tuple(arg for name in names[:-1] for arg in ("--wi", name))
    assert _dispatch(str(judgment), "--generate", "--output", str(initial), *args, *scope) == 0
    assert "対象候補: N=10、上限B=1" in capsys.readouterr().out

    create = ("create", "--integration-worktree", str(repo))
    code, first, stderr = _invoke(capsys, *create, "--selection-file", str(initial), "--lane", "lane-01")
    assert code == 0 and first["display_lane"] == "lane-01", stderr
    code, _, stderr = _invoke(capsys, *create, "--selection-file", str(initial), "--lane", "lane-02")
    assert code == 2 and "上限1の内側に空き番号が無い" in stderr

    added = names[-1]
    _awi(notes, added, "追加のWI", state="inbox")
    git_repository.commit_all(notes, "追加のWI")
    candidate_file = tmp_path / "candidates.jsonl"
    candidates = selection_snapshot(notes, repo).candidate_records()
    candidate_file.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in candidates), encoding="utf-8")
    addition = yaml.safe_dump({"選定": [{"WI": added, "レーン": "lane-02"}]}, allow_unicode=True)
    monkeypatch.setattr(sys, "stdin", io.StringIO(addition))
    merged = tmp_path / "merged.yaml"
    assert _dispatch(str(initial), "--merge", "-", "--candidate-file", str(candidate_file), "--output", str(merged), *args) == 0
    assert "対象候補: N=11、上限B=2" in capsys.readouterr().out
    code, second, stderr = _invoke(capsys, *create, "--selection-file", str(merged), "--lane", "lane-02")
    assert code == 0 and second["display_lane"] == "lane-02", stderr

    integrated = tmp_path / "integrated.yaml"
    assert _dispatch(str(merged), "--mark-integrated", "lane-02", "--output", str(integrated), *args) == 0
    capsys.readouterr()
    reopened = tmp_path / "reopened.yaml"
    assert _dispatch(str(integrated), "--reopen-wi", added, "--output", str(reopened), *args) == 0
    assert "対象候補: N=11、上限B=2" in capsys.readouterr().out
    code, resumed, stderr = _invoke(capsys, *create, "--selection-file", str(reopened), "--lane", "lane-02")
    assert code == 0 and resumed["reused"] and resumed["record_path"] == second["record_path"], stderr
