from __future__ import annotations

import json
import pathlib
import typing

import pytest

from agent_toolkit._atk import glatasks, publisher
from agent_toolkit._atk.loop import glatasks_cli, glatasks_request, periodic, runner
from agent_toolkit._atk.loop_state import drain, publication_scope, state_file
from agent_toolkit._common import file_lock

_HERE = publisher.Publisher("here", "eco", "Linux")


class _Place:
    def __init__(self, directory: pathlib.Path) -> None:
        self.directory = directory
        self.tasks: list[str] = []
        self.error: glatasks.GlatasksError | None = None
        self.asked = 0

    def list_open_tasks(self, _url: str, list_name: str) -> dict[str, typing.Any]:
        self.asked += 1
        if self.error is not None:
            raise self.error
        tasks = [
            {
                "id": index,
                "status": status.removesuffix("-waiting"),
                "text": f"タスク{index}",
                "waits_for_material": status.endswith("-waiting"),
            }
            for index, status in enumerate(self.tasks)
        ]
        return {"list_name": list_name, "list_id": 1, "count": len(tasks), "tasks": tasks}

    def state(self, **values: object) -> None:
        (self.directory / state_file.NAME).write_text(json.dumps(values), encoding="utf-8")

    @property
    def untouched(self) -> bool:
        return glatasks_request.read(self.directory) is None and periodic.read(self.directory) == {}


@pytest.fixture(name="place")
def _place(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> _Place:
    place = _Place(tmp_path)
    monkeypatch.setattr(runner, "root", lambda: tmp_path)
    monkeypatch.setattr(state_file, "is_running", lambda _directory: True)
    monkeypatch.setattr(publisher, "here", lambda: _HERE)
    monkeypatch.setattr(publisher, "registered", lambda: [_HERE])
    monkeypatch.setattr(glatasks, "configured_settings", lambda: ("https://tasks.example.com", "AI依頼"))
    monkeypatch.setattr(glatasks, "list_open_tasks", place.list_open_tasks)
    return place


@pytest.mark.parametrize(
    ("tasks", "message"),
    [
        ([], "未完了のタスクはない"),
        (["running"], "取り込み中が1件"),
        (["active-waiting", "running-waiting"], "未着手のタスクはない（取り込み中が1件、資料待ちが1件）"),
    ],
)
def test_nothing_to_start_is_recorded_without_waking_the_orchestrator(
    place: _Place, capsys: pytest.CaptureFixture[str], tasks: list[str], message: str
) -> None:
    place.tasks = tasks
    assert glatasks_cli.cmd_glatasks() == 0
    assert message in capsys.readouterr().out
    assert glatasks_request.read(place.directory) is None and "glatasks" in periodic.read(place.directory)


def test_unstarted_tasks_are_handed_over_only_once(place: _Place, capsys: pytest.CaptureFixture[str]) -> None:
    place.tasks = ["active", "active", "running", "active-waiting"]
    assert glatasks_cli.cmd_glatasks() == 0
    assert "未着手のタスク2件（ほかに取り込み中が1件、資料待ちが1件）をオーケストレーターへ渡した" in capsys.readouterr().out
    request = glatasks_request.read(place.directory)
    assert request is not None and "タスク1" in request.text
    assert "未完了タスクが3件ある（未着手2件、処理中1件）。ほかに資料待ちが1件あり、着手しない" in request.text

    assert glatasks_cli.cmd_glatasks() == 0
    assert "既に求めてあり" in capsys.readouterr().out
    assert place.asked == 1 and glatasks_request.read(place.directory) == request


@pytest.mark.parametrize(
    ("state", "message"),
    [
        ({"pending": [{"id": "x", "periodic": "glatasks"}]}, "既に求めてあり"),
        ({"periodic_runs": {"glatasks": {"id": "x"}}}, "照会している途中"),
    ],
)
def test_the_periodic_round_in_progress_is_not_repeated(
    place: _Place, capsys: pytest.CaptureFixture[str], state: dict[str, object], message: str
) -> None:
    place.state(**state)
    assert glatasks_cli.cmd_glatasks() == 0
    assert message in capsys.readouterr().out and place.asked == 0 and place.untouched


def test_a_press_during_another_query_starts_nothing(place: _Place, capsys: pytest.CaptureFixture[str]) -> None:
    with (place.directory / "glatasks.lock").open("a+b") as handle:
        file_lock.acquire_lock(handle)
        assert glatasks_cli.cmd_glatasks() == 0
        file_lock.release_lock(handle)
    assert "照会している途中" in capsys.readouterr().out and place.asked == 0


@pytest.mark.parametrize(
    ("error", "code", "action"),
    [
        (glatasks.GlatasksAuthError("未連携"), 2, "eco@here (Linux)のatk serveの設定画面"),
        (glatasks.GlatasksError("接続できない"), 1, "GLATasksへの接続を確かめて"),
    ],
)
def test_a_failed_query_is_explained_and_not_recorded(
    place: _Place, capsys: pytest.CaptureFixture[str], error: glatasks.GlatasksError, code: int, action: str
) -> None:
    place.error = error
    assert glatasks_cli.cmd_glatasks() == code
    shown = capsys.readouterr().err
    assert str(error) in shown and action in shown and place.untouched


@pytest.mark.parametrize("kind", ["unconfigured", "elsewhere", "stopped", "stopping", "draining"])
def test_a_place_that_cannot_start_says_why(
    place: _Place, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    expected = {
        "unconfigured": "未設定",
        "elsewhere": "公開担当の場所（aki@far (Linux)）だけが行う",
        "stopped": "止まっている",
        "stopping": "停止を求められている",
        "draining": "--resume",
    }[kind]
    if kind == "unconfigured":
        monkeypatch.setattr(glatasks, "configured_settings", lambda: ("https://tasks.example.com", ""))
    elif kind == "elsewhere":
        monkeypatch.setattr(publisher, "registered", lambda: [publisher.Publisher("far", "aki", "Linux"), _HERE])
    elif kind == "stopped":
        monkeypatch.setattr(state_file, "is_running", lambda _directory: False)
    elif kind == "stopping":
        (place.directory / "stop.json").write_text("{}", encoding="utf-8")
    else:
        drain.request(place.directory, 1.0, ())
    assert publication_scope.publishing_place() is (kind != "elsewhere")
    assert glatasks_cli.cmd_glatasks() == 2
    assert expected in capsys.readouterr().err and place.asked == 0 and place.untouched
