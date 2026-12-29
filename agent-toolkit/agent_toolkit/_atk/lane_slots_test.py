from __future__ import annotations

import json
import pathlib
import threading
import types
import typing

import pytest

from agent_toolkit._atk import lane_create, lane_records
from agent_toolkit._common import file_lock
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import _create_in, _fixed, _invoke, allow_lanes, lane_wi, partially_integrated, settle

pytestmark = pytest.mark.usefixtures("own_process_tree")

_NEW = "lane-20261201-100000-001"
_LATER = "lane-20261201-110000-001"


@pytest.mark.cpu_limit(
    6.0, reason="実Gitで割当3件の作成・回収・再開を通す最小の状態列。所有スレッド合計CPUのLinux観測最大2.9秒。"
)
def test_reclaimed_number_goes_to_new_allocation_and_old_allocation_resumes_elsewhere(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    allow_lanes(monkeypatch, 3)
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")

    code, first, stderr = _create_in(capsys, monkeypatch, "owner", repo)
    assert code == 0, stderr
    code, second, stderr = _create_in(capsys, monkeypatch, "owner", repo, lane_id=_NEW)
    assert code == 0, stderr
    assert (first["lane"], first["display_lane"]) == ("lane-01", "lane-01")
    assert (second["lane"], second["display_lane"]) == (_NEW, "lane-02")
    assert second["worktree"] == str(_fixed(repo, "lane-02"))
    assert pathlib.Path(second["record_path"]).name == f"{_NEW}.json"

    settle(first)
    code, deleted, stderr = _invoke(capsys, "delete", "--lane", "lane-01")
    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]
    assert pathlib.Path(second["worktree"]).is_dir()

    code, reused, stderr = _create_in(capsys, monkeypatch, "owner", repo, lane_id=_LATER)
    assert code == 0, stderr
    assert (reused["lane"], reused["display_lane"]) == (_LATER, "lane-01")
    assert reused["worktree"] == str(_fixed(repo, "lane-01"))
    assert reused["branch"] != first["branch"]

    code, resumed, stderr = _create_in(capsys, monkeypatch, "owner", repo)
    assert code == 0, stderr
    assert (resumed["lane"], resumed["display_lane"]) == ("lane-01", "lane-03")
    assert pathlib.Path(resumed["record_path"]).name == "lane-01.json"
    assert json.loads(pathlib.Path(reused["record_path"]).read_text(encoding="utf-8"))["worktree"] == reused["worktree"]


@pytest.mark.cpu_limit(6.0, reason="実Gitで2つのリポジトリに割当を作り、表示番号で1件を回収する。")
def test_display_number_names_one_lane_and_stops_when_ambiguous(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    created = []
    for name, lane_id in (("first", _NEW), ("second", _LATER)):
        repo = git_repository.init_repository(tmp_path / name, initial_branch="main", commit_message="初期状態")
        code, record, stderr = _create_in(capsys, monkeypatch, "owner", repo, lane_id=lane_id)
        assert code == 0 and record["display_lane"] == "lane-01", stderr
        settle(record)
        created.append((repo, record))
    (first_repo, first), (_, second) = created

    code, _, stderr = _invoke(capsys, "delete", "--lane", "lane-01")
    assert code == 2 and first["record_path"] in stderr and second["record_path"] in stderr
    assert "--record" in stderr
    code, _, stderr = _invoke(capsys, "submit", "--check-only", "--lane", "lane-01")
    assert code == 2 and first["record_path"] in stderr and "--repo" in stderr and "--record" not in stderr
    assert all(pathlib.Path(record["record_path"]).is_file() for _, record in created)

    code, deleted, stderr = _invoke(capsys, "delete", "--lane", "lane-01", "--repo", str(first_repo))
    assert code == 0 and deleted["removed"] == [_NEW], stderr
    assert pathlib.Path(second["record_path"]).is_file()


@pytest.mark.cpu_limit(6.0, reason="実Gitで割当を中断し、空いた番号に作った割当を番号で指定する。")
def test_display_number_names_the_lane_using_it_after_a_suspension(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    allow_lanes(monkeypatch, 1)
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    code, suspended, stderr = _create_in(capsys, monkeypatch, "owner", repo, lane_id=_NEW)
    assert code == 0, stderr
    suspended_path = partially_integrated(suspended)
    for _ in range(2):
        code, result, stderr = _invoke(capsys, "delete", "--suspend", "--lane", "lane-01", "--repo", str(repo))
        assert code == 0 and result["recovered"][0]["record_path"] == str(suspended_path), stderr
    before = suspended_path.read_bytes()

    code, current, stderr = _create_in(capsys, monkeypatch, "owner", repo, lane_id=_LATER)
    assert code == 0 and current["display_lane"] == suspended["display_lane"] == "lane-01", stderr
    assert lane_records.find_lane("lane-01", None) == pathlib.Path(current["record_path"])
    assert lane_records.find_lane(_NEW, repo) == suspended_path

    settle(current)
    code, deleted, stderr = _invoke(capsys, "delete", "--lane", "lane-01", "--repo", str(repo))
    assert code == 0 and deleted["removed"] == [_LATER], stderr
    assert suspended_path.read_bytes() == before
    assert git_repository.git_output(repo, "branch", "--list", suspended["branch"], "--format=%(refname:short)")


def test_allocation_id_wins_over_the_same_display_number(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lane_records, "lanes_root", lambda: tmp_path)
    monkeypatch.setattr("agent_toolkit._atk.wi.assignments.lanes_root", lambda: tmp_path)
    directory = tmp_path / "target"
    directory.mkdir()
    for lane_id, display in (("lane-01", "lane-02"), (_NEW, "lane-01")):
        (directory / f"{lane_id}.json").write_text(json.dumps({"lane": lane_id, "display_lane": display}), encoding="utf-8")
    assert lane_records.find_lane("lane-01", None) == directory / "lane-01.json"
    assert lane_records.find_lane("lane-02", None) == directory / "lane-01.json"
    with pytest.raises(ValueError, match="登録が無い"):
        lane_records.find_lane("lane-03", None)


def test_new_allocation_rejects_explicit_worktree(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    code, _result, stderr = _create_in(capsys, monkeypatch, "owner", repo, "--worktree", str(tmp_path / "wt"), lane_id=_NEW)
    assert code != 0 and "--worktree" in stderr


@pytest.mark.cpu_limit(4.0, reason="実Gitで2件の同時作成を1回通す。所有スレッド合計CPUのLinux観測最大1.5秒。")
def test_concurrent_new_allocations_never_share_a_number(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(lane_records.SESSION_ENV, "owner")
    allow_lanes(monkeypatch, 2)
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    choosing = threading.Lock()
    entered = threading.Event()
    rival_stopped = threading.Event()
    acquire_lock = file_lock.acquire_lock
    original = lane_create._free_slot
    results: dict[str, dict[str, object]] = {}
    errors: list[BaseException] = []

    def racing_free_slot(
        repo: pathlib.Path,
        scope: str | None,
        occupied: dict[str, str],
        prefix: str,
        numbers: range,
        *,
        same_kind: list[str] | None = None,
    ) -> tuple[str, pathlib.Path]:
        chosen = original(repo, scope, occupied, prefix, numbers, same_kind=same_kind)
        with choosing:
            first = not entered.is_set()
            entered.set()
        if first:
            rival_stopped.wait()
        else:
            rival_stopped.set()
        return chosen

    def observe_contention(stream: typing.IO[str]) -> None:
        try:
            acquire_lock(stream, blocking=False)
        except OSError:
            rival_stopped.set()
            acquire_lock(stream)

    monkeypatch.setattr(
        lane_records,
        "file_lock",
        types.SimpleNamespace(acquire_lock=observe_contention, release_lock=file_lock.release_lock),
    )
    monkeypatch.setattr(lane_create, "_free_slot", racing_free_slot)

    def run(lane: str, session: str) -> None:
        import argparse

        args = argparse.Namespace(
            repo=repo,
            base_branch="main",
            lane=lane,
            branch=None,
            worktree=None,
            wi=[lane_wi(lane)],
            commands_file=None,
            timeout=lane_records.TIMEOUT,
        )
        try:
            results[lane] = lane_create.create(args, frozenset({session}))
        except BaseException as error:  # noqa: BLE001  # 試験のスレッド。失敗を集めて主スレッドで検証する
            errors.append(error)

    threads = [threading.Thread(target=run, args=(lane, f"owner-{index}")) for index, lane in enumerate((_NEW, _LATER))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not errors, errors
    assert {results[_NEW]["display_lane"], results[_LATER]["display_lane"]} == {"lane-01", "lane-02"}
