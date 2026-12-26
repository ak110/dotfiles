from __future__ import annotations

import json
import pathlib
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from agent_toolkit._atk import (
    lane,
    lane_integration_input,
    lane_records,
    worktree_usage,
)
from agent_toolkit._testing import git_repository, legacy_registry, wi_entry_files
from agent_toolkit._testing.lane_integration_support import (
    _integration_args,
    _integration_setup,
    _merged_integration,
    _verify_with,
)
from agent_toolkit._testing.lane_support import _create, _create_args, _invoke, assign_wis, hold_leases, lane_wi

pytestmark = pytest.mark.usefixtures("own_process_tree")


@pytest.mark.usefixtures("leaf_git_commands")
def test_integration_and_reuse_protect_dirty_submodules(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    submodule = git_repository.init_repository(tmp_path / "module", files={"tracked": "基準\n"}, commit_message="基準")
    git_repository.run_git(repo, "-c", "protocol.file.allow=always", "submodule", "add", str(submodule), "sub")
    base = git_repository.commit_all(repo, "サブモジュールを登録")
    git_repository.run_git(worktree, "merge", "--ff-only", base)
    git_repository.run_git(worktree, "-c", "protocol.file.allow=always", "submodule", "update", "--init")
    git_repository.run_git(repo, "config", "diff.ignoreSubmodules", "all")
    (worktree / "feature").write_text("成果\n", encoding="utf-8")
    head = git_repository.commit_all(worktree, "取り込む成果")
    old_start = record["lane_started_at"]
    integrate_args = _integration_args(record, repo, head)

    lane_change = worktree / "sub" / "tracked"
    target_change = repo / "sub" / "untracked"
    for tree, change in ((worktree, lane_change), (repo, target_change)):
        change.write_text("未保存\n", encoding="utf-8")
        code, _result, stderr = _invoke(capsys, *integrate_args)
        assert code == 2 and f"取り込み作業ツリーに未コミットまたは未追跡の変更がある: {tree}" in stderr
        assert change.read_text(encoding="utf-8") == "未保存\n"
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == base
        assert git_repository.git_output(worktree, "rev-parse", "HEAD") == head
        if change == lane_change:
            change.write_text("基準\n", encoding="utf-8")
        else:
            change.unlink()

    code, integrated, stderr = _invoke(capsys, *integrate_args)
    assert code == 0 and integrated["phase"] == "finalized" and integrated["integrated_head"] == head, stderr
    lane_change.write_text("再開前の未保存\n", encoding="utf-8")
    create_args = _create_args(repo, "lane-01", lane_wi(), "20261023-000000-002.md")
    code, _result, stderr = _invoke(capsys, *create_args)
    assert code == 2 and "未コミット変更" in stderr
    (repo / "other-lane").write_text("次の取り込み基点\n", encoding="utf-8")
    advanced = git_repository.commit_all(repo, "取り込み基点を進める")
    code, _result, stderr = _invoke(capsys, *create_args)
    assert code == 2 and "未コミット変更" in stderr
    assert lane_change.read_text(encoding="utf-8") == "再開前の未保存\n"
    assert git_repository.git_output(worktree, "rev-parse", "HEAD") == head
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == advanced

    lane_change.write_text("基準\n", encoding="utf-8")
    code, reused, stderr = _invoke(capsys, *create_args)
    assert code == 0 and reused["reused"] and reused["worktree"] == str(worktree), stderr
    assert git_repository.git_output(worktree, "rev-parse", "HEAD") == advanced
    assert lane_change.read_text(encoding="utf-8") == "基準\n"

    assert reused["integration"]["phase"] == "finalized"
    assert reused["lane_started_at"] == old_start


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize("scenario", ["clean", "dirty", "restart"])
def test_integration_distinguishes_own_gitlink_update_from_child_edit(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    scenario: str,
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    name = "sub module"
    source = git_repository.init_repository(tmp_path / "module", files={"tracked": "基準\n"}, commit_message="基準")
    original = git_repository.git_output(source, "rev-parse", "HEAD")
    git_repository.run_git(repo, "-c", "protocol.file.allow=always", "submodule", "add", str(source), name)
    base = git_repository.commit_all(repo, "サブモジュールを登録")
    git_repository.run_git(worktree, "merge", "--ff-only", base)
    git_repository.run_git(worktree, "-c", "protocol.file.allow=always", "submodule", "update", "--init")
    git_repository.run_git(repo, "config", "diff.ignoreSubmodules", "all")
    (worktree / "feature").write_text("成果", encoding="utf-8")
    head = git_repository.commit_all(worktree, "レーンの成果")
    (source / "tracked").write_text("次のバージョン\n", encoding="utf-8")
    updated = git_repository.commit_all(source, "子の次のバージョン")
    git_repository.run_git(repo / name, "fetch", "origin")
    git_repository.run_git(repo / name, "checkout", "--detach", updated)
    target = git_repository.commit_all(repo, "統合先で子を更新")
    script = "from pathlib import Path; assert Path('feature').read_text(encoding='utf-8') == '成果'"
    if scenario == "dirty":
        script += f"; Path({name!r}, 'tracked').write_text('未保存', encoding='utf-8')"
    if scenario == "restart":
        counter = tmp_path / "validation-attempt"
        script += (
            f"; counter = Path({str(counter)!r}); n = int(counter.read_text()) if counter.exists() else 0;"
            " counter.write_text(str(n + 1)); raise SystemExit(42 if n < 2 else 0)"
        )
    assert all(
        not git_repository.git_output(tree, "status", "--porcelain=v1", "--ignore-submodules=none") for tree in (worktree, repo)
    )
    args = _integration_args(record, repo, head, *_verify_with([sys.executable, "-c", script]))
    code, result, stderr = _invoke(capsys, *args)

    assert git_repository.git_output(worktree / name, "rev-parse", "HEAD") == original
    assert git_repository.git_output(repo / name, "rev-parse", "HEAD") == updated
    if scenario == "dirty":
        assert code == 2 and "取り込み作業ツリーに未コミットまたは未追跡の変更がある" in stderr
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == target
        assert (worktree / name / "tracked").read_text(encoding="utf-8") == "未保存"
    else:
        if scenario == "restart":
            assert code == 2 and "終了42" in stderr
            current = git_repository.git_output(worktree, "rev-parse", "HEAD")
            assert result["phase"] == "verified" and result["old_head"] == head and result["new_head"] == current
            assert result["failed_step"] == "verification-0" and result["completed"] == []
            assert result["record_path"] == record["record_path"] and result["error"] in stderr
            assert result["results"]["verification-0"]["child_exit_code"] == 42
            assert "execution_conditions" not in json.dumps(result)
            args = _integration_args(record, repo, current, *_verify_with([sys.executable, "-c", script]))

            git_repository.run_git(worktree / name, "commit", "--allow-empty", "-m", "別の子HEAD")
            alternate = git_repository.git_output(worktree / name, "rev-parse", "HEAD")
            git_repository.run_git(worktree, "add", "--", name)
            code, _result, stderr = _invoke(capsys, *args)
            assert code == 2 and "未コミットまたは未追跡の変更" in stderr
            git_repository.run_git(worktree, "-c", "submodule.recurse=false", "restore", "--staged", "--", name)
            code, _result, stderr = _invoke(capsys, *args)
            assert code == 2 and "終了42" in stderr
            assert git_repository.git_output(repo, "rev-parse", "HEAD") == target
            code, result, stderr = _invoke(capsys, *args)
            assert git_repository.git_output(worktree / name, "rev-parse", "HEAD") == alternate
            args = _integration_args(record, repo, current, *_verify_with([sys.executable, "-c", script]))
        assert code == 0 and result["phase"] == "finalized" and "verification-0" in result["completed"], stderr
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == result["integrated_head"]
        assert (repo / "feature").read_text(encoding="utf-8") == "成果"
        code, resumed, stderr = _invoke(capsys, *args)
        assert code == 0 and resumed["phase"] == "finalized", stderr


@pytest.mark.parametrize("condition", ["dirty", "review-head", "foreign-owner", "active-session"])
@pytest.mark.cpu_limit(1.5, reason="実Gitの成果と所有登録で、拒否後のHEADと資源保持を確かめる4阻止条件。所有CPU最大0.533秒。")
def test_integrate_rejects_unreviewed_or_unowned_work(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], condition: str
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    old_head = git_repository.git_output(worktree, "rev-parse", "HEAD")
    git_repository.commit_all(worktree, "成果")
    head = git_repository.git_output(worktree, "rev-parse", "HEAD")
    if condition == "dirty":
        (worktree / "unfinished").touch()
    elif condition == "review-head":
        head = old_head
    elif condition == "foreign-owner":
        hold_leases(monkeypatch, {"20261023-000000-001.md": "foreign"})
    else:
        legacy_registry.publish("child", state=legacy_registry.PublicationState.PENDING_RUNNING, cwd=str(worktree))
    code, _result, _stderr = _invoke(capsys, *_integration_args(record, repo, head))
    assert code == 2
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == old_head
    assert worktree.exists() and pathlib.Path(record["record_path"]).exists()


@pytest.mark.cpu_limit(
    3.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大1.419秒。"
)
def test_integrate_additional_wi_uses_current_review_and_collection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree, notes = pathlib.Path(record["worktree"]), tmp_path / "notes"
    wis = ["20261023-000000-001.md", "20261023-000000-002.md"]
    for index, wi in enumerate(wis):
        if index:
            assign_wis(record, *wis)
            finished = wi_entry_files.entry_path(notes, wis[0], state="adopted").read_bytes()
            wi_entry_files.entry_path(notes, wi, state="adopted").write_bytes(finished)
        (worktree / f"feature-{index}").write_text("成果", encoding="utf-8")
        head = git_repository.commit_all(worktree, "成果")
        code, result, stderr = _invoke(capsys, *_integration_args(record, repo, head))
        assert code == 0 and result["phase"] == "finalized", stderr
        assert [row["name"] for row in result["input"]["wis"]] == wis[: index + 1]
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == head
    assert (repo / "feature-0").exists() and (repo / "feature-1").exists()


@pytest.mark.cpu_limit(
    2.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大0.874秒。"
)
def test_integrate_refreshes_publication_before_rewriting(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    remote = git_repository.init_bare_repository(tmp_path / "origin.git")
    git_repository.run_git(repo, "remote", "add", "publication", str(remote))
    worktree = pathlib.Path(record["worktree"])
    (worktree / "published").write_text("公開済み", encoding="utf-8")
    head = git_repository.commit_all(worktree, "公開済み")
    git_repository.run_git(worktree, "push", "publication", record["branch"])
    git_repository.run_git(repo, "update-ref", "-d", f"refs/remotes/publication/{record['branch']}")
    (repo / "upstream").write_text("先行取り込み", encoding="utf-8")
    before = git_repository.commit_all(repo, "先行取り込み")
    code, _result, stderr = _invoke(
        capsys, *_integration_args(record, repo, head, *_verify_with([sys.executable, "-c", "pass"]))
    )
    assert code == 0, stderr
    git_repository.run_git(repo, "merge-base", "--is-ancestor", head, "HEAD")
    git_repository.run_git(repo, "merge-base", "--is-ancestor", before, "HEAD")


@pytest.mark.cpu_limit(
    3.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大1.459秒。"
)
def test_integrate_restarts_after_reviewed_correction(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record, _original = _merged_integration(tmp_path, monkeypatch, capsys, failed=True)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "feature").write_text("是正済み", encoding="utf-8")
    reviewed = git_repository.commit_all(worktree, "是正")
    args = _integration_args(record, repo, reviewed, *_verify_with([sys.executable, "-c", "pass"]))
    code, result, stderr = _invoke(capsys, *args)
    assert code == 0 and result["phase"] == "finalized", stderr
    stored = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    assert stored["previous_integration"]["phase"] == "verified"
    assert "verification-0" in result["completed"]
    assert (repo / "feature").read_text(encoding="utf-8") == "是正済み"


@pytest.mark.cpu_limit(
    2.0, reason="実Gitの隔離した資源・履歴・保存状態の遷移を検収する最小の状態列。所有スレッド合計CPUのLinux観測最大0.891秒。"
)
def test_integrate_uses_reviewed_oid_when_branch_advances_before_merge(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "reviewed").write_text("受理済み", encoding="utf-8")
    head = git_repository.commit_all(worktree, "レビュー済み")
    real_run = lane.git_command.run

    def advancing_run(argv: list[str], cwd: pathlib.Path | None = None, *extra: Any, **kwargs: Any) -> Any:
        if argv[:1] == ["merge"] and cwd == repo:
            (worktree / "unreviewed").write_text("追加の未レビュー成果", encoding="utf-8")
            git_repository.commit_all(worktree, "未レビュー")
        return real_run(argv, cwd, *extra, **kwargs)

    monkeypatch.setattr(lane.git_command, "run", advancing_run)
    code, result, stderr = _invoke(capsys, *_integration_args(record, repo, head))
    assert code == 0 and result["integrated_head"] == head, stderr
    assert not (repo / "unreviewed").exists()
    assert (worktree / "unreviewed").exists()


@pytest.mark.cpu_limit(2.0, reason="実Gitのレーンを作り、判定の後の先端の変化で断る。")
def test_nothing_is_settled_when_a_commit_is_added_after_the_judgment(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo, state="processing")
    worktree = pathlib.Path(record["worktree"])
    wi = wi_entry_files.entry_path(tmp_path / "notes", lane_wi(), state="processing")
    before = wi.read_bytes(), pathlib.Path(record["record_path"]).read_bytes()
    find_writers = worktree_usage.unowned_writers
    added: list[str] = []

    def commit_then_find(*args: Any) -> Any:
        if not added:
            added.append(git_repository.commit_all(worktree, "別の担当の成果"))
        return find_writers(*args)

    monkeypatch.setattr(worktree_usage, "unowned_writers", commit_then_find)
    options = ("--reject", f"{lane_wi()}=対象の機能がなくなった")
    code, _, stderr = _invoke(capsys, *_integration_args(record, repo, record["initial_head"], *options))

    assert code == 2 and f"{record['initial_head']}から{added[0]}へ変わった" in stderr, stderr
    assert (wi.read_bytes(), pathlib.Path(record["record_path"]).read_bytes()) == before


@pytest.mark.cpu_limit(2.0, reason="実Gitのレーンを作り、検証の間の先端の変化で断る。")
def test_nothing_is_settled_when_a_commit_is_added_during_the_verification(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo, state="processing")
    worktree = pathlib.Path(record["worktree"])
    wi = wi_entry_files.entry_path(tmp_path / "notes", lane_wi(), state="processing")
    before = wi.read_bytes()
    options = ("--reject", f"{lane_wi()}=対象の機能がなくなった")
    commit = _verify_with(["git", "-C", str(worktree), "commit", "--quiet", "--allow-empty", "-m", "別の担当の成果"])
    code, _, stderr = _invoke(capsys, *_integration_args(record, repo, record["initial_head"], *options, *commit))

    added = git_repository.git_output(worktree, "rev-parse", "HEAD")
    assert code == 2 and f"{record['initial_head']}から{added}へ変わった" in stderr, stderr
    assert wi.read_bytes() == before


@pytest.mark.parametrize("target_case", ["original", "linked", "not-checked-out"])
def test_submit_finds_the_target_worktree_from_the_record(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], target_case: str
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "feature.txt").write_text("成果", encoding="utf-8")
    head = git_repository.commit_all(worktree, "成果")
    arguments = _integration_args(record, repo, head)
    branch = record["base_branch"]
    target = repo
    original = git_repository.git_output(repo, "rev-parse", "HEAD")
    if target_case != "original":
        git_repository.run_git(repo, "switch", "-c", "other")
        if target_case != "not-checked-out":
            target = tmp_path / "integration-target"
            git_repository.run_git(repo, "worktree", "add", str(target), branch)
    code, integrated, stderr = _invoke(capsys, *arguments)
    if target_case == "not-checked-out":
        assert code == 2 and branch in stderr, stderr
        assert git_repository.git_output(repo, "rev-parse", branch) == original
        return
    assert code == 0 and integrated["phase"] == "finalized", stderr
    assert (target / "feature.txt").read_text(encoding="utf-8") == "成果"


@pytest.mark.windows
# Windowsの実機では子の起動とGitの操作だけで12秒ほどかかる（上限を外した実測で両形式とも合格）。
# pyfltr: allow-comment(外部制約)
@pytest.mark.timeout(60)
@pytest.mark.parametrize("ref_format", ["files", "reftable"])
@pytest.mark.cpu_limit(4.0, reason="実Gitのref形式ごとに、作成からロックでの拒否、最終化までを通す。")
def test_integrate_finalizes_in_each_ref_format(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], ref_format: str
) -> None:
    monkeypatch.setenv("GIT_DEFAULT_REF_FORMAT", ref_format)
    repo, record = _create(tmp_path, monkeypatch, capsys)
    if git_repository.git_output(repo, "config", "--default", "files", "extensions.refStorage") != ref_format:
        pytest.skip("このGitはreftable形式のリポジトリを作れない")
    _integration_setup(tmp_path, monkeypatch, repo)
    head = git_repository.commit_all(pathlib.Path(record["worktree"]), "成果")
    args = _integration_args(record, repo, head, *_verify_with(["atk", "--help"]))
    monkeypatch.setattr(lane_integration_input, "_PACKED_REFS_WAIT_SECONDS", 0.0)
    name = f"refs/heads/{record['branch']}.lock" if ref_format == "files" else "reftable/tables.list.lock"
    lock = pathlib.Path(record["common_dir"], name)
    lock.touch()
    code, _, stderr = _invoke(capsys, *args)
    assert code == 2 and lock.name in stderr
    lock.unlink()
    code, integrated, stderr = _invoke(capsys, *args)
    assert code == 0 and integrated["phase"] == "finalized", stderr
    assert "verification-0" in integrated["completed"]
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == head


@pytest.mark.parametrize(
    "lock_case", ["released", "persistent", "released-late", "persistent-late", "MERGE_HEAD", "rebase-merge", "index.lock"]
)
def test_integrate_waits_only_for_shared_packed_refs_lock(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], lock_case: str
) -> None:
    repo, record = _create(tmp_path, monkeypatch, capsys)
    _integration_setup(tmp_path, monkeypatch, repo)
    worktree = pathlib.Path(record["worktree"])
    head = git_repository.commit_all(worktree, "成果")
    behavior, _, timing = lock_case.partition("-") if lock_case.endswith("-late") else (lock_case, "", "")
    lock_name = "packed-refs.lock" if behavior in {"released", "persistent"} else lock_case
    lock = pathlib.Path(git_repository.git_output(worktree, "rev-parse", "--path-format=absolute", "--git-path", lock_name))
    initial_target = git_repository.git_output(repo, "rev-parse", "HEAD")
    if timing == "late":
        native_git = lane_records.git

        def lock_during_target_check(tree: pathlib.Path, *argv: str) -> str:
            if tree == repo and argv[-2:] == ("--git-path", "HEAD.lock"):
                lock.touch()
            return native_git(tree, *argv)

        monkeypatch.setattr(lane_records, "git", lock_during_target_check)
    else:
        lock.touch()
    calls: list[float] = []

    def sleep(secs: float) -> None:
        calls.append(secs)
        if behavior == "released":
            lock.unlink()

    monkeypatch.setattr(
        lane_integration_input,
        "time",
        SimpleNamespace(monotonic=lambda: sum(calls), time=lambda: lock.stat().st_mtime + 5.0, sleep=sleep),
    )
    code, integrated, stderr = _invoke(capsys, *_integration_args(record, repo, head))
    if behavior == "released":
        assert code == 0 and integrated["phase"] == "finalized", stderr
        assert calls == [lane_integration_input._PACKED_REFS_POLL_SECONDS]
    else:
        assert code == 2 and lock.exists(), stderr
        assert git_repository.git_output(repo, "rev-parse", "HEAD") == initial_target
        if behavior == "persistent":
            assert str(lock) in stderr and "待機 2.00秒" in stderr and "更新から 5.00秒" in stderr
        else:
            assert not calls and f"Gitの中断状態がある: {worktree}: {lock_name}" in stderr
