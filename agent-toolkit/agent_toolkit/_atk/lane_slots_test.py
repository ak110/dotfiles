from __future__ import annotations

import contextlib
import json
import pathlib
import threading

import pytest
import yaml

from agent_toolkit._atk import lane_create, lane_records
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import _create_in, _fixed, _invoke, allow_lanes

pytestmark = pytest.mark.usefixtures("own_process_tree")

_NEW = "lane-20261201-100000-001"
_LATER = "lane-20261201-110000-001"


def _selection(path: pathlib.Path, states: dict[str, str]) -> None:
    rows = [{"レーン": lane, "統合状態": state} for lane, state in states.items()]
    document = {"選定": [], "レーン上限の候補数": 10 * len(rows), "レーン順序": rows}
    path.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")


@pytest.mark.cpu_limit(
    6.0, reason="実Gitで割当3件の作成・回収・再開を通す最小の状態列。所有thread合計CPUのLinux観測最大2.9秒。"
)
def test_reclaimed_number_goes_to_new_allocation_and_old_allocation_resumes_elsewhere(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    allow_lanes(monkeypatch, 3)
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    selected = tmp_path / "selection.yaml"
    _selection(selected, {"lane-01": "統合済み", _NEW: "未統合", _LATER: "未統合"})

    code, first, stderr = _create_in(capsys, monkeypatch, "owner", repo, selected)
    assert code == 0, stderr
    code, second, stderr = _create_in(capsys, monkeypatch, "owner", repo, selected, lane_id=_NEW)
    assert code == 0, stderr
    assert (first["lane"], first["display_lane"]) == ("lane-01", "lane-01")
    assert (second["lane"], second["display_lane"]) == (_NEW, "lane-02")
    assert second["worktree"] == str(_fixed(repo, "lane-02"))
    assert pathlib.Path(second["record_path"]).name == f"{_NEW}.json"

    code, deleted, stderr = _invoke(capsys, "delete", "--lane", "lane-01")
    assert code == 0, stderr
    assert deleted["removed"] == ["lane-01"]
    assert pathlib.Path(second["worktree"]).is_dir()

    code, reused, stderr = _create_in(capsys, monkeypatch, "owner", repo, selected, lane_id=_LATER)
    assert code == 0, stderr
    assert (reused["lane"], reused["display_lane"]) == (_LATER, "lane-01")
    assert reused["worktree"] == str(_fixed(repo, "lane-01"))
    assert reused["branch"] != first["branch"]

    _selection(selected, {"lane-01": "未統合", _NEW: "未統合", _LATER: "未統合"})
    code, resumed, stderr = _create_in(capsys, monkeypatch, "owner", repo, selected)
    assert code == 0, stderr
    assert (resumed["lane"], resumed["display_lane"]) == ("lane-01", "lane-03")
    assert pathlib.Path(resumed["record_path"]).name == "lane-01.json"
    assert json.loads(pathlib.Path(reused["record_path"]).read_text(encoding="utf-8"))["worktree"] == reused["worktree"]


def test_new_allocation_rejects_explicit_worktree(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    selected = tmp_path / "selection.yaml"
    _selection(selected, {_NEW: "未統合"})
    code, _result, stderr = _create_in(
        capsys, monkeypatch, "owner", repo, selected, "--worktree", str(tmp_path / "wt"), lane_id=_NEW
    )
    assert code != 0 and "--worktree" in stderr


@pytest.mark.cpu_limit(4.0, reason="実Gitで2件の同時作成を1回通す。所有thread合計CPUのLinux観測最大1.5秒。")
def test_concurrent_new_allocations_never_share_a_number(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(lane_records.SESSION_ENV, "owner")
    allow_lanes(monkeypatch, 2)
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    selected = tmp_path / "selection.yaml"
    _selection(selected, {_NEW: "未統合", _LATER: "未統合"})
    barrier = threading.Barrier(2)
    original = lane_create._free_slot
    results: dict[str, dict[str, object]] = {}
    errors: list[BaseException] = []

    def racing_free_slot(
        repo: pathlib.Path, scope: str | None, occupied: dict[str, str], limit: int
    ) -> tuple[str, pathlib.Path]:
        # 排他が無ければ両方が同じ空き番号を見てから登録する時点まで進める。  # pyfltr: allow-comment
        with contextlib.suppress(threading.BrokenBarrierError):
            barrier.wait(timeout=2)
        return original(repo, scope, occupied, limit)

    monkeypatch.setattr(lane_create, "_free_slot", racing_free_slot)

    def run(lane: str, session: str) -> None:
        import argparse  # pylint: disable=import-outside-toplevel

        args = argparse.Namespace(
            repo=repo,
            base_branch="main",
            lane=lane,
            selection_file=selected,
            branch=None,
            worktree=None,
            wi=None,
            commands_file=None,
            timeout=lane_records.TIMEOUT,
        )
        try:
            results[lane] = lane_create.create(args, frozenset({session}))
        except BaseException as error:  # noqa: BLE001  # 試験のthread。失敗を集めて主threadで検証する
            errors.append(error)

    threads = [threading.Thread(target=run, args=(lane, f"owner-{index}")) for index, lane in enumerate((_NEW, _LATER))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not errors, errors
    assert {results[_NEW]["display_lane"], results[_LATER]["display_lane"]} == {"lane-01", "lane-02"}
