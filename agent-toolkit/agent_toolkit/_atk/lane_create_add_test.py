from __future__ import annotations

import json
import pathlib
from unittest.mock import Mock

import pytest

from agent_toolkit._atk import lane, lane_create, lane_records, lane_submit, lane_workers
from agent_toolkit._common import connection_limit
from agent_toolkit._testing import git_repository, lane_support, wi_entry_files
from agent_toolkit._testing.lane_integration_support import _integration_args
from agent_toolkit._testing.lane_support import _invoke

pytestmark = [pytest.mark.usefixtures("own_process_tree"), pytest.mark.usefixtures("leaf_git_commands")]

_LANE = "lane-20261207-100000-001"
_DONE = "20261207-100000-001.md"
_PENDING = "20261207-100000-002.md"
_ADDED = "20261207-100000-003.md"


def _create(capsys: pytest.CaptureFixture[str], repo: pathlib.Path, lane_id: str, *wis: str) -> tuple[int, dict, str]:
    arguments = [argument for name in wis for argument in ("--wi", name)]
    return _invoke(capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", lane_id, *arguments)


def _stored(record: dict) -> dict:
    return json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))


def _edit(record: dict, **values: object) -> None:
    path = pathlib.Path(record["record_path"])
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored.update(values)
    lane_records.save(path, stored)


def _integrate(
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
    repo: pathlib.Path,
    record: dict,
    head: str,
    wis: list[str],
    processed: list[str],
) -> tuple[int, dict, str]:
    for name in processed:
        wi_entry_files.entry_path(tmp_path / "notes", name, state="adopted").write_text(
            "---\ntype: awi\nstate: adopted\n---\n\n# 終えたWI\n", encoding="utf-8"
        )
    left = [option for name in wis if name not in processed for option in ("--leave", name)]
    return _invoke(capsys, *_integration_args(record, repo, head, *left))


def _ready_lane(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], phase: str | None
) -> tuple[pathlib.Path, dict, str]:
    monkeypatch.setenv(lane.SESSION_ENV, "owner")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(tmp_path / "notes"))
    lane_support.allow_lanes(monkeypatch, 2)
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    code, created, stderr = _create(capsys, repo, _LANE, _DONE, _PENDING)
    assert code == 0, stderr
    worktree = pathlib.Path(created["worktree"])
    if phase == "finalized":
        (worktree / "done.txt").write_text("取り込んだ成果\n", encoding="utf-8")
        integrated = git_repository.commit_all(worktree, "取り込んだ成果")
        code, result, stderr = _integrate(capsys, tmp_path, repo, created, integrated, [_DONE, _PENDING], [_DONE])
        assert code == 0 and result["phase"] == "finalized", stderr
        git_repository.run_git(repo, "remote", "add", "origin", "https://github.com/test/repo.git")
        git_repository.run_git(repo, "update-ref", "refs/remotes/origin/main", integrated)
    elif phase is not None:
        _edit(created, integration={"phase": phase})
    (worktree / "pending.txt").write_text("取り込みを待つ成果\n", encoding="utf-8")
    head = git_repository.commit_all(worktree, "取り込みを待つ成果")
    return repo, created, head


def test_failed_reuse_keeps_wis_and_the_wi_can_go_to_another_lane(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, created, _head = _ready_lane(tmp_path, monkeypatch, capsys, "finalized")
    before = _stored(created)

    code, _result, stderr = _create(capsys, repo, _LANE, _ADDED)

    assert code == 2
    assert "fast-forwardで対応付けられない" in stderr
    assert "既存の割当（2件）を全て--wiへ含めて足す" in stderr
    assert _stored(created)["wis"] == before["wis"] == [_DONE, _PENDING]
    code, other, stderr = _create(capsys, repo, "lane-20261207-100000-003", _ADDED)
    assert code == 0, stderr
    assert other["wis"] == [_ADDED]


@pytest.mark.parametrize("phase", [None, "finalized"])
def test_adding_wis_to_a_lane_waiting_for_integration_keeps_branch_and_integration(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], phase: str | None
) -> None:
    repo, created, head = _ready_lane(tmp_path, monkeypatch, capsys, phase)
    worktree = pathlib.Path(created["worktree"])
    before = _stored(created)

    code, result, stderr = _create(capsys, repo, _LANE, _DONE, _PENDING, _ADDED)

    assert code == 0, stderr
    assert result["reused"]
    after = _stored(created)
    assert after["wis"] == [_DONE, _PENDING, _ADDED]
    assert after.get("integration") == before.get("integration")
    assert {key: value for key, value in after.items() if key != "wis"} == {
        key: value for key, value in before.items() if key != "wis"
    }
    assert git_repository.git_output(worktree, "rev-parse", "HEAD").strip() == head

    code, integrated, stderr = _integrate(capsys, tmp_path, repo, created, head, after["wis"], [_PENDING])
    assert code == 0 and integrated["phase"] == "finalized", stderr
    assert lane_records.is_ancestor(repo, head, "main")
    final = _stored(created)
    assert _ADDED in final["wis"]
    assert _ADDED not in final["treatments"]
    assert _ADDED in lane_records.allocation(final)["lane_wis"]


@pytest.mark.parametrize("phase", ["prepared", "merging", "verified", "git-integrated"])
@pytest.mark.parametrize(
    ("wis", "with_commands"),
    [
        ((_DONE, _PENDING, _ADDED), False),
        ((_DONE, _PENDING, _ADDED), True),
        ((_PENDING,), False),
        ((_PENDING, _ADDED), False),
    ],
    ids=["add", "add-with-commands", "shrink", "replace"],
)
def test_changing_wis_during_integration_fails_without_changes(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    phase: str,
    wis: tuple[str, ...],
    with_commands: bool,
) -> None:
    repo, created, _head = _ready_lane(tmp_path, monkeypatch, capsys, phase)
    before = pathlib.Path(created["record_path"]).read_bytes()
    commands = tmp_path / "commands.json"
    commands.write_text("{}", encoding="utf-8")
    options = ("--commands-file", str(commands)) if with_commands else ()
    names = [argument for name in wis for argument in ("--wi", name)]

    code, _result, stderr = _invoke(
        capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", _LANE, *names, *options
    )

    assert code == 2
    assert f"取り込みの途中（{phase}）" in stderr and "取り込みの完了後" in stderr
    assert pathlib.Path(created["record_path"]).read_bytes() == before


def test_narrowing_wis_keeps_the_reuse_path(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, created, _head = _ready_lane(tmp_path, monkeypatch, capsys, "finalized")
    before = _stored(created)
    assert _DONE in before["treatments"]

    code, _result, stderr = _create(capsys, repo, _LANE, _PENDING)

    assert code == 2 and "fast-forwardで対応付けられない" in stderr
    assert _stored(created) == before


def test_a_returned_wi_removed_from_the_lane_is_unsettled_when_added_again(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, created, _head = _ready_lane(tmp_path, monkeypatch, capsys, None)
    _edit(created, treatments={_DONE: "return"})

    code, _result, stderr = _create(capsys, repo, _LANE, _PENDING)
    assert code == 0, stderr
    code, _result, stderr = _create(capsys, repo, _LANE, _DONE, _PENDING)

    assert code == 0, stderr
    assert lane_records.allocation(_stored(created))["remaining_wis"] == [_DONE, _PENDING]


def test_lane_started_from_a_removed_selection_file_continues_with_registered_wis(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, created, head = _ready_lane(tmp_path, monkeypatch, capsys, None)
    _edit(created, selection_file=str(tmp_path / "pick-wi.yaml"))

    code, result, stderr = _create(capsys, repo, _LANE, _DONE, _PENDING, _ADDED)

    assert code == 0 and result["reused"], stderr
    notices = [line for line in stderr.splitlines() if "選定の記録ファイルで始めたレーン" in line]
    assert len(notices) == 1 and _LANE in notices[0] and "登録の割当のWIで続ける" in notices[0]
    stored = _stored(created)
    assert stored["wis"] == [_DONE, _PENDING, _ADDED] and "selection_file" not in stored
    code, _result, stderr = _create(capsys, repo, _LANE, _DONE, _PENDING, _ADDED)
    assert code == 0 and "選定の記録ファイル" not in stderr, stderr

    _edit(created, selection_file=str(tmp_path / "pick-wi.yaml"))
    wis = [_DONE, _PENDING, _ADDED]
    code, integrated, stderr = _integrate(capsys, tmp_path, repo, created, head, wis, wis)
    assert code == 0 and integrated["phase"] == "finalized", stderr
    assert "選定の記録ファイルで始めたレーン" in stderr
    assert "selection_file" not in _stored(created)
    code, deleted, stderr = _invoke(capsys, "delete", "--lane", _LANE)
    assert code == 0 and deleted["removed"] == [_LANE], stderr


def test_surplus_lane_keeps_its_product_and_an_ordinary_lane_never_becomes_one(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, ordinary, _head = _ready_lane(tmp_path, monkeypatch, capsys, None)
    assert "subscription_only" not in _stored(ordinary)
    surplus = "lane-20261207-100000-003"
    limited = ("--subscription-only", "claude")

    def create(lane_id: str, wis: tuple[str, ...], *options: str) -> tuple[int, dict, str]:
        names = [argument for name in wis for argument in ("--wi", name)]
        return _invoke(capsys, "create", "--repo", str(repo), "--base-branch", "main", "--lane", lane_id, *names, *options)

    code, created, stderr = create(surplus, (_ADDED,), *limited)
    assert code == 0 and created["subscription_only"] == "claude", stderr
    more = "20261207-100000-004.md"
    code, _result, stderr = create(surplus, (_ADDED, more))
    assert code == 0 and _stored(created)["subscription_only"] == "claude", stderr
    assert _stored(created)["wis"] == [_ADDED, more]

    before = _stored(ordinary)
    code, _result, stderr = create(_LANE, (*before["wis"], "20261207-100000-005.md"), *limited)
    assert code == 2 and "後から付けられない" in stderr
    assert _stored(ordinary) == before


def test_a_surplus_lane_continues_with_another_product_only_after_its_worker_stopped(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _ordinary, _head = _ready_lane(tmp_path, monkeypatch, capsys, None)
    lane_id = "lane-20261207-100000-003"

    def create(engine: str) -> tuple[int, dict, str]:
        return _invoke(
            capsys,
            *("create", "--repo", str(repo), "--base-branch", "main", "--lane", lane_id),
            *("--wi", _ADDED, "--subscription-only", engine),
        )

    code, created, stderr = create("codex")
    assert code == 0, stderr
    worktree = pathlib.Path(created["worktree"])
    (worktree / "done.txt").write_text("前の製品で進めた成果\n", encoding="utf-8")
    head = git_repository.commit_all(worktree, "前の製品で進めた成果")
    (worktree / "draft.txt").write_text("コミット前の続き\n", encoding="utf-8")
    before = _stored(created)

    with lane_workers.reserve(lane_workers.Lane(pathlib.Path(created["record_path"]), created)):
        code, _result, stderr = create("claude")
    assert code == 2 and "同じレーンの担当は1人に限る" in stderr
    assert _stored(created) == before

    code, moved, stderr = create("claude")
    assert code == 0 and moved["subscription_only"] == _stored(created)["subscription_only"] == "claude", stderr
    assert (moved["worktree"], moved["branch"]) == (created["worktree"], created["branch"])
    assert git_repository.run_git(worktree, "rev-parse", "HEAD").stdout.strip() == head
    assert (worktree / "draft.txt").read_text(encoding="utf-8") == "コミット前の続き\n"


def test_changing_the_product_keeps_pending_work_after_a_partial_integration_and_is_undone_on_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, created, head = _ready_lane(tmp_path, monkeypatch, capsys, "finalized")
    _edit(created, subscription_only="codex")
    worktree = pathlib.Path(created["worktree"])
    (worktree / "draft.txt").write_text("コミット前の続き\n", encoding="utf-8")
    before = _stored(created)
    command = ("create", "--repo", str(repo), "--base-branch", "main", "--lane", _LANE)
    command += ("--wi", _DONE, "--wi", _PENDING, "--subscription-only", "claude")
    monkeypatch.setenv(connection_limit.ENV, "claude:subscription")

    with monkeypatch.context() as patch:
        patch.setattr(lane_create, "_claim", Mock(side_effect=ValueError("着手できない")))
        code, _result, stderr = _invoke(capsys, *command)
    assert code == 2 and "着手できない" in stderr
    assert _stored(created)["subscription_only"] == before["subscription_only"] == "codex"

    code, moved, stderr = _invoke(capsys, *command)
    assert code == 0 and moved["subscription_only"] == _stored(created)["subscription_only"] == "claude", stderr
    assert git_repository.git_output(worktree, "rev-parse", "HEAD").strip() == head
    assert (worktree / "draft.txt").is_file()

    clear = ("create", "--repo", str(repo), "--base-branch", "main", "--lane", _LANE)
    clear += ("--wi", _DONE, "--wi", _PENDING, "--subscription-only", "none")
    code, cleared, stderr = _invoke(capsys, *clear)
    assert code == 0 and "subscription_only" not in cleared and "subscription_only" not in _stored(created), stderr
    assert git_repository.git_output(worktree, "rev-parse", "HEAD").strip() == head
    assert (worktree / "draft.txt").is_file()


def test_adding_a_wi_during_a_submission_ends_at_once_and_works_afterwards(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, created, _head = _ready_lane(tmp_path, monkeypatch, capsys, None)
    before = _stored(created)
    added: list[tuple[int, dict, str]] = []

    def verifying(*_args: object) -> dict:
        added.append(_create(capsys, repo, _LANE, _DONE, _PENDING, _ADDED))
        raise ValueError("検証の途中で終えた")

    with monkeypatch.context() as patch:
        patch.setattr(lane_submit, "_submit", verifying)
        _invoke(capsys, "submit", "--lane", _LANE, "--repo", str(repo))
    [(code, _result, stderr)] = added
    assert code == 2 and "`atk lane submit`（PID " in stderr and "同じコマンドを再実行する" in stderr, stderr
    assert _stored(created) == before

    code, result, stderr = _create(capsys, repo, _LANE, _DONE, _PENDING, _ADDED)
    assert code == 0 and result["reused"], stderr
    assert _stored(created)["wis"] == [_DONE, _PENDING, _ADDED]
