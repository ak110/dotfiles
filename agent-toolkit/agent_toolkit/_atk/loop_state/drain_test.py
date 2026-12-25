from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import types
import typing
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import lane_claims_test as claims
from agent_toolkit._atk import lane_run, place, publisher
from agent_toolkit._atk.loop import cli, drain_remains, periodic_commands, runner, scheduled_release, snapshot, snapshot_format
from agent_toolkit._atk.loop_state import drain, orchestrator_identity, publication_scope, service, state_file
from agent_toolkit._common import agents_db, session_launchers, session_registry
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.runner_support import add_child, add_failed_start
from agent_toolkit._testing.wi_entry_files import write_awi

_notes = claims._notes  # noqa: SLF001
_repo = claims._repo  # noqa: SLF001
_FIRST, _SECOND = claims._FIRST, claims._SECOND  # noqa: SLF001


@pytest.fixture(name="directory")
def _directory(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    directory = tmp_path / "supervisor"
    directory.mkdir()
    state = {"supervisor_id": "parent", "orchestrator": "orc", "orchestrators": [{"session_id": "orc"}]}
    (directory / "state.json").write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(runner, "root", lambda: directory)
    monkeypatch.setattr(orchestrator_identity, "supervisor_directory", lambda: directory)
    monkeypatch.setattr(state_file, "is_running", lambda _directory: True)
    monkeypatch.setattr(publication_scope, "repositories", dict)
    return directory


def _stop(**given: bool) -> int:
    return cli.cmd_stop(argparse.Namespace(**{"drain": False, "resume": False, **given}))


def test_drain_is_requested_shown_and_resumed(
    directory: pathlib.Path, notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    del notes
    claims._converse(monkeypatch, "human")  # noqa: SLF001
    monkeypatch.setattr(publication_scope, "repositories", lambda: {"example.test/a": {}, "example.test/b": {}})
    monkeypatch.setattr(
        publisher, "get_publisher", lambda repo: publisher.here() if repo.endswith("a") else place.Place("other", "u")
    )
    assert _stop(drain=True) == 0
    told = capsys.readouterr().out
    assert str(place.current()) in told and "example.test/a" in told and "example.test/b" not in told
    assert _stop(drain=True) == 0 and "既に終了待ち" in capsys.readouterr().out

    record = drain.read(directory)
    assert record is not None
    observed = {"at": record.at, "checked_at": 1.0, "workers": 2, "working": ["担当"], "judgments": [], "own": []}
    assert cli.drain_line(directory, {}) is not None and "確認中" in str(cli.drain_line(directory, {}))
    assert "残りの担当 2件。待っている理由: 担当" in str(cli.drain_line(directory, {"drain": observed}))

    assert _stop(resume=True) == 0 and drain.read(directory) is None
    assert _stop(resume=True) == 0 and "何も変えなかった" in capsys.readouterr().out


def test_drain_of_a_stopped_place_leaves_no_record(
    directory: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    claims._converse(monkeypatch, "human")  # noqa: SLF001
    monkeypatch.setattr(state_file, "is_running", lambda _directory: False)
    assert _stop(drain=True) == 2
    assert "止まっているため" in capsys.readouterr().err
    assert drain.read(directory) is None


@pytest.mark.parametrize(("session", "owner"), [("orc", None), ("worker", "parent")])
def test_the_loop_itself_cannot_change_the_drain(
    directory: pathlib.Path, monkeypatch: pytest.MonkeyPatch, session: str, owner: str | None
) -> None:
    claims._converse(monkeypatch, session, owner=owner)  # noqa: SLF001
    assert _stop(drain=True) == 2 and drain.read(directory) is None
    drain.request(directory, 1.0, ())
    assert _stop(resume=True) == 2 and drain.read(directory) is not None


def test_resume_is_refused_after_the_place_began_to_stop(directory: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    claims._converse(monkeypatch, "human")  # noqa: SLF001
    drain.request(directory, 1.0, ())
    assert drain.mark_stopping(directory, 1.0)
    assert _stop(resume=True) == 1 and drain.read(directory) is not None


@pytest.mark.cpu_limit(3.0, reason="実Gitのレーンと実際のWIファイルで、割り当てと着手の拒否を確かめる。")
@pytest.mark.usefixtures("own_process_tree")
def test_draining_place_refuses_new_lanes_and_unstarted_wis(
    directory: pathlib.Path,
    notes: pathlib.Path,
    repo: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    third, fourth = claims._THIRD, "20261207-100000-004.md"  # noqa: SLF001
    for name in (_FIRST, _SECOND, third, fourth):
        write_awi(notes, name)
    git_repository.commit_all(notes, "WI")
    code, _, stderr = claims._create(capsys, repo, _FIRST, _SECOND)  # noqa: SLF001
    assert code == 0, stderr

    def start(name: str) -> int:
        with pytest.raises(SystemExit) as result:
            atk.main(["wi", "start-processing", name, "--target-repo=github.com/example/repo"])
        assert isinstance(result.value.code, int)
        return result.value.code

    def refused(lane: str, *names: str) -> str:
        wis = [argument for name in names for argument in ("--wi", name)]
        with pytest.raises(SystemExit) as result:
            atk.main(["lane", "create", "--repo", str(repo), "--base-branch", "main", "--lane", lane, *wis])
        assert result.value.code != 0
        return capsys.readouterr().err

    registry = session_registry.registry_directory()
    registry.mkdir(parents=True, exist_ok=True)
    (registry / "worker.json").write_text(json.dumps({session_launchers.LAUNCHER_KEY: "parent"}), encoding="utf-8")
    claims._converse(monkeypatch, "worker", owner="parent")  # noqa: SLF001
    assert start(_FIRST) == 0
    capsys.readouterr()
    started = drain_remains.read_started(directory, notes)
    assert started == {_FIRST}, "割り当てただけのWIは、着手済みに数えない"
    drain.request(directory, 1.0, started)

    assert start(_SECOND) != 0 and "未着手のWIに着手しない" in capsys.readouterr().err
    assert start(_FIRST) == 0

    claims._converse(monkeypatch, "parent")  # noqa: SLF001
    stderr = refused(claims._LANE, _FIRST, _SECOND, third)  # noqa: SLF001
    assert "終了待ち" in stderr and third in stderr
    code, narrowed, stderr = claims._create(capsys, repo, _FIRST)  # noqa: SLF001
    assert code == 0, stderr
    assert narrowed["returned_wis"] == [_SECOND]
    assert "新しいレーンを作らない" in refused("lane-20261207-100000-002", _SECOND)

    claims._converse(monkeypatch, "human")  # noqa: SLF001
    assert start(fourth) == 0, "人の会話は対象にしない"


@pytest.mark.cpu_limit(3.0, reason="実Gitのレーンと実際のWIファイルで、新しいレーンの拒否を確かめる。")
@pytest.mark.usefixtures("own_process_tree")
def test_requested_stop_refuses_only_new_lanes_of_the_loop(
    directory: pathlib.Path,
    notes: pathlib.Path,
    repo: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_awi(notes, _FIRST)
    write_awi(notes, _SECOND)
    git_repository.commit_all(notes, "WI")
    claims._converse(monkeypatch, "parent")  # noqa: SLF001
    code, _, stderr = claims._create(capsys, repo, _FIRST)  # noqa: SLF001
    assert code == 0, stderr
    (directory / "stop.json").write_text("{}", encoding="utf-8")
    new = [
        "lane",
        "create",
        "--repo",
        str(repo),
        "--base-branch",
        "main",
        "--lane",
        "lane-20261207-100000-002",
        "--wi",
        _SECOND,
    ]
    with pytest.raises(SystemExit) as result:
        atk.main(new)
    assert result.value.code != 0 and "停止を求められている" in capsys.readouterr().err
    code, _, stderr = claims._create(capsys, repo, _FIRST)  # noqa: SLF001
    assert code == 0, f"既存のレーンの同じ引数の再実行は通す: {stderr}"

    claims._converse(monkeypatch, "human")  # noqa: SLF001
    with pytest.raises(SystemExit) as result:
        atk.main(new)
    assert result.value.code == 0, "人の会話は対象にしない"


@pytest.mark.cpu_limit(3.0, reason="実Gitのレーンと実際のWIファイルで、残る仕事を集める。")
@pytest.mark.usefixtures("own_process_tree")
def test_remaining_work_is_collected_and_unknown_parts_are_not_read_as_done(
    directory: pathlib.Path,
    notes: pathlib.Path,
    repo: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_awi(notes, _FIRST)
    write_awi(notes, _SECOND)
    git_repository.commit_all(notes, "WI")
    code, _, stderr = claims._create(capsys, repo, _FIRST)  # noqa: SLF001
    assert code == 0, stderr
    claims._converse(monkeypatch, "human")  # noqa: SLF001
    with pytest.raises(SystemExit):
        atk.main(["wi", "start-processing", _SECOND, "--target-repo=github.com/example/repo"])
    sessions: list[dict[str, Any]] = [
        {"session_id": "orc", "status": "completed", "label": "オーケストレーター"},
        {"session_id": "w1", "status": "running", "label": "レーン担当"},
        {"session_id": "w2", "status": "completed", "label": "終えた担当", "result_available": True},
        {"session_id": "a2-left", "status": "completed", "label": "残った担当", "result_available": True},
        {"session_id": "a2-refused", "status": "starting", "label": "一覧の後に失敗した担当"},
    ]
    add_child("a2-ended", None, status="completed", label="親", received=True)
    add_child("a2-left", "a2-ended", status="completed", label="残った担当")
    add_failed_start("a2-refused", "a2-ended", label="始まらなかった担当", owner_root="parent")
    ended = agents_db.parents_ended()
    del ended["a2-refused"]
    monkeypatch.setattr(agents_db, "parents_ended", lambda: ended)
    answer = subprocess.CompletedProcess([], 0, json.dumps({"sessions": sessions}), "")
    monkeypatch.setattr(drain_remains.children, "atk", lambda *_args, **_kwargs: answer)
    monkeypatch.setattr(periodic_commands, "unpublished_refs", lambda: ([("repo develop", 2)], {"far": True, "none": False}))
    monkeypatch.setattr(scheduled_release, "active", lambda _directory: ["12:00便"])
    monkeypatch.setattr(lane_run, "is_running", lambda _path, _record: True)
    residents = frozenset({"parent", "orc"})

    remains = drain_remains.collect(directory, notes, "parent", residents)
    assert remains.workers == 1
    assert remains.working == (
        "動いている担当: レーン担当",
        next(line for line in remains.working if line.startswith("動いているlane-run")),
        "進行中の定時便: 12:00便",
        "未pushの変更を照会できない: far",
    )
    assert remains.judgments == (
        "未回収の結果: 終えた担当（w2）",
        "未回収の結果: 残った担当（a2-left）。起動した担当が終了しているので、"
        "`atk agents transfer-ownership --predecessor-session-id a2-ended --session-id a2-left`で引き取る",
        "失敗した起動: 始まらなかった担当（a2-refused）。起動した担当が終了しているので、"
        "`atk agents transfer-ownership --predecessor-session-id a2-ended --session-id a2-refused`で引き取る",
        f"処理中のWI: {_FIRST}",
        "未pushの変更: repo develop",
    ), "人の会話が持つWIは数えない"

    monkeypatch.setattr(
        drain_remains.children, "atk", lambda *_args, **_kwargs: subprocess.CompletedProcess([], 1, "", "接続できない")
    )
    unknown = drain_remains.collect(directory, notes, "parent", residents)
    assert unknown.workers is None and unknown.working[0].startswith("担当を照会できない")


@pytest.mark.parametrize(
    ("stopping", "in_service", "kept"), [(False, False, True), (False, True, True), (True, True, True), (True, False, False)]
)
def test_restart_continues_the_drain_and_a_user_start_after_the_stop_clears_it(
    directory: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stopping: bool, in_service: bool, kept: bool
) -> None:
    drain.request(directory, 1.0, {"a.md"})
    if stopping:
        drain.mark_stopping(directory, 1.0)
    monkeypatch.setattr(service, "in_service", lambda _pid: in_service)
    runner._Loop._continue_drain(typing.cast(typing.Any, types.SimpleNamespace(directory=directory)))  # noqa: SLF001
    record = drain.read(directory)
    assert (record is not None) == kept
    assert record is None or (not record.stopping and record.started == {"a.md"})


def test_draining_place_does_not_count_neglect(directory: pathlib.Path, notes: pathlib.Path) -> None:
    before = snapshot.collect(directory, notes, now=1_800_000_000.0)
    assert before["supervisor"]["drain"] is None and "終了待ち" not in snapshot_format.format_text(before)
    overdue = {row["job"] for row in before["supervisor"]["overdue_periodic"] or []}
    drain.request(directory, 1.0, ())

    data = snapshot.collect(directory, notes, now=1_800_000_000.0)
    text = snapshot_format.format_text(data)
    assert data["neglect"] is None and before["neglect"] is not None
    assert "終了待ち: 新しい仕事を受け付けない" in text and "放置された" not in text
    assert not {row["job"] for row in data["supervisor"]["overdue_periodic"] or []} & {"queue", "glatasks", "alerts"}, overdue
