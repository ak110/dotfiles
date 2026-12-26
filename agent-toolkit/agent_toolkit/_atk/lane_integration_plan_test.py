from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import lane_treatments, plans_checkout
from agent_toolkit._testing import git_repository, wi_entry_files
from agent_toolkit._testing.git_sync_support import reject_pushes
from agent_toolkit._testing.lane_integration_support import _integration_args, _integration_setup
from agent_toolkit._testing.lane_support import _create, _invoke, assign_wis

_NAME = "23-1023_process-wi.md"
_WI = "20261023-000000-001.md"
_OTHER_WI = "20261023-000000-002.md"
_ATK = [sys.executable, "-m", "agent_toolkit.atk"]


def _prepare(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[pathlib.Path, dict[str, Any], pathlib.Path, pathlib.Path]:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo, state="processing")
    assign_wis(record, _WI, _OTHER_WI)
    remote = git_repository.init_bare_repository(tmp_path / "remote", initial_branch="main")
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", origin=str(remote))
    wi_entry_files.write_awi(notes, _OTHER_WI, state="processing", target_repo="github.com/test/repo")
    git_repository.commit_all(notes, "private-notes初期状態")
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    return repo, record, notes, tmp_path / "claude" / "plans"


def _working_plan(root: pathlib.Path, target_repo: str, wi: str = _WI, name: str = _NAME) -> tuple[pathlib.Path, pathlib.Path]:
    root.mkdir(parents=True, exist_ok=True)
    main = root / name
    main.write_text(
        f"---\nlaunch_route: process-wi\ntarget_repo: {target_repo}\nrelated_wis:\n  - {wi}\n---\n\n# 計画\n", encoding="utf-8"
    )
    review = main.with_suffix(".exec-review.tsv")
    review.write_text("first\n", encoding="utf-8")
    main.with_suffix(".created.json").write_text('{"date":"2026-10-23"}', encoding="utf-8")
    return main, review


def _lists(capsys: pytest.CaptureFixture[str], *argv: object) -> None:
    with pytest.raises(SystemExit) as ended:
        atk.main(["wi-processing-lists", *map(str, argv)])
    observed = capsys.readouterr()
    assert ended.value.code == 0, observed.err


def _commit(record: dict[str, Any], wi: str) -> str:
    worktree = pathlib.Path(record["worktree"])
    (worktree / wi).touch()
    return git_repository.commit_all(worktree, f"成果\n\nWI: {wi}")


@pytest.mark.parametrize("change", ["unchanged", "updated", "sync-failed"])
@pytest.mark.cpu_limit(4.0, reason="計画の保存と取り直しを挟み、同じレーンを実Gitで2回取り込む。")
def test_lane_with_saved_plan_integrates_twice(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], change: str
) -> None:
    repo, record, notes, working = _prepare(tmp_path, monkeypatch, capsys)
    source, review = _working_plan(working, record["worktree"])
    if change == "sync-failed":
        git_repository.run_git(notes, "remote", "set-url", "origin", str(tmp_path / "unreachable"))
    _lists(capsys, "commit", source)
    if change == "sync-failed":
        git_repository.run_git(notes, "remote", "set-url", "origin", str(tmp_path / "remote"))
    saved = notes / "plans" / "2026" / "10" / _NAME
    for index, wi in enumerate((_WI, _OTHER_WI)):
        if index and change == "updated":
            _lists(capsys, "checkout", saved)
            review.write_text("second\n", encoding="utf-8")
            _lists(capsys, "commit", source)
        head = _commit(record, wi)
        code, result, stderr = _invoke(capsys, *_integration_args(record, repo, head))
        assert (code, result.get("phase")) == (0, "finalized"), stderr
        assert "計画" not in stderr
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
        adopted = wi_entry_files.entry_path(notes, wi, state="adopted").read_text(encoding="utf-8")
        assert f"{record['base_branch']}へ取り込んだ（{head[:7]}。プッシュはまだ含まない）" in adopted
    assert not source.exists() and not review.exists()
    relative = saved.with_suffix(".exec-review.tsv").relative_to(notes).as_posix()
    expected = "second" if change == "updated" else "first"
    assert git_repository.git_output(notes, "show", f"HEAD:{relative}") == expected


@pytest.mark.parametrize("stage", ["working", "checked-out"])
@pytest.mark.cpu_limit(4.0, reason="更新の前のバージョンが残した形から、保存・取り出し・再保存・取り込みを実Gitで通す。")
def test_lane_started_with_a_list_of_the_previous_version_finishes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stage: str
) -> None:
    repo, record, notes, working = _prepare(tmp_path, monkeypatch, capsys)
    source, review = _working_plan(working, record["worktree"])
    owner = source.with_suffix(".owner.json")
    owner.write_text('{"session_id": "previous", "recorded_at": "2026-10-23T10:23:00+09:00"}\n', encoding="utf-8")
    source.with_name(f"{source.name}.lock").touch()
    (working / ".agent-toolkit-plan-create.lock").touch()
    saved = notes / "plans/2026/10" / _NAME
    if stage == "checked-out":
        # 更新の前のバージョンは、旧形式の付属も取り出し、取得記録へ書いていた。 pyfltr: allow-comment(判断の理由)
        detail = source.with_suffix(".detail.md")
        detail.write_text("# 詳細\n", encoding="utf-8")
        members = (source, review, detail)
        saved.parent.mkdir(parents=True)
        checkout = plans_checkout.checkout_record_root(pathlib.Path(_NAME))
        (checkout / "files").mkdir(parents=True)
        (checkout / "meta.json").write_text(json.dumps({"relative_main": f"2026/10/{_NAME}"}), encoding="utf-8")
        for member in members:
            shutil.copy(member, saved.parent)
            shutil.copy(member, checkout / "files")
        git_repository.commit_all(notes, "以前のバージョンの一覧")
        git_repository.run_git(notes, "push")
    review.write_text("更新の後の指摘\n", encoding="utf-8")

    _lists(capsys, "commit", source)
    assert not source.exists() and not review.exists() and not owner.exists()
    assert not source.with_suffix(".created.json").exists()
    assert plans_checkout.read_checkout_record(pathlib.Path(_NAME)) is None
    _lists(capsys, "checkout", saved)
    review.write_text("再開した後の指摘\n", encoding="utf-8")
    _lists(capsys, "commit", source)
    head = _commit(record, _WI)
    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, head, "--leave", _OTHER_WI))
    assert (code, result.get("phase")) == (0, "finalized"), stderr
    assert saved.with_suffix(".exec-review.tsv").read_text(encoding="utf-8") == "再開した後の指摘\n"
    assert saved.with_suffix(".detail.md").is_file() is (stage == "checked-out"), "旧形式の付属は保存先に残す"


@pytest.mark.parametrize("lane", ["plan", "wi-only"])
@pytest.mark.cpu_limit(5.0, reason="レビューの記録から表の取り直しを経て、同じレーンを実Gitで2回取り込む。")
def test_findings_added_after_save_keep_earlier_findings(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], lane: str
) -> None:
    repo, record, notes, working = _prepare(tmp_path, monkeypatch, capsys)
    if lane == "plan":
        source, table = _working_plan(working, record["worktree"])
        table.unlink()
    else:
        working.mkdir(parents=True)
        table = working / f"wi-{record['initial_head'][:12]}-{pathlib.Path(_WI).stem}.exec-review.tsv"
        source = table

    def add(finding: str) -> tuple[object, str]:
        location, issue = tmp_path / "location", tmp_path / "issue"
        location.write_text(finding, encoding="utf-8")
        issue.write_text(finding, encoding="utf-8")
        argv = ["review-table", "add", str(table), "--round=1", "--track=exec-review"]
        with pytest.raises(SystemExit) as ended:
            atk.main([*argv, f"--location-file={location}", f"--issue-file={issue}"])
        return ended.value.code, capsys.readouterr().err

    for index, wi in enumerate((_WI, _OTHER_WI)):
        finding = ("初回の指摘", "二回目の指摘")[index]
        code, stderr = add(finding)
        if index:
            [saved] = notes.glob(f"plans/*/*/{source.name}")
            assert code == 1 and f"atk wi-processing-lists checkout {saved}" in stderr
            assert not table.exists()
            _lists(capsys, "checkout", saved)
            code, stderr = add(finding)
        assert code == 0, stderr
        if lane == "plan":
            _lists(capsys, "commit", source)
        head = _commit(record, wi)
        code, result, stderr = _invoke(capsys, *_integration_args(record, repo, head))
        assert (code, result.get("phase")) == (0, "finalized"), stderr
    assert not table.exists()
    [saved] = notes.glob(f"plans/*/*/{table.name}")
    content = git_repository.git_output(notes, "show", f"HEAD:{saved.relative_to(notes).as_posix()}")
    assert "初回の指摘" in content and "二回目の指摘" in content


@pytest.mark.parametrize("phase", ["verified", "git-integrated"])
@pytest.mark.cpu_limit(3.0, reason="旧バージョンが途中まで進めた取り込みの記録を、実Gitで最後まで進める。")
def test_integration_started_by_old_version_finishes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], phase: str
) -> None:
    repo, record, notes, working = _prepare(tmp_path, monkeypatch, capsys)
    source, _ = _working_plan(working, record["worktree"])
    base = git_repository.git_output(repo, "rev-parse", "HEAD")
    head = _commit(record, _WI)
    save = [*_ATK, "wi-processing-lists", "commit", str(source)]
    note = tmp_path / "note.md"
    note.write_text("{{integrated_head_short}}で取り込んだ", encoding="utf-8")
    gone = str(tmp_path / "generation-old" / "scripts" / "atk")
    adopt = [gone, "wi", "adopt", _WI, "--target-repo", str(repo), "--note-file", f"{{{{expand-file:{note}}}}}"]
    manifest = {
        "plans": [{"name": _NAME, "commands": [save]}],
        "wis": [{"name": _WI, "commands": [adopt]}, {"name": _OTHER_WI, "commands": []}],
        "processed_wis": [_WI],
    }
    identity = {
        "reviewed_head": head,
        "target": str(repo),
        "branch": "main",
        "manifest": manifest,
        "no_merge": False,
    }
    key = f"plans:{_NAME}:0"
    state = {
        "input_digest": "旧い照合値",
        "input": identity,
        "phase": phase,
        "completed": ["verification-skipped"],
        **{"old_head": head, "new_head": head, "target_head": base, "verified_base": base, "new_base": base},
    }
    if phase == "git-integrated":
        git_repository.run_git(repo, "merge", "--ff-only", head)
        state["integrated_head"] = head
        state["results"] = {key: {"child_exit_code": 3, "wrapper_exit_code": 3}}
        state["plan_saves"] = {key: {"argv": save, "evidence": str(tmp_path / "missing.json")}}
    path = pathlib.Path(record["record_path"])
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "integration": state}), encoding="utf-8")

    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, head))

    assert (code, result.get("phase")) == (0, "finalized"), stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
    assert f"{head[:7]}で取り込んだ" in wi_entry_files.entry_path(notes, _WI, state="adopted").read_text(encoding="utf-8")
    assert json.loads(path.read_text(encoding="utf-8"))["treatments"] == {_WI: "adopt"}
    assert source.is_file()


@pytest.mark.cpu_limit(3.0, reason="ローカルベアリモートにWIを送る実取り込みを確かめる。")
def test_lane_integrate_finalizes_after_one_temporary_wi_push_rejection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo, state="processing")
    remote = git_repository.init_bare_repository(tmp_path / "remote", initial_branch="main")
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", origin=str(remote))
    item = wi_entry_files.entry_path(notes, _WI, state="processing").relative_to(notes).as_posix()
    base = git_repository.commit_all(notes, "private-notes初期状態")
    git_repository.run_git(notes, "push", "-u", "origin", "main")
    rejections = reject_pushes(remote, "incorrect old value provided", only_if=(item, "state: adopted"))
    injection = tmp_path / "injection"
    injection.mkdir()
    waits = injection / "waits"
    (injection / "sitecustomize.py").write_text(
        "import types\n"
        "from agent_toolkit._atk import git_sync\n"
        "def _record(seconds):\n"
        f"    with open({str(waits)!r}, 'a', encoding='ascii') as file:\n"
        "        file.write(f'{seconds}\\n')\n"
        "git_sync.time = types.SimpleNamespace(sleep=_record)\n",
        encoding="utf-8",
    )
    python_path = os.environ.get("PYTHONPATH")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, [str(injection), python_path])))
    worktree = pathlib.Path(record["worktree"])
    (worktree / "change").touch()
    head = git_repository.commit_all(worktree, f"レーンの成果\n\nWI: {_WI}")
    prefix = [sys.executable, "-m", "agent_toolkit.atk", "wi"]
    adopt = [*prefix, "adopt", _WI, "--target-repo", str(repo), "--note=検収"]
    monkeypatch.setattr(lane_treatments, "commands", lambda *_args: [adopt, [*prefix, "commit"]])
    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, head))

    assert (code, result.get("phase")) == (0, "finalized"), (stderr, result)
    assert rejections.read_text(encoding="utf-8").split() == ["rejected", "accepted"]
    assert waits.read_text(encoding="ascii").split() == ["2.0"]
    assert "state: adopted" in git_repository.git_output(remote, "show", f"refs/heads/main:{item}")
    assert git_repository.git_output(remote, "rev-list", "--count", f"{base}..refs/heads/main") == "1"
