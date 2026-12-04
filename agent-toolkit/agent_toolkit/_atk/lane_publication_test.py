import json
import pathlib
import sys

import pytest

from agent_toolkit._atk import lane, lane_publication, trial_worktree
from agent_toolkit._atk.managed_temp import paths
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import _invoke


@pytest.mark.parametrize("mode", ("ready", "full", "advanced", "during_verification", "failed"))
def test_publication_is_independent_of_lane_selection(tmp_path, capsys, monkeypatch, mode):
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    code = "raise SystemExit(7)" if mode == "failed" else "print('publication prepared')"
    (repo / "pyproject.toml").write_text(
        "[tool.agent-toolkit.lane-integration]\nverification = " + json.dumps([sys.executable, "-c", code]) + "\n",
        encoding="utf-8",
    )
    base = git_repository.commit_all(repo, "検証の設定")
    occupied = None
    if mode == "full":
        monkeypatch.setenv(lane.SESSION_ENV, "publication-full")
        selected = tmp_path / "selection.yaml"
        selected.write_text(
            "レーン上限の候補数: 1\nレーン順序:\n  - レーン: lane-01\n"
            "選定:\n  - WI: 20261203-100634-001.md\n    レーン: lane-01\n    統合状態: 未統合\n    鮮度: {}\n",
            encoding="utf-8",
        )
        create = ("create", "--integration-worktree", str(repo), "--selection-file", str(selected), "--lane")
        rc, record, stderr = _invoke(capsys, *create, "lane-01")
        assert rc == 0, stderr
        record_path = pathlib.Path(record["record_path"])
        occupied = record_path, record_path.read_bytes(), pathlib.Path(record["worktree"])
        rc, _, stderr = _invoke(capsys, *create, "lane-20261203-101126-001")
        assert rc == 2 and "上限1の内側に空き番号が無い" in stderr
    path = paths.temp_root() / "publication-candidate"
    trial = trial_worktree.create(repo, path, base=base, branch=True, hold=True)
    (path / "generated-version").write_text("1.0\n", encoding="utf-8")
    reviewed = git_repository.commit_all(path, "採番")
    if mode == "advanced":
        (repo / "other").write_text("他レーンの成果\n", encoding="utf-8")
        expected = git_repository.commit_all(repo, "別の統合")
    else:
        expected = reviewed if mode in {"ready", "full"} else base
    original = lane_publication.run_command.execute
    if mode == "during_verification":

        def verify(*args, **kwargs):
            nonlocal expected
            (repo / "other").write_text("検証中に届いた別レーンの成果\n", encoding="utf-8")
            expected = git_repository.commit_all(repo, "並行する統合")
            return original(*args, **kwargs)

        monkeypatch.setattr(lane_publication.run_command, "execute", verify)
    args = (
        "integrate-publication",
        "--trial-id",
        trial.id,
        "--target-worktree",
        str(repo),
        "--reviewed-head",
        reviewed,
    )
    rc, result, stderr = _invoke(capsys, *args)
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == expected
    if mode in {"ready", "full"}:
        assert rc == 0 and result["integrated_head"] == reviewed and len(result["verification_records"]) == 1, stderr
        rc, result, stderr = _invoke(capsys, *args)
        assert rc == 0 and result["already_integrated"], stderr
    elif mode in {"advanced", "during_verification"}:
        assert rc == 1 and result["target_advanced"] == {"expected": base, "actual": expected}, stderr
    else:
        assert rc == 2 and "必須検証が終了7" in stderr
        assert git_repository.git_output(path, "rev-parse", "HEAD") == reviewed
        rc, _, stderr = _invoke(capsys, *args)
        assert rc == 2 and "必須検証が終了7" in stderr
    assert trial_worktree.finish(trial.id, expected_path=path, consumed=True, discard=True).removed
    assert not path.exists()
    assert f"atk-trial/{trial.id}" not in git_repository.git_output(repo, "branch", "--list")
    if occupied is not None:
        record_path, saved, lane_path = occupied
        assert record_path.read_bytes() == saved
        assert lane_path.is_dir()
    if mode in {"advanced", "during_verification"}:
        if mode == "during_verification":
            monkeypatch.setattr(lane_publication.run_command, "execute", original)
        replacement = trial_worktree.create(repo, path, base=expected, branch=True, hold=True)
        (path / "generated-version").write_text("1.0\n", encoding="utf-8")
        replacement_head = git_repository.commit_all(path, "新しい基点から採番")
        rc, result, stderr = _invoke(
            capsys,
            "integrate-publication",
            "--trial-id",
            replacement.id,
            "--target-worktree",
            str(repo),
            "--reviewed-head",
            replacement_head,
        )
        assert rc == 0 and result["integrated_head"] == replacement_head, stderr
        assert trial_worktree.finish(replacement.id, expected_path=path, consumed=True, discard=True).removed
