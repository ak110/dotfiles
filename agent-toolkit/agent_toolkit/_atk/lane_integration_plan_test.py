"""計画の保存と切り離したレーンの統合を、実際のGitリポジトリで通して確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import os
import pathlib
import sys
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import lane_integration_input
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
    """2件のWIを割り当てたレーン、private-notes、計画の作業先を用意する。  pyfltr: allow-comment"""
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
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


def _transition(repo: pathlib.Path, operation: str, wi: str, *options: str) -> list[str]:
    return [*_ATK, "wi", operation, wi, "--target-repo", str(repo), "--note=検収", *options]


def _commit(record: dict[str, Any], wi: str) -> str:
    worktree = pathlib.Path(record["worktree"])
    (worktree / wi).touch()
    return git_repository.commit_all(worktree, f"成果\n\nWI: {wi}")


def _write(tmp_path: pathlib.Path, commands: dict[str, list[list[str]]], processed: list[str], **extra: Any) -> pathlib.Path:
    manifest = tmp_path / "integration.json"
    rows = [{"name": wi, "commands": commands.get(wi, [])} for wi in (_WI, _OTHER_WI)]
    manifest.write_text(json.dumps({"wis": rows, "processed_wis": processed, **extra}), encoding="utf-8")
    return manifest


@pytest.mark.parametrize("change", ["unchanged", "updated", "sync-failed"])
@pytest.mark.cpu_limit(4.0, reason="計画の保存と取り直しを挟み、同じレーンを実Gitで2回統合する。")
def test_lane_with_saved_plan_integrates_twice(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], change: str
) -> None:
    repo, record, notes, working = _prepare(tmp_path, monkeypatch, capsys)
    source, review = _working_plan(working, record["worktree"])
    if change == "sync-failed":
        git_repository.run_git(notes, "remote", "set-url", "origin", str(tmp_path / "unreachable"))
    _lists(capsys, "commit", source)
    if change == "sync-failed":
        # 統合先の公開担当の判定は同期を要するため、保存の直後の失敗だけを再現する。  # pyfltr: allow-comment
        git_repository.run_git(notes, "remote", "set-url", "origin", str(tmp_path / "remote"))
    saved = notes / "plans" / "2026" / "10" / _NAME
    for index, wi in enumerate((_WI, _OTHER_WI)):
        if index and change == "updated":
            _lists(capsys, "checkout", saved)
            review.write_text("second\n", encoding="utf-8")
            _lists(capsys, "commit", source)
        head = _commit(record, wi)
        manifest = _write(tmp_path, {wi: [_transition(repo, "adopt", wi)]}, [wi])
        code, result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))
        assert (code, result.get("phase")) == (0, "finalized"), stderr
        assert "計画" not in stderr
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
        assert wi_entry_files.entry_path(notes, wi, state="adopted").is_file()
    assert not source.exists() and not review.exists()
    relative = saved.with_suffix(".exec-review.tsv").relative_to(notes).as_posix()
    expected = "second" if change == "updated" else "first"
    assert git_repository.git_output(notes, "show", f"HEAD:{relative}") == expected


@pytest.mark.parametrize("lane", ["plan", "wi-only"])
@pytest.mark.cpu_limit(5.0, reason="レビューの記録から表の取り直しを経て、同じレーンを実Gitで2回統合する。")
def test_findings_added_after_save_keep_earlier_findings(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], lane: str
) -> None:
    """保存した後の指摘の記録は、空の表を作らずに取り直しを案内し、前回の指摘を失わせない。  pyfltr: allow-comment"""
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
        manifest = _write(tmp_path, {wi: [_transition(repo, "adopt", wi)]}, [wi])
        code, result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))
        assert (code, result.get("phase")) == (0, "finalized"), stderr
    assert not table.exists()
    [saved] = notes.glob(f"plans/*/*/{table.name}")
    content = git_repository.git_output(notes, "show", f"HEAD:{saved.relative_to(notes).as_posix()}")
    assert "初回の指摘" in content and "二回目の指摘" in content


@pytest.mark.cpu_limit(3.0, reason="未保存の計画を残した統合を、事前の検査と本実行の両方で通す。")
def test_unsaved_plan_is_reported_without_stopping(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, _notes, working = _prepare(tmp_path, monkeypatch, capsys)
    source, review = _working_plan(working, record["worktree"])
    unrelated, _ = _working_plan(working, record["worktree"], "20261023-000000-009.md", "23-1024_other.md")
    unreadable = working / "23-1025_unreadable.md"
    unreadable.write_bytes(b"\xff")
    before = source.read_bytes(), review.read_bytes()
    head = _commit(record, _WI)
    args = _integration_args(record, repo, _write(tmp_path, {_WI: [_transition(repo, "adopt", _WI)]}, [_WI]), head)
    before_review = [value for value in args if value not in {"--reviewed-head", head}]
    code, _, stderr = _invoke(capsys, *before_review, "--check-only")
    assert code == 0 and "計画が保存されずに残っている" not in stderr, "レビューの前は保存を求めない"
    for options in (("--check-only",), ()):
        code, result, stderr = _invoke(capsys, *args, *options)
        assert code == 0, stderr
        [line] = [line for line in stderr.splitlines() if "計画が保存されずに残っている" in line]
        assert str(source) in line and unrelated.name not in line and unreadable.name not in line
        assert "atk wi-processing-lists commit" in stderr
    assert result["phase"] == "finalized"
    assert (source.read_bytes(), review.read_bytes()) == before


def test_new_input_with_plans_is_rejected_before_git(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, notes, working = _prepare(tmp_path, monkeypatch, capsys)
    source, _ = _working_plan(working, record["worktree"])
    head = _commit(record, _WI)
    plans = [{"name": _NAME, "commands": [[*_ATK, "wi-processing-lists", "commit", str(source)]]}]
    manifest = _write(tmp_path, {}, [], plans=plans)
    path = pathlib.Path(record["record_path"])
    before = path.read_bytes(), git_repository.git_output(repo, "rev-parse", "HEAD")
    notes_head = git_repository.git_output(notes, "rev-parse", "HEAD")
    for options in (("--check-only",), ()):
        code, _, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head), *options)
        assert code == 2 and f"plansの計画（{_NAME}）を受け付けない" in stderr
        assert "atk wi-processing-lists commit <作業用の計画の絶対パス>" in stderr
    assert (path.read_bytes(), git_repository.git_output(repo, "rev-parse", "HEAD")) == before
    assert git_repository.git_output(notes, "rev-parse", "HEAD") == notes_head and source.is_file()


@pytest.mark.parametrize("phase", ["verified", "git-integrated"])
@pytest.mark.parametrize("form", ["same", "omitted", "without-plans"])
@pytest.mark.cpu_limit(3.0, reason="旧い版が途中まで進めた統合の記録を、実Gitで最後まで進める。")
def test_integration_started_by_old_version_finishes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], phase: str, form: str
) -> None:
    """計画の保存で止まった旧い記録を、同じ入力・入力の省略・計画を外した入力のどれでも終えられる。  pyfltr: allow-comment"""
    repo, record, notes, working = _prepare(tmp_path, monkeypatch, capsys)
    source, _ = _working_plan(working, record["worktree"])
    base = git_repository.git_output(repo, "rev-parse", "HEAD")
    head = _commit(record, _WI)
    save = [*_ATK, "wi-processing-lists", "commit", str(source)]
    adopt = {_WI: [_transition(repo, "adopt", _WI)]}
    manifest = _write(tmp_path, adopt, [_WI], plans=[{"name": _NAME, "commands": [save]}])
    identity = {
        "reviewed_head": head,
        "target": str(repo),
        "branch": "main",
        "manifest": json.loads(manifest.read_text(encoding="utf-8")),
        "no_merge": False,
    }
    key = f"plans:{_NAME}:0"
    state = {
        "input_digest": lane_integration_input.integration_input_digest(identity),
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

    args = list(_integration_args(record, repo, manifest, head))
    if form == "omitted":
        del args[args.index("--manifest") :]
    if form == "without-plans":
        _write(tmp_path, adopt, [_WI])
        code, _, stderr = _invoke(capsys, *args)
        option = "--amend-finalization" if phase == "git-integrated" else "--restart-review"
        assert code == 2 and option in stderr
        args.append(option)
    code, result, stderr = _invoke(capsys, *args)

    assert (code, result.get("phase")) == (0, "finalized"), stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
    assert wi_entry_files.entry_path(notes, _WI, state="adopted").is_file()
    assert source.is_file() and str(source) in stderr


@pytest.mark.parametrize("case", ["adopt", "reject", "changed", "old-receipt"])
@pytest.mark.cpu_limit(4.0, reason="同じレーンの2回目の統合で、前回の採否を実行し直さないことを実Gitで確かめる。")
def test_next_integration_reuses_only_proven_transition(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    repo, record, notes, _working = _prepare(tmp_path, monkeypatch, capsys)
    operation, state = ("reject", "rejected") if case == "reject" else ("adopt", "adopted")
    head = _commit(record, _WI)
    first = _transition(repo, operation, _WI, f"--commit={head}")
    code, _, stderr = _invoke(capsys, *_integration_args(record, repo, _write(tmp_path, {_WI: [first]}, [_WI]), head))
    assert code == 0, stderr
    path = pathlib.Path(record["record_path"])
    if case == "old-receipt":
        stored = json.loads(path.read_text(encoding="utf-8"))
        for result in stored["integration"]["results"].values():
            result.pop("wi_transition", None)
        path.write_text(json.dumps(stored), encoding="utf-8")
    repeated = _transition(repo, "reject", _WI) if case == "changed" else [*first, "--note=前回とは異なる理由"]
    second = _commit(record, _OTHER_WI)
    commands = {_WI: [repeated], _OTHER_WI: [_transition(repo, "adopt", _OTHER_WI)]}
    args = _integration_args(record, repo, _write(tmp_path, commands, [_OTHER_WI]), second)
    notes_head = git_repository.git_output(notes, "rev-parse", "HEAD")
    before = path.read_bytes()
    for options in (("--check-only",), ()):
        code, result, stderr = _invoke(capsys, *args, *options)
        if case == "changed":
            assert code == 2 and "前回の採否と異なる" in stderr
            assert path.read_bytes() == before and git_repository.git_output(repo, "rev-parse", "HEAD") == head
        else:
            assert code == 0, stderr
    if case == "changed":
        assert git_repository.git_output(notes, "rev-parse", "HEAD") == notes_head
        return
    assert result["phase"] == "finalized" and git_repository.git_output(repo, "rev-parse", "HEAD") == second
    assert git_repository.git_output(notes, "rev-list", "--count", f"{notes_head}..HEAD") == "1"
    assert wi_entry_files.entry_path(notes, _WI, state=state).is_file()


@pytest.mark.cpu_limit(3.0, reason="ローカルbare remoteにWIを送る実統合を確かめる。")
def test_lane_integrate_finalizes_after_one_temporary_wi_push_rejection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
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
    prefix = [sys.executable, "-m", "agent_toolkit.atk"]
    manifest = tmp_path / "integration.json"
    manifest.write_text(
        json.dumps(
            {
                "plans": [],
                "wis": [
                    {
                        "name": _WI,
                        # 採否は手元へ保存し、続くwi commitが送る。その送信が一時的な拒否から送り直す。  pyfltr: allow-comment
                        "commands": [
                            [*prefix, "wi", "adopt", _WI, "--target-repo", str(repo), "--note=検収"],
                            [*prefix, "wi", "commit"],
                        ],
                    }
                ],
                "verification": [],
            }
        ),
        encoding="utf-8",
    )

    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, manifest, head))

    assert (code, result.get("phase")) == (0, "finalized"), (stderr, result)
    assert rejections.read_text(encoding="utf-8").split() == ["rejected", "accepted"]
    assert waits.read_text(encoding="ascii").split() == ["2.0"]
    assert "state: adopted" in git_repository.git_output(remote, "show", f"refs/heads/main:{item}")
    assert git_repository.git_output(remote, "rev-list", "--count", f"{base}..refs/heads/main") == "1"
