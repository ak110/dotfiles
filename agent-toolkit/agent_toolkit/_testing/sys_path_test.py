from __future__ import annotations

import importlib
import pathlib
import sys

import pytest

from agent_toolkit._testing.sys_path import temporary_sys_path


def test_temporary_sys_path_isolates_same_named_modules_and_restores_path(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_a / "dup_probe_mod.py").write_text("SOURCE = 'a'\n", encoding="utf-8")
    (dir_a / "only_in_a_probe.py").write_text("OK = True\n", encoding="utf-8")
    (dir_b / "dup_probe_mod.py").write_text("SOURCE = 'b'\n", encoding="utf-8")
    monkeypatch.setattr(sys, "path", list(sys.path))

    try:
        with temporary_sys_path(dir_a):
            mod_a = importlib.import_module("dup_probe_mod")
            assert mod_a.SOURCE == "a"
        assert str(dir_a) not in sys.path
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module("only_in_a_probe")

        sys.modules.pop("dup_probe_mod", None)
        with temporary_sys_path(dir_b):
            mod_b = importlib.import_module("dup_probe_mod")
            assert mod_b.SOURCE == "b"
        assert str(dir_b) not in sys.path
    finally:
        sys.modules.pop("dup_probe_mod", None)
        sys.modules.pop("only_in_a_probe", None)


def test_temporary_sys_path_removes_entry_on_exception(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "path", list(sys.path))
    target = tmp_path / "failing_dir"
    target.mkdir()

    with pytest.raises(RuntimeError, match="boom"), temporary_sys_path(target):
        assert sys.path[0] == str(target)
        raise RuntimeError("boom")

    assert str(target) not in sys.path


def test_temporary_sys_path_preserves_preexisting_entry(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = str(tmp_path / "existing_dir")
    monkeypatch.setattr(sys, "path", [*sys.path, target])
    before_count = sys.path.count(target)

    with temporary_sys_path(target):
        assert sys.path[0] == target
        assert sys.path.count(target) == before_count + 1

    assert sys.path.count(target) == before_count
