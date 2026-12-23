"""レーンの番号を上限内の固定の枠に限り、持ち主を会話でなくWIの割当で決めることを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import threading
import typing
from collections.abc import Iterable

import pytest
import yaml

from agent_toolkit._atk import agents_exit_session, lane, lane_records
from agent_toolkit._atk.wi import lease
from agent_toolkit._atk.wi.frontmatter import serialize_frontmatter
from agent_toolkit._common import delegated_session, file_lock
from agent_toolkit._testing import git_repository, lane_integration_support, lane_support
from agent_toolkit._testing.lane_support import _invoke
from agent_toolkit._testing.wi_entry_files import write_awi

pytestmark = pytest.mark.usefixtures("own_process_tree")

_WI = "20261207-100000-001.md"
_LANE = "lane-20261207-100000-001"


def _selection(path: pathlib.Path, lanes: dict[str, list[str]], *, count: int | None = None) -> None:
    document: dict[str, object] = {
        "選定": [{"WI": name, "レーン": lane_id, "鮮度": {}} for lane_id, names in lanes.items() for name in names],
        "レーン順序": [{"レーン": lane_id, "統合状態": "未統合"} for lane_id in lanes],
    }
    if count is not None:
        document["レーン上限の候補数"] = count
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")


def _held(monkeypatch: pytest.MonkeyPatch, holders: dict[str, str]) -> None:
    """WIごとに、processingの所有を持つ会話を差し替える。  pyfltr: allow-comment"""
    now = datetime.datetime.now(datetime.UTC)

    def current(_notes: pathlib.Path, names: Iterable[str]) -> dict[str, lease.Holder]:
        return {
            name: lease.Owner("id", lease.host_name(), lease.Kind.DELEGATE, holders[name], None, now)
            for name in names
            if name in holders
        }

    monkeypatch.setattr(lease, "current_leases", current)


def _repo(tmp_path: pathlib.Path) -> pathlib.Path:
    return git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")


def _create(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, session: str, repo: pathlib.Path, *extra: str
) -> tuple[int, dict, str]:
    monkeypatch.setenv(lane.SESSION_ENV, session)
    return _invoke(capsys, "create", "--repo", str(repo), "--base-branch", "main", *extra)


@pytest.mark.cpu_limit(4.0, reason="実Gitで上限4の全ての配置経路を作成して番号を確かめる。")
def test_every_placement_stays_within_the_computed_limit(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo(tmp_path)
    monkeypatch.setattr(lane_records, "lane_limit", lambda *_a, **_k: 4)
    selected = tmp_path / "selection.yaml"
    _selection(selected, {"lane-07": [], "lane-02": []}, count=99)
    code, explicit, stderr = _create(capsys, monkeypatch, "a", repo, "--lane", "lane-07", "--selection-file", str(selected))
    assert code == 0, stderr
    assert explicit["display_lane"] == "lane-01"
    code, _placed, stderr = _create(
        capsys,
        monkeypatch,
        "a",
        repo,
        "--lane",
        "lane-07",
        "--selection-file",
        str(selected),
        "--worktree",
        str(tmp_path / "x"),
    )
    assert code == 0 and _placed["reused"], stderr
    displays = [explicit["display_lane"]]
    for index in range(2, 5):
        code, created, stderr = _create(
            capsys, monkeypatch, "a", repo, "--lane", f"lane-20261207-10000{index}-001", "--wi", f"20261207-10000{index}-001.md"
        )
        assert code == 0, stderr
        displays.append(created["display_lane"])
    assert displays == ["lane-01", "lane-02", "lane-03", "lane-04"]
    code, _full, stderr = _create(capsys, monkeypatch, "a", repo, "--lane", _LANE, "--wi", _WI)
    assert code == 2
    assert "上限4の内側に空き番号が無い" in stderr and "atk lane delete --lane" in stderr
    assert "--handoff-observation <WI>" in stderr and "pick-wi-check --handoff-observation" in stderr
    code, _path, stderr = _create(
        capsys,
        monkeypatch,
        "a",
        repo,
        "--lane",
        "lane-05",
        "--wi",
        _WI,
        "--worktree",
        str(tmp_path / "outside"),
    )
    assert code == 2 and "上限4の範囲外" in stderr
    assert not any((repo / ".claude" / "worktrees").glob("process-wi-lane-0[5-9]"))


@pytest.mark.usefixtures("leaf_git_commands")
def test_partial_selection_uses_free_slot_within_repository_limit(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = git_repository.init_repository(
        tmp_path / "repo", initial_branch="main", commit_message="初期状態", origin="https://github.com/example/repo.git"
    )
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", commit_message="初期状態")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setattr(os, "cpu_count", lambda: 12)
    wis = [f"20261207-100000-{i:03d}.md" for i in range(1, 51)]
    for name in wis:
        write_awi(notes, name)
    git_repository.commit_all(notes, "WI")
    for index, name in enumerate(wis[:2], 1):
        code, record, stderr = _create(capsys, monkeypatch, "a", repo, "--lane", f"lane-0{index}", "--wi", name)
        assert code == 0 and record["display_lane"] == f"lane-0{index}", stderr

    assert lane_records.lane_limit(repo, "main") == 5
    selected = tmp_path / "selection.yaml"
    _selection(selected, {"lane-03": wis[2:10]}, count=8)
    code, third, stderr = _create(capsys, monkeypatch, "a", repo, "--lane", "lane-03", "--selection-file", str(selected))
    assert code == 0, stderr
    assert third["display_lane"] == "lane-03" and third["started_wis"] == wis[2:10]


@pytest.mark.cpu_limit(4.0, reason="実Gitで作成・引き継ぎ・回収を別の会話から通す。")
def test_allocation_belongs_to_the_wi_lease_not_the_creating_conversation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo(tmp_path)
    _held(monkeypatch, {_WI: "first"})
    code, created, stderr = _create(capsys, monkeypatch, "first", repo, "--lane", _LANE, "--wi", _WI)
    assert code == 0, stderr
    worktree = pathlib.Path(created["worktree"])
    (worktree / "result.txt").write_text("成果\n", encoding="utf-8")
    head = git_repository.commit_all(worktree, "未統合の成果")

    code, _denied, stderr = _create(capsys, monkeypatch, "second", repo, "--lane", _LANE, "--wi", _WI)
    assert code == 2 and "別の会話が所有して処理中" in stderr
    code, kept, _stderr = _invoke(capsys, "delete", "--lane", _LANE, "--session-id", "second")
    assert code == 1 and "割当のWIが処理中" in kept["retained"][0]["reason"]
    assert "handoff-observation" not in kept["retained"][0]["reason"]

    # 作った会話が終わり、別の会話が同じWIのリースを得れば、同じ割当の成果をそのまま使える。  # pyfltr: allow-comment
    _held(monkeypatch, {_WI: "second"})
    code, reused, stderr = _create(capsys, monkeypatch, "second", repo, "--lane", _LANE, "--wi", _WI)
    assert code == 0 and reused["reused"] and reused["worktree"] == str(worktree), stderr
    assert git_repository.git_output(worktree, "rev-parse", "HEAD").strip() == head

    # 成果を統合し、リースが解けた後は、どの会話からでも回収でき、ロックと置き場所も残らない。  # pyfltr: allow-comment
    git_repository.run_git(repo, "merge", "--ff-only", head)
    _edit_record(created, processed_wis=[_WI], integration={"phase": "finalized", "new_head": head})
    _held(monkeypatch, {})
    monkeypatch.setenv(lane.SESSION_ENV, "third")
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0 and deleted["removed"] == [_LANE], stderr
    assert not worktree.exists()
    record = pathlib.Path(created["record_path"])
    assert not record.parent.exists()


def _converse(monkeypatch: pytest.MonkeyPatch, environ: dict[str, str]) -> None:
    for name in (*delegated_session.CURRENT_CONVERSATION_ENVS, delegated_session.OWNER_SESSION_ENV, lane.SESSION_ENV):
        monkeypatch.delenv(name, raising=False)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)


@pytest.mark.cpu_limit(3.0, reason="実Gitでレーンを作り、着手の記録から書込権限を判定する。")
def test_successor_and_owner_of_the_starting_delegate_may_write_the_allocation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`atk wi`の着手（acquireとremember）が残す記録で、後任と委譲元は書け、無関係な会話は拒否される。  pyfltr: allow-comment"""
    notes = tmp_path / "notes"
    (notes / "processing").mkdir(parents=True)
    monkeypatch.setattr(lane_records.private_notes, "default_private_notes", lambda *_args, **_kwargs: notes)
    repo = _repo(tmp_path)
    started = {"CLAUDE_CODE_SESSION_ID": "lane-owner-1", delegated_session.OWNER_SESSION_ENV: "parent"}
    _converse(monkeypatch, started)
    code, created, stderr = _invoke(
        capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", _LANE, "--wi", _WI
    )
    assert code == 0, stderr
    got = lease.acquire(datetime.datetime.now(datetime.UTC), started)
    (notes / "processing").mkdir(exist_ok=True)
    (notes / "processing" / _WI).write_text(
        serialize_frontmatter({"state": "processing", lease.KEY: got.to_frontmatter()}, "本文\n"), encoding="utf-8"
    )
    lease.remember(notes, [_WI], got.id, started)
    record = json.loads(pathlib.Path(created["record_path"]).read_text(encoding="utf-8"))

    _converse(monkeypatch, {"CLAUDE_CODE_SESSION_ID": "unrelated"})
    with pytest.raises(ValueError, match="別の会話が所有して処理中"):
        lane_records.require_writable(record, lane_records.caller_sessions())
    code, kept, _stderr = _invoke(capsys, "delete", "--lane", _LANE, "--discard")
    assert code == 1 and "別の会話が所有して処理中" in kept["retained"][0]["reason"]

    _converse(monkeypatch, {"CLAUDE_CODE_SESSION_ID": "parent"})
    lane_records.require_writable(record, lane_records.caller_sessions())
    _converse(monkeypatch, {"CLAUDE_CODE_SESSION_ID": "lane-owner-2", delegated_session.OWNER_SESSION_ENV: "parent"})
    lane_records.require_writable(record, lane_records.caller_sessions())
    code, deleted, stderr = _invoke(capsys, "delete", "--lane", _LANE, "--discard")
    assert code == 0 and deleted["removed"] == [_LANE], stderr


@pytest.mark.cpu_limit(3.0, reason="実Gitで選定原本の失効後も割当の記録から判定する。")
def test_expired_selection_keeps_the_allocation_from_the_record(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo(tmp_path)
    selected = tmp_path / "selection.yaml"
    _selection(selected, {"lane-01": [_WI]})
    monkeypatch.setenv(lane.SESSION_ENV, "first")
    code, created, stderr = _invoke(
        capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", "lane-01", "--selection-file", str(selected)
    )
    assert code == 0, stderr
    selected.unlink()
    record = lane_records.allocation(dict(__import__("json").loads(pathlib.Path(created["record_path"]).read_text())))
    assert record["lane_wis"] == [_WI] and record["source"] is None
    _held(monkeypatch, {_WI: "first"})
    code, kept, _stderr = _invoke(capsys, "delete")
    assert code == 1 and "割当のWIが処理中" in kept["retained"][0]["reason"]
    worktree = pathlib.Path(created["worktree"])
    (worktree / "result.txt").write_text("統合した成果\n", encoding="utf-8")
    head = git_repository.commit_all(worktree, "統合した成果")
    git_repository.run_git(repo, "merge", "--ff-only", head)
    _edit_record(created, processed_wis=[_WI], integration={"phase": "finalized", "new_head": head})
    _held(monkeypatch, {})
    code, deleted, stderr = _invoke(capsys, "delete")
    assert code == 0 and deleted["removed"] == ["lane-01"], stderr


def test_ancestor_check_stops_on_git_failure(tmp_path: pathlib.Path) -> None:
    repo = _repo(tmp_path)
    head = git_repository.git_output(repo, "rev-parse", "HEAD").strip()
    assert lane_records.is_ancestor(repo, head, head)
    with pytest.raises(ValueError, match="祖先判定"):
        lane_records.is_ancestor(repo, "0" * 40, head)


@pytest.mark.skipif(os.name == "nt", reason="開いたファイルを消せるPOSIXの区間を確かめる")
def test_retired_lock_is_reacquired_on_a_fresh_file(tmp_path: pathlib.Path) -> None:
    record = tmp_path / "lanes" / "repo" / "lane-01.json"
    entered = threading.Event()
    observed: list[bool] = []

    def waiter() -> None:
        entered.wait()
        with lane_records.lane_locked(record):
            lock = record.with_suffix(".lock")
            observed.append(lock.exists())
            record.write_text("{}", encoding="utf-8")

    thread = threading.Thread(target=waiter)
    with lane_records.lane_locked(record) as held:
        thread.start()
        entered.set()
        thread.join(0.2)
        assert thread.is_alive()
        record.write_text("{}", encoding="utf-8")
        lane_records.retire_record(record, held)
    thread.join()
    assert observed == [True]
    assert record.is_file()


@pytest.mark.skipif(os.name == "nt", reason="開いたファイルを消せるPOSIXの区間を確かめる")
def test_retired_lock_does_not_remove_the_lock_taken_right_after_release(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回収した登録のロックの解放直後にBが取り直したロックを消さず、Cが同時に取得できない。  pyfltr: allow-comment"""
    record = tmp_path / "lanes" / "repo" / "lane-01.json"
    b_entered, b_finish, c_entered = threading.Event(), threading.Event(), threading.Event()
    release = file_lock.release_lock

    def release_then_let_b_in(stream: typing.IO[str]) -> None:
        release(stream)
        if threading.current_thread().name == "A":
            b.start()
            assert b_entered.wait()

    monkeypatch.setattr(file_lock, "release_lock", release_then_let_b_in)

    def hold_b() -> None:
        with lane_records.lane_locked(record):
            b_entered.set()
            b_finish.wait()

    def hold_c() -> None:
        with lane_records.lane_locked(record):
            c_entered.set()

    def retire_a() -> None:
        with lane_records.lane_locked(record) as held:
            record.write_text("{}", encoding="utf-8")
            lane_records.retire_record(record, held)

    b = threading.Thread(target=hold_b, name="B")
    c = threading.Thread(target=hold_c, name="C")
    a = threading.Thread(target=retire_a, name="A")
    a.start()
    a.join()
    c.start()
    try:
        assert not c_entered.wait(1)
    finally:
        b_finish.set()
        b.join()
        c.join()
    assert c_entered.is_set()


def test_sweep_removes_locks_without_records_and_empty_directories(tmp_path: pathlib.Path) -> None:
    old = tmp_path / "lanes" / "old-session"
    old.mkdir(parents=True)
    for name in ("operation.lock", "lane-01.lock", "lane-02.lock", "cleanup-result.json", "lane-02.json"):
        (old / name).write_text("{}", encoding="utf-8")
    (old / "reports").mkdir()
    (old / "reports" / "lane-01-1-plan_ready.json").write_text("{}", encoding="utf-8")
    (old / "reports" / "lane-02-1-plan_ready.json").write_text("{}", encoding="utf-8")
    empty = tmp_path / "lanes" / "empty-session"
    empty.mkdir()
    lane_records.sweep(tmp_path)
    assert sorted(path.name for path in old.iterdir()) == ["lane-02.json", "lane-02.lock", "reports"]
    assert [path.name for path in (old / "reports").iterdir()] == ["lane-02-1-plan_ready.json"]
    assert not empty.exists()


@pytest.mark.usefixtures("leaf_git_commands")
def test_integrate_checks_selection_structure_before_git_integration(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, selected, record = lane_support._create(tmp_path, monkeypatch, capsys)
    lane_integration_support._integration_selection(selected, monkeypatch, repo)
    document = yaml.safe_load(selected.read_text(encoding="utf-8"))
    document["未知の検査欄"] = 1
    selected.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    worktree = pathlib.Path(record["worktree"])
    (worktree / "feature").write_text("成果\n", encoding="utf-8")
    head = git_repository.commit_all(worktree, "統合する成果")
    target_head = git_repository.git_output(repo, "rev-parse", "HEAD")
    manifest = lane_integration_support._cleanup_integration_manifest(tmp_path, handoff_text="検収済み")

    code, _result, stderr = _invoke(capsys, *lane_integration_support._integration_args(record, repo, manifest, head))

    assert code == 2, stderr
    assert "未知の欄: 未知の検査欄" in stderr and f"--work-dir {repo}" in stderr
    assert git_repository.git_output(repo, "rev-parse", "HEAD") == target_head
    saved = yaml.safe_load(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    assert saved["integration"]["phase"] == "prepared"


@pytest.mark.usefixtures("leaf_git_commands")
def test_integrate_finalizes_selection_without_lane_limit_candidates(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`レーン上限の候補数`の無い選定原本の統合も、Git統合の後に止まらず最終化まで終わる。

    上限は`atk lane create`が算出し、統合はこの欄を使わない。 pyfltr: allow-comment
    """
    repo, selected, record = lane_support._create(tmp_path, monkeypatch, capsys)
    lane_integration_support._integration_selection(selected, monkeypatch, repo)
    assert "レーン上限の候補数" not in yaml.safe_load(selected.read_text(encoding="utf-8"))
    worktree = pathlib.Path(record["worktree"])
    (worktree / "feature").write_text("成果\n", encoding="utf-8")
    head = git_repository.commit_all(worktree, "統合する成果")
    manifest = lane_integration_support._cleanup_integration_manifest(tmp_path, handoff_text="検収済み")

    code, result, stderr = _invoke(capsys, *lane_integration_support._integration_args(record, repo, manifest, head))

    assert code == 0 and result["phase"] == "finalized", stderr
    assert lane_records.is_ancestor(repo, head, "main")


def _edit_record(record: dict, **values: object) -> None:
    path = pathlib.Path(record["record_path"])
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    saved.update(values)
    lane_records.save(path, saved)


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize(
    ("values", "phase"),
    [({"integration": {"phase": "git-integrated"}}, "git-integrated"), ({"ready": False}, "not-ready")],
)
@pytest.mark.parametrize("unintegrated", [False, True])
def test_delete_retires_unfinished_lanes_only_when_integrated(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    values: dict,
    phase: str,
    unintegrated: bool,
) -> None:
    repo, _selected, record = lane_support._create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    if unintegrated:
        (worktree / "feature").write_text("未統合\n", encoding="utf-8")
        git_repository.commit_all(worktree, "未統合の成果")
    _edit_record(record, **values)

    code, result, stderr = _invoke(capsys, "delete", "--lane", "lane-01")

    if unintegrated:
        assert code != 0 and worktree.exists(), stderr
        assert "統合先へ含まれない変更" in json.dumps(result["retained"], ensure_ascii=False)
        assert not result.get("unfinalized")
    else:
        assert code == 0 and not worktree.exists(), stderr
        assert result["removed"] == ["lane-01"]
        assert result["unfinalized"] == [{"lane": "lane-01", "phase": phase, "wis": []}]
        assert "process-wi" not in git_repository.git_output(repo, "branch", "--list", record["branch"])


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize("upstream", [False, True])
def test_delete_retires_switched_worktree_and_keeps_shared_branch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], upstream: bool
) -> None:
    repo, _selected, record = lane_support._create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    git_repository.run_git(worktree, "switch", "-c", "switched")
    if upstream:
        git_repository.run_git(worktree, "branch", "--set-upstream-to=main")
    head = git_repository.git_output(worktree, "rev-parse", "HEAD")

    code, result, stderr = _invoke(capsys, "delete", "--lane", "lane-01")

    assert code == 0 and not worktree.exists(), stderr
    assert result["removed"] == ["lane-01"]
    branches = git_repository.git_output(repo, "branch", "--format=%(refname:short)").split()
    assert record["branch"] not in branches
    if upstream:
        assert "switched" in branches
        assert result["kept_branches"] == [{"lane": "lane-01", "branch": "switched", "head": head}]
    else:
        assert "switched" not in branches and "kept_branches" not in result


@pytest.mark.usefixtures("leaf_git_commands")
def test_delete_keeps_switched_worktree_with_unintegrated_head(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo_path, _selected, record = lane_support._create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    git_repository.run_git(worktree, "switch", "-c", "switched")
    (worktree / "feature").write_text("未統合\n", encoding="utf-8")
    git_repository.commit_all(worktree, "未統合の成果")

    code, result, stderr = _invoke(capsys, "delete", "--lane", "lane-01")

    assert code != 0 and worktree.exists(), stderr
    assert "作業ツリーのbranchが登録と異なり（switched）" in json.dumps(result["retained"], ensure_ascii=False)


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize("discard", [False, True])
def test_delete_ignores_worktree_contents_once_the_outcome_is_settled(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], discard: bool
) -> None:
    """統合済みか不要の明示があれば、生成物・未追跡・未commitの中身は回収の可否を変えない。  pyfltr: allow-comment"""
    _repo_path, _selected, record = lane_support._create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    if discard:
        (worktree / "feature").write_text("未統合\n", encoding="utf-8")
        git_repository.commit_all(worktree, "未統合の成果")
    (worktree / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    (worktree / ".venv").mkdir()
    (worktree / ".venv" / "pyvenv.cfg").write_text("home = /usr\n", encoding="utf-8")
    (worktree / "notes.txt").write_text("手書き\n", encoding="utf-8")

    code, result, stderr = _invoke(capsys, "delete", "--lane", "lane-01", *(["--discard"] if discard else []))

    assert code == 0 and not worktree.exists(), stderr
    assert result["removed"] == ["lane-01"]


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize("entry", ["delete", "exit"])
@pytest.mark.parametrize(
    ("case", "removed"),
    [
        ("ready-initial", False),
        ("unready-dirty", False),
        ("unready-clean", True),
        ("partial-dirty", False),
        ("switched-dirty", False),
        ("integrated-dirty", True),
    ],
)
def test_lane_without_settled_outcome_keeps_uncommitted_work(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    entry: str,
    case: str,
    removed: bool,
) -> None:
    """割当の全WIの処置を確かめられない割当は、別の会話の回収と終了時の回収で作業ツリーと未commitの変更を失わない。

    準備を終えた割当は、Gitの状態（開始HEADのまま、一部のWIの統合と最終化、branchの切替）に依らず保持する。
    準備未完了の割当は、変更が無い時だけ回収する。
    全WIを統合して最終化した割当は、作業ツリーに残る変更を保持の理由にしない。 pyfltr: allow-comment
    """
    repo = _repo(tmp_path)
    _converse(monkeypatch, {"CLAUDE_CODE_SESSION_ID": "creator"})
    code, created, stderr = _invoke(
        capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", _LANE, "--wi", _WI, "--wi", _OTHER_WI
    )
    assert code == 0, stderr
    worktree = pathlib.Path(created["worktree"])
    if case in {"partial-dirty", "switched-dirty", "integrated-dirty"}:
        (worktree / "result.txt").write_text("統合した成果\n", encoding="utf-8")
        head = git_repository.commit_all(worktree, "統合した成果")
        git_repository.run_git(repo, "merge", "--ff-only", head)
        processed = [_WI, _OTHER_WI] if case == "integrated-dirty" else [_WI]
        _edit_record(created, processed_wis=processed, integration={"phase": "finalized", "new_head": head})
    if case == "switched-dirty":
        git_repository.run_git(worktree, "switch", "-c", "switched")
    if case.startswith("unready"):
        _edit_record(created, ready=False)
    if case != "unready-clean":
        (worktree / "work.py").write_text("実装中\n", encoding="utf-8")

    _converse(monkeypatch, {"CLAUDE_CODE_SESSION_ID": "another"})
    if entry == "delete":
        _code, result, _stderr = _invoke(capsys, "delete")
    else:
        result = agents_exit_session._cleanup_for_exit(None, None)

    assert worktree.exists() is not removed
    assert result["removed"] == ([_LANE] if removed else [])
    if case == "unready-dirty":
        assert "未commitまたは未追跡の変更がある: work.py" in result["retained"][0]["reason"]
    elif not removed:
        assert "割当のWIに未処置が残る" in result["retained"][0]["reason"]
    if case != "unready-clean" and not removed:
        assert (worktree / "work.py").read_text(encoding="utf-8") == "実装中\n"


_OTHER_WI = "20261207-100000-002.md"
_OTHER_LANE = "lane-20261207-100000-002"


@pytest.mark.usefixtures("leaf_git_commands")
def test_record_sharing_a_worktree_is_detached_without_touching_the_current_allocation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """同じworktreeを2つの登録が指す時、使い終えた登録の回収は現行の割当の資源を変えない。

    現行の割当の作業ツリー、未commitの変更、branchが残る。 pyfltr: allow-comment
    """
    repo = _repo(tmp_path)
    _held(monkeypatch, {_OTHER_WI: "current-owner"})
    monkeypatch.setenv(lane.SESSION_ENV, "old-owner")
    code, old, stderr = _invoke(capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", _LANE, "--wi", _WI)
    assert code == 0, stderr
    worktree = pathlib.Path(old["worktree"])
    git_repository.run_git(worktree, "switch", "-c", "current-branch")
    current_path = pathlib.Path(old["record_path"]).with_name(f"{_OTHER_LANE}.json")
    current = json.loads(pathlib.Path(old["record_path"]).read_text(encoding="utf-8"))
    current.update(lane=_OTHER_LANE, wis=[_OTHER_WI], branch="current-branch")
    lane_records.save(current_path, current)
    (worktree / "work.py").write_text("現行の担当の未commit\n", encoding="utf-8")

    def assert_current_kept() -> None:
        assert (worktree / "work.py").read_text(encoding="utf-8") == "現行の担当の未commit\n"
        assert git_repository.git_output(worktree, "branch", "--show-current").strip() == "current-branch"
        assert current_path.is_file()

    code, result, _stderr = _invoke(capsys, "delete")
    assert code == 1 and not result["removed"]
    assert "同じworktreeかbranchを別の登録が指す" in json.dumps(result["retained"], ensure_ascii=False)
    assert_current_kept()
    code, result, _stderr = _invoke(capsys, "delete", "--lane", _LANE)
    assert code == 1 and not result["removed"]
    assert_current_kept()

    code, result, stderr = _invoke(capsys, "delete", "--lane", _LANE, "--discard")
    assert code == 0 and result["removed"] == [_LANE], stderr
    assert result["detached"] == [{"lane": _LANE, "shared_with": [str(current_path)]}]
    assert_current_kept()
    assert not pathlib.Path(old["record_path"]).exists()
    assert old["branch"] not in git_repository.git_output(repo, "branch", "--format=%(refname:short)").split()


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize("command", ["delete", "recover"])
def test_lane_name_shared_by_two_repositories_needs_the_target_worktree(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    """同じ割当識別子が2つのリポジトリにある時、`--lane`だけでは何も変えない。

    `--repo`か`--record`で指した1件だけに作用する。 pyfltr: allow-comment
    """
    monkeypatch.setenv(lane.SESSION_ENV, "owner")
    made = {}
    for name, wi in (("first", _WI), ("second", _OTHER_WI)):
        repo = git_repository.init_repository(tmp_path / name, initial_branch="main", commit_message="初期状態")
        code, created, stderr = _invoke(
            capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", "lane-01", "--wi", wi
        )
        assert code == 0, stderr
        (pathlib.Path(created["worktree"]) / "f").write_text("未統合\n", encoding="utf-8")
        git_repository.commit_all(pathlib.Path(created["worktree"]), "未統合")
        made[name] = (repo, created)
    extra = ("--discard",) if command == "delete" else ()

    code, _result, stderr = _invoke(capsys, command, "--lane", "lane-01", *extra)
    assert code == 2 and "登録が2件あり" in stderr and "--repo" in stderr
    assert all(pathlib.Path(created["worktree"]).is_dir() for _repo_path, created in made.values())
    assert all(pathlib.Path(created["record_path"]).is_file() for _repo_path, created in made.values())
    if command == "recover":
        return

    first_repo, first = made["first"]
    code, result, stderr = _invoke(capsys, "delete", "--lane", "lane-01", "--repo", str(first_repo), "--discard")
    assert code == 0 and result["removed"] == ["lane-01"], stderr
    assert not pathlib.Path(first["worktree"]).exists()
    _second_repo, second = made["second"]
    assert pathlib.Path(second["worktree"]).is_dir() and pathlib.Path(second["record_path"]).is_file()
    code, result, stderr = _invoke(capsys, "delete", "--record", second["record_path"], "--discard")
    assert code == 0 and result["removed"] == ["lane-01"] and not pathlib.Path(second["worktree"]).exists(), stderr


def test_a_wi_is_not_assigned_to_two_allocations(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo(tmp_path)
    monkeypatch.setattr(lane_records, "lane_limit", lambda *_a, **_k: 3)
    other = "20261207-100000-002.md"
    code, first, stderr = _create(capsys, monkeypatch, "a", repo, "--lane", _LANE, "--wi", _WI)
    assert code == 0, stderr
    code, _second, stderr = _create(
        capsys, monkeypatch, "b", repo, "--lane", "lane-20261207-100000-002", "--wi", other, "--wi", _WI
    )
    assert code == 2 and f"{_LANE}: {_WI}" in stderr, stderr
    code, _reused, stderr = _create(capsys, monkeypatch, "b", repo, "--lane", "lane-20261207-100000-002", "--wi", other)
    assert code == 0, stderr
    code, _moved, stderr = _create(capsys, monkeypatch, "a", repo, "--lane", _LANE, "--wi", _WI, "--wi", other)
    assert code == 2 and f"lane-20261207-100000-002: {other}" in stderr, stderr
    _edit_record(first, processed_wis=[_WI])
    code, _after, stderr = _create(
        capsys, monkeypatch, "b", repo, "--lane", "lane-20261207-100000-002", "--wi", other, "--wi", _WI
    )
    assert code == 0, stderr


def test_limit_is_one_for_repository_without_identifiable_origin(tmp_path: pathlib.Path) -> None:
    repo = _repo(tmp_path)
    git_repository.run_git(repo, "remote", "add", "origin", str(tmp_path / "missing"))
    assert lane_records.lane_limit(repo, "main") == 1
