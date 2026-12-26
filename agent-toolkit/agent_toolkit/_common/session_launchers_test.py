import json
import os
import pathlib
import types
from collections.abc import Iterator
from typing import Any

import pytest

from agent_toolkit._common import agents_db, session_launchers


def _write_record(state_root: pathlib.Path, session_id: str, payload: Any) -> None:
    directory = session_launchers.registry_directory(state_root)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{session_id}.json").write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize(
    ("value", "valid"), [("abc-DEF_09", True), ("abc\n", False), ("\nabc", False), ("a b", False), ("", False), (None, False)]
)
def test_valid_launcher_rejects_anything_but_plain_session_ids(value: object, valid: bool) -> None:
    assert (session_launchers.valid_launcher(value) is not None) is valid


def test_launcher_reader_ignores_session_id_with_trailing_newline(tmp_path: pathlib.Path) -> None:
    _write_record(tmp_path, "abc\n", {session_launchers.LAUNCHER_KEY: "launcher"})

    assert session_launchers.launcher_reader(tmp_path)("abc\n") is None


def test_launcher_reader_returns_recorded_launcher(tmp_path: pathlib.Path) -> None:
    _write_record(tmp_path, "child", {session_launchers.LAUNCHER_KEY: "parent"})
    _write_record(tmp_path, "invalid", {session_launchers.LAUNCHER_KEY: "../parent"})

    read = session_launchers.launcher_reader(tmp_path)

    assert read("child") == "parent"
    assert read("invalid") is None
    assert read("missing") is None
    assert read("../child") is None


def test_launcher_reader_without_registry_returns_none(tmp_path: pathlib.Path) -> None:
    assert session_launchers.launcher_reader(None)("child") is None
    assert session_launchers.launcher_reader(tmp_path)("child") is None


class _FailingScandir:
    def __init__(self) -> None:
        self.closed = False

    def __enter__(self) -> _FailingScandir:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def __iter__(self) -> Iterator[os.DirEntry[str]]:
        raise OSError("列挙中の失敗")

    def close(self) -> None:
        self.closed = True


def test_launcher_reader_closes_scandir_on_enumeration_failure(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_record(tmp_path, "child", {session_launchers.LAUNCHER_KEY: "parent"})
    iterator = _FailingScandir()
    monkeypatch.setattr(session_launchers.os, "scandir", lambda _path: iterator)

    read = session_launchers.launcher_reader(tmp_path)

    assert iterator.closed
    assert read("child") is None


def test_record_without_launcher_falls_back_to_the_agents_database(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_record(tmp_path, "child", {"version": 3})
    launched = types.SimpleNamespace(launcher="parent", conversations=("child",))
    monkeypatch.setattr(agents_db, "launched", lambda _root: [launched])
    assert session_launchers.launcher_reader(tmp_path)("child") == "parent"


def test_launcher_of_ignores_records_of_invalid_session_ids(tmp_path: pathlib.Path) -> None:
    _write_record(tmp_path, "child", {session_launchers.LAUNCHER_KEY: "parent"})
    (tmp_path / "agents-server" / "outside.json").write_text(
        json.dumps({session_launchers.LAUNCHER_KEY: "parent"}), encoding="utf-8"
    )
    assert session_launchers.launcher_of("child", state_root=tmp_path) == "parent"
    assert session_launchers.launcher_of("../outside", state_root=tmp_path) is None
