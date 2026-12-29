from __future__ import annotations

import contextlib
import datetime
import json
import os
import pathlib
import threading
import typing
from collections.abc import Iterable

import pytest

from agent_toolkit._atk import lane, lane_records
from agent_toolkit._atk.wi import assignments, lease
from agent_toolkit._atk.wi.frontmatter import serialize_frontmatter
from agent_toolkit._common import delegated_session, file_lock
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import git_repository, lane_support
from agent_toolkit._testing.lane_support import _invoke
from agent_toolkit._testing.wi_entry_files import entry_path, write_awi

pytestmark = pytest.mark.usefixtures("own_process_tree")

_WI = "20261207-100000-001.md"
_LANE = "lane-20261207-100000-001"


def _held(monkeypatch: pytest.MonkeyPatch, holders: dict[str, str]) -> None:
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
    seventh = ("--lane", "lane-07", "--wi", "20261207-100001-001.md")
    code, explicit, stderr = _create(capsys, monkeypatch, "a", repo, *seventh)
    assert code == 0, stderr
    assert explicit["display_lane"] == "lane-01"
    code, _placed, stderr = _create(capsys, monkeypatch, "a", repo, *seventh, "--worktree", str(tmp_path / "x"))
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
def test_lane_with_many_wis_uses_free_slot_within_repository_limit(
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
    names = [argument for name in wis[2:10] for argument in ("--wi", name)]
    code, third, stderr = _create(capsys, monkeypatch, "a", repo, "--lane", "lane-03", *names)
    assert code == 0, stderr
    assert third["display_lane"] == "lane-03" and third["started_wis"] == wis[2:10]


@pytest.mark.usefixtures("leaf_git_commands")
def test_ordinary_and_surplus_lanes_are_limited_by_their_own_wis(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = git_repository.init_repository(
        tmp_path / "repo", initial_branch="main", commit_message="初期状態", origin="https://github.com/example/repo.git"
    )
    notes = git_repository.init_repository(tmp_path / "notes", initial_branch="main", commit_message="初期状態")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setattr(os, "cpu_count", lambda: 12)
    ordinary = [f"20261207-100000-{i:03d}.md" for i in range(1, 12)]
    surplus = [f"20261207-200000-{i:03d}.md" for i in range(1, 11)]
    for name in (*ordinary, *surplus):
        write_awi(notes, name)
    for name in surplus:
        path = entry_path(notes, name)
        path.write_text(
            path.read_text(encoding="utf-8").replace("type: awi\n", "type: awi\nsource: surplus-improvement\n"),
            encoding="utf-8",
        )
    git_repository.commit_all(notes, "WI")

    def limits(*requested: str) -> tuple[int, int]:
        return lane_records.lane_limit(repo, "main"), lane_records.lane_limit(repo, "main", surplus_wis=requested)

    def create(name: str, *options: str) -> tuple[int, dict, str]:
        return _create(capsys, monkeypatch, "a", repo, "--lane", f"lane-{name[:-3]}", "--wi", name, *options)

    limited = ("--subscription-only", "claude")
    assert limits() == (2, 1), "21件を合わせて数えると3になる"
    assert limits(ordinary[0]) == (2, 2)
    code, first, stderr = create(surplus[0], *limited)
    assert code == 0 and first["display_lane"] == "improvement-lane-01", stderr
    code, _refused, stderr = create(surplus[1], *limited)
    assert code == 2 and "上限1の内側に空き番号が無い（improvement-lane-01" in stderr
    ordinary_records: list[dict] = []
    for number, name in enumerate(ordinary[:2], 1):
        code, record, stderr = create(name)
        assert code == 0 and record["display_lane"] == f"lane-0{number}", stderr
        ordinary_records.append(record)
    assert first["worktree"] != ordinary_records[0]["worktree"] and first["branch"] != ordinary_records[0]["branch"]
    code, moved, stderr = create(ordinary[2], *limited)
    assert code == 0 and moved["display_lane"] == "improvement-lane-02", stderr
    assert limits() == (1, 2), "余り枠のレーンへ入れたWIは、通常の件数から外れる"


@pytest.mark.cpu_limit(4.0, reason="実Gitで通常と改善の同番号レーンの分離・起動順・明示・再開・回収を確かめる。")
@pytest.mark.parametrize("improvement_first", [False, True])
def test_ordinary_and_improvement_lanes_separate_slots_paths_branches_and_limits(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], improvement_first: bool
) -> None:
    repo = _repo(tmp_path)
    monkeypatch.setattr(lane_records, "lane_limit", lambda *_a, **_k: 1)
    ord_wi, imp_wi, extra_wi = "20261229-100000-001.md", "20261229-100000-002.md", "20261229-100000-003.md"
    ord_args = ("--lane", "lane-01", "--wi", ord_wi)
    imp_args = ("--lane", "improvement-lane-01", "--wi", imp_wi, "--subscription-only", "claude")
    order = (imp_args, ord_args) if improvement_first else (ord_args, imp_args)
    created: list[dict] = []
    for args in order:
        code, rec, stderr = _create(capsys, monkeypatch, "a", repo, *args)
        assert code == 0, stderr
        created.append(rec)
    imp_rec, ord_rec = created if improvement_first else (created[1], created[0])
    assert ord_rec["display_lane"] == "lane-01"
    assert imp_rec["display_lane"] == "improvement-lane-01"
    assert ord_rec["worktree"] != imp_rec["worktree"]
    assert imp_rec["worktree"].endswith("process-wi-improvement-lane-01")
    assert ord_rec["branch"] != imp_rec["branch"]
    assert "improvement-lane-01" in imp_rec["branch"]
    code, reused, stderr = _create(capsys, monkeypatch, "a", repo, *imp_args)
    assert code == 0 and reused["reused"] and reused["display_lane"] == "improvement-lane-01", stderr
    code, _over_ord, stderr = _create(capsys, monkeypatch, "a", repo, "--lane", "lane-02", "--wi", extra_wi)
    assert code == 2 and "上限1" in stderr
    code, _over_imp, stderr = _create(
        capsys, monkeypatch, "a", repo, "--lane", "improvement-lane-02", "--wi", extra_wi, "--subscription-only", "claude"
    )
    assert code == 2 and "上限1" in stderr
    code, deleted, stderr = _invoke(capsys, "delete", "--lane", "improvement-lane-01", "--discard")
    assert code == 0 and deleted["removed"] == ["improvement-lane-01"], stderr
    assert not pathlib.Path(imp_rec["worktree"]).exists()
    assert pathlib.Path(ord_rec["worktree"]).is_dir()
    code, recreated, stderr = _create(
        capsys, monkeypatch, "a", repo, "--lane", "lane-20261229-100000-003", "--wi", extra_wi, "--subscription-only", "claude"
    )
    assert code == 0 and recreated["display_lane"] == "improvement-lane-01", stderr


@pytest.mark.parametrize(
    "lane_arg", ["improvement-lane-01", "improvement-lane-20261229-100000-001", "lane-20261229-100000-001"]
)
def test_improvement_lane_records_are_visible_to_all_readers_and_respect_legacy_lane_51(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], lane_arg: str
) -> None:
    from agent_toolkit._agents_server import lane_naming

    repo = _repo(tmp_path)
    monkeypatch.setattr(lane_records, "lane_limit", lambda *_a, **_k: 1)
    code, created, stderr = _create(
        capsys, monkeypatch, "a", repo, "--lane", lane_arg, "--wi", _WI, "--subscription-only", "claude"
    )
    assert code == 0, stderr
    listed = lane_records.list_resources()["records"]
    assert len(listed) == 1 and listed[0]["record"]["display_lane"] == "improvement-lane-01"
    assert lane_naming.write_label(created["worktree"]) == "improvement-lane-01-exec"
    assert lane_naming.subscription_only(created["worktree"]) == "claude"
    code, deleted, stderr = _invoke(capsys, "delete", "--lane", lane_arg, "--discard")
    assert code == 0 and deleted["removed"] == [lane_arg], stderr

    legacy_path = lane_records.record_directory(lane_records.common(repo), "main") / "lane-51.json"
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    lane_records.save(
        legacy_path,
        {
            "lane": "lane-51",
            "display_lane": "lane-51",
            "repo": str(repo),
            "common_dir": lane_records.common(repo),
            "base_branch": "main",
            "worktree": str(tmp_path / "legacy-51"),
            "branch": "process-wi-main-lane-51",
            "subscription_only": "claude",
            "wis": [_WI],
            "ready": True,
        },
    )
    code, _refused, stderr = _create(
        capsys, monkeypatch, "a", repo, "--lane", lane_arg, "--wi", _OTHER_WI, "--subscription-only", "claude"
    )
    assert code == 2 and "lane-51" in stderr and "上限1" in stderr
    legacy_path.unlink()
    code, after, stderr = _create(
        capsys, monkeypatch, "a", repo, "--lane", lane_arg, "--wi", _OTHER_WI, "--subscription-only", "claude"
    )
    assert code == 0 and after["display_lane"] == "improvement-lane-01", stderr


@pytest.mark.parametrize("surplus", [False, True])
def test_branch_scoped_repository_counts_limit_per_branch_including_legacy_lane_51(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], surplus: bool
) -> None:
    repo = _repo(tmp_path)
    git_repository.run_git(repo, "branch", "release")
    monkeypatch.setattr(lane_records, "lane_limit", lambda *_a, **_k: 1)
    monkeypatch.setattr(lane_records, "branch_scope", lambda _repo, branch: branch)
    extra = ("--subscription-only", "claude") if surplus else ()
    expected = "improvement-lane-01" if surplus else "lane-01"
    monkeypatch.setenv(lane.SESSION_ENV, "a")

    code, main_rec, stderr = _invoke(
        capsys,
        "create",
        "--repo",
        str(repo),
        "--base-branch",
        "main",
        "--lane",
        "lane-20261229-100001-001",
        "--wi",
        _WI,
        *extra,
    )
    assert code == 0 and main_rec["display_lane"] == expected, stderr
    code, rel_rec, stderr = _invoke(
        capsys,
        "create",
        "--repo",
        str(repo),
        "--base-branch",
        "release",
        "--lane",
        "lane-20261229-100002-001",
        "--wi",
        _OTHER_WI,
        *extra,
    )
    assert code == 0 and rel_rec["display_lane"] == expected, stderr
    code, _dup, stderr = _invoke(
        capsys,
        "create",
        "--repo",
        str(repo),
        "--base-branch",
        "main",
        "--lane",
        "lane-20261229-100003-001",
        "--wi",
        "20261229-100003-001.md",
        *extra,
    )
    assert code == 2 and "上限1" in stderr
    if surplus:
        code, deleted, stderr = _invoke(capsys, "delete", "--record", rel_rec["record_path"], "--discard")
        assert code == 0 and deleted["removed"] == ["lane-20261229-100002-001"], stderr
        legacy_path = lane_records.record_directory(lane_records.common(repo), "release") / "lane-51.json"
        legacy_path.parent.mkdir(parents=True, exist_ok=True)
        lane_records.save(
            legacy_path,
            {
                "lane": "lane-51",
                "display_lane": "lane-51",
                "repo": str(repo),
                "common_dir": lane_records.common(repo),
                "base_branch": "release",
                "worktree": str(tmp_path / "legacy-rel-51"),
                "branch": "process-wi-release-lane-51",
                "subscription_only": "claude",
                "wis": [_OTHER_WI],
                "ready": True,
            },
        )
        code, _blocked, stderr = _invoke(
            capsys,
            "create",
            "--repo",
            str(repo),
            "--base-branch",
            "release",
            "--lane",
            "lane-20261229-100004-001",
            "--wi",
            "20261229-100004-001.md",
            *extra,
        )
        assert code == 2 and "lane-51" in stderr and "上限1" in stderr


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
    head = git_repository.commit_all(worktree, "未取り込みの成果")

    code, _denied, stderr = _create(capsys, monkeypatch, "second", repo, "--lane", _LANE, "--wi", _WI)
    assert code == 2 and "別の会話が所有して処理中" in stderr
    code, kept, _stderr = _invoke(capsys, "delete", "--lane", _LANE, "--session-id", "second")
    assert code == 1 and "割当のWIが処理中" in kept["retained"][0]["reason"]

    _held(monkeypatch, {_WI: "second"})
    code, reused, stderr = _create(capsys, monkeypatch, "second", repo, "--lane", _LANE, "--wi", _WI)
    assert code == 0 and reused["reused"] and reused["worktree"] == str(worktree), stderr
    assert git_repository.git_output(worktree, "rev-parse", "HEAD").strip() == head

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


def _edit_record(record: dict, **values: object) -> None:
    path = pathlib.Path(record["record_path"])
    saved = json.loads(path.read_text(encoding="utf-8"))
    saved.update(values)
    lane_records.save(path, saved)


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize(
    ("values", "phase"),
    [
        ({"integration": {"phase": "git-integrated"}, "ready": False}, "git-integrated"),
        ({"ready": False}, "not-ready"),
    ],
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
    repo, record = lane_support._create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    if unintegrated:
        (worktree / "feature").write_text("未取り込み\n", encoding="utf-8")
        git_repository.commit_all(worktree, "未取り込みの成果")
    _edit_record(record, **values)

    code, result, stderr = _invoke(capsys, "delete", "--lane", "lane-01")

    if unintegrated:
        assert code != 0 and worktree.exists(), stderr
        assert "統合先へ含まれない変更" in json.dumps(result["retained"], ensure_ascii=False)
        assert not result.get("unfinalized")
    else:
        assert code == 0 and not worktree.exists(), stderr
        assert result["removed"] == ["lane-01"]
        assert result["unfinalized"] == [{"lane": "lane-01", "phase": phase, "wis": [lane_support.lane_wi()]}]
        assert "process-wi" not in git_repository.git_output(repo, "branch", "--list", record["branch"])


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize("upstream", [False, True])
def test_delete_retires_switched_worktree_and_keeps_shared_branch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], upstream: bool
) -> None:
    repo, record = lane_support._create(tmp_path, monkeypatch, capsys)
    lane_support.settle(record)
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
    _repo_path, record = lane_support._create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    git_repository.run_git(worktree, "switch", "-c", "switched")
    (worktree / "feature").write_text("未取り込み\n", encoding="utf-8")
    git_repository.commit_all(worktree, "未取り込みの成果")

    code, result, stderr = _invoke(capsys, "delete", "--lane", "lane-01")

    assert code != 0 and worktree.exists(), stderr
    assert "作業ツリーのブランチが登録と異なり（switched）" in json.dumps(result["retained"], ensure_ascii=False)


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize("discard", [False, True])
def test_delete_drops_only_ignored_contents_of_a_settled_lane_unless_discarded(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], discard: bool
) -> None:
    _repo_path, record = lane_support._create(tmp_path, monkeypatch, capsys)
    lane_support.settle(record)
    worktree = pathlib.Path(record["worktree"])
    if discard:
        (worktree / "feature").write_text("未取り込み\n", encoding="utf-8")
        git_repository.commit_all(worktree, "未取り込みの成果")
        (worktree / "notes.txt").write_text("手書き\n", encoding="utf-8")
    with (_repo_path / ".git" / "info" / "exclude").open("a", encoding="utf-8") as exclude:
        exclude.write("\n.venv/\n")
    (worktree / ".venv").mkdir()
    (worktree / ".venv" / "pyvenv.cfg").write_text("home = /usr\n", encoding="utf-8")

    code, result, stderr = _invoke(capsys, "delete", "--lane", "lane-01", *(["--discard"] if discard else []))

    assert code == 0 and not worktree.exists(), stderr
    assert result["removed"] == ["lane-01"]


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize(
    ("case", "removed"),
    [
        ("ready-initial", False),
        ("unready-dirty", False),
        ("unready-clean", True),
        ("partial-dirty", False),
        ("switched-dirty", False),
        ("integrated-dirty", False),
    ],
)
def test_lane_keeps_uncommitted_work_whatever_its_outcome(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
    removed: bool,
) -> None:
    repo = _repo(tmp_path)
    _converse(monkeypatch, {"CLAUDE_CODE_SESSION_ID": "creator"})
    code, created, stderr = _invoke(
        capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", _LANE, "--wi", _WI, "--wi", _OTHER_WI
    )
    assert code == 0, stderr
    worktree = pathlib.Path(created["worktree"])
    if case in {"partial-dirty", "switched-dirty", "integrated-dirty"}:
        (worktree / "result.txt").write_text("取り込んだ成果\n", encoding="utf-8")
        head = git_repository.commit_all(worktree, "取り込んだ成果")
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
    _code, result, _stderr = _invoke(capsys, "delete")

    assert worktree.exists() is not removed
    assert result["removed"] == ([_LANE] if removed else [])
    if case in {"unready-dirty", "integrated-dirty"}:
        assert "未コミットまたは未追跡の変更がある: work.py" in result["retained"][0]["reason"]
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
    (worktree / "work.py").write_text("現行の担当の未コミット\n", encoding="utf-8")

    def assert_current_kept() -> None:
        assert (worktree / "work.py").read_text(encoding="utf-8") == "現行の担当の未コミット\n"
        assert git_repository.git_output(worktree, "branch", "--show-current").strip() == "current-branch"
        assert current_path.is_file()

    code, result, _stderr = _invoke(capsys, "delete")
    assert code == 1 and not result["removed"]
    assert "同じworktreeかブランチを別の登録が指す" in json.dumps(result["retained"], ensure_ascii=False)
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
    monkeypatch.setenv(lane.SESSION_ENV, "owner")
    made = {}
    for name, wi in (("first", _WI), ("second", _OTHER_WI)):
        repo = git_repository.init_repository(tmp_path / name, initial_branch="main", commit_message="初期状態")
        code, created, stderr = _invoke(
            capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", "lane-01", "--wi", wi
        )
        assert code == 0, stderr
        (pathlib.Path(created["worktree"]) / "f").write_text("未取り込み\n", encoding="utf-8")
        git_repository.commit_all(pathlib.Path(created["worktree"]), "未取り込み")
        made[name] = (repo, created)
    extra = ("--discard",) if command == "delete" else ("--suspend",)

    code, _result, stderr = _invoke(capsys, "delete", "--lane", "lane-01", *extra)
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


def test_waiting_operations_leave_at_once_while_a_submission_holds_the_lane(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = tmp_path / "lanes" / "repo" / "lane-01.json"
    monkeypatch.setattr(assignments.time, "sleep", lambda _seconds: pytest.fail("待たずに終える"))
    with lane_records.lane_locked(record, operation=lane_records.SUBMITTING):
        with pytest.raises(ActionableError, match="`atk lane submit`（PID ") as raised, lane_records.lane_locked(record):
            pass
        assert "終了後に、同じコマンドを再実行する" in raised.value.next_action
    with lane_records.lane_locked(record):
        pass


def test_a_short_use_of_the_lane_is_waited_for_and_a_long_one_is_reported(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    record = tmp_path / "lanes" / "repo" / "lane-01.json"
    held = contextlib.ExitStack()
    held.enter_context(lane_records.lane_locked(record, operation="レーンの回収"))
    monkeypatch.setattr(assignments.time, "sleep", lambda _seconds: held.close())
    with lane_records.lane_locked(record):
        assert "レーンの回収（PID " in capsys.readouterr().err

    monkeypatch.setattr(assignments, "_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(assignments.time, "sleep", lambda _seconds: None)
    with (
        lane_records.lane_locked(record, operation="レーンの回収"),
        pytest.raises(ActionableError, match="レーンの回収（PID "),
        lane_records.lane_locked(record),
    ):
        pass
