import ctypes
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import Mock

import filelock
import pytest

from pytools._internal import cleanup_user_path, prune_foreign_tools, winutils

from ._test_helpers import FakeEnvironmentRegistry

_PROFILE = r"C:\Users\test"


@pytest.fixture(autouse=True)
def _profile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("USERPROFILE", _PROFILE)


@pytest.mark.parametrize(
    ("user_path", "system_path"),
    [
        (r"%USERPROFILE%\.local\bin", ""),
        (rf"{_PROFILE}\.local\bin", ""),
        (rf"{_PROFILE.upper()}\.LOCAL\BIN", ""),
        (rf"{_PROFILE}\.local\bin\\", ""),
        (rf"{_PROFILE}/.local/bin", ""),
        (r"C:\Windows", rf"C:\Windows;{_PROFILE}\.local\bin"),
    ],
)
def test_append_user_path_skips_registered_entries(monkeypatch: pytest.MonkeyPatch, user_path: str, system_path: str) -> None:
    registry = FakeEnvironmentRegistry(user_path=user_path, system_path=system_path)
    registry.install(monkeypatch)

    assert winutils.append_user_path(r"%USERPROFILE%\.local\bin") is False
    assert not registry.writes


def test_append_user_path_appends_and_promotes_type(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = FakeEnvironmentRegistry(user_path=r"C:\Windows", user_path_type=FakeEnvironmentRegistry.REG_SZ)
    registry.install(monkeypatch)

    assert winutils.append_user_path(r"%USERPROFILE%\.local\bin") is True
    assert registry.writes == [("Path", r"C:\Windows;%USERPROFILE%\.local\bin", FakeEnvironmentRegistry.REG_EXPAND_SZ)]


def _hold(command: str, cwd: Path) -> tuple[subprocess.Popen[str], int]:
    holder = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", f"{command}\nimport os, sys\nprint(os.getpid(), flush=True)\nsys.stdin.read()"],
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert holder.stdout is not None
    return holder, int(holder.stdout.readline())


def _release(holder: subprocess.Popen[str]) -> None:
    holder.communicate("")


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="Windowsの実ファイルの使用者をRestart Managerと共有モードで確かめる")
def test_describe_tree_users_reports_held_file_and_directory(tmp_path: Path) -> None:
    root = tmp_path / "staging"
    (root / "sub").mkdir(parents=True)
    held = root / "sub" / "held.txt"
    held.write_bytes(b"x")
    (root / "free.txt").write_bytes(b"y")
    assert winutils.describe_tree_users(root) == (
        "配下だけにある項目: 開いているプロセス: なし、他から開かれている項目（4件中）: なし"
    )
    holder, pid = _hold(f"handle = open({str(held)!r}, 'rb')", tmp_path)
    try:
        in_use = winutils.describe_tree_users(root)
    finally:
        _release(holder)
    assert f"PID {pid}" in in_use
    assert r"（4件中）: 1件（sub\held.txt）" in in_use
    holder, _ = _hold("pass", root / "sub")
    try:
        in_use = winutils.describe_tree_users(root)
    finally:
        _release(holder)
    assert "（4件中）: 1件（sub）" in in_use


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="Windowsの実ファイルの使用者とハードリンクを確かめる")
def test_describe_tree_users_separates_users_of_links_outside(tmp_path: Path) -> None:
    previous = tmp_path / "previous.txt"
    previous.write_bytes(b"x")
    root = tmp_path / "staging"
    root.mkdir()
    (root / "linked.txt").hardlink_to(previous)
    own = root / "own.txt"
    own.write_bytes(b"y")
    previous_holder, previous_pid = _hold(f"handle = open({str(previous)!r}, 'rb')", tmp_path)
    own_holder, own_pid = _hold(f"handle = open({str(own)!r}, 'rb')", tmp_path)
    try:
        in_use = winutils.describe_tree_users(root)
    finally:
        _release(previous_holder)
        _release(own_holder)
    own_text, separator, linked_text = in_use.partition("。配下の外とハードリンクを共有するファイル")
    assert separator
    assert f"PID {own_pid}" in own_text
    assert "（2件中）: 1件（own.txt）" in own_text
    assert f"PID {previous_pid}" not in own_text
    assert f"PID {previous_pid}" in linked_text
    assert "（1件中）: 1件（linked.txt）" in linked_text
    assert f"PID {own_pid}" not in linked_text


def test_describe_tree_users_reports_its_own_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "file.txt").write_bytes(b"x")

    def fail(*_args: object) -> None:
        raise RuntimeError("呼び出しの誤り")

    monkeypatch.setattr(winutils, "_restart_manager_users", fail)
    monkeypatch.setattr(winutils, "_exclusive_open_error", fail)
    described = winutils.describe_tree_users(tmp_path)
    assert "プロセス: 取得に失敗: RuntimeError('呼び出しの誤り')" in described
    assert "項目（2件中）: 確認に失敗: RuntimeError('呼び出しの誤り')" in described


def test_describe_tree_users_reports_items_it_cannot_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("busy.txt", "denied.txt", "free.txt"):
        (tmp_path / name).write_bytes(b"x")
    walk = os.walk

    def walk_with_unreadable(root: Path, onerror: Callable[[OSError], None]) -> Iterator[tuple[str, list[str], list[str]]]:
        yield from walk(root)
        onerror(PermissionError(13, "読めない", "closed"))

    monkeypatch.setattr(winutils, "_restart_manager_users", lambda _files: [])
    monkeypatch.setattr(winutils, "_exclusive_open_error", lambda path: {"busy.txt": 32, "denied.txt": 5}.get(path.name))
    with monkeypatch.context() as context:
        context.setattr(winutils.os, "walk", walk_with_unreadable)
        described = winutils.describe_tree_users(tmp_path)
    assert "項目（4件中）: 1件（busy.txt）、確認できない項目: 1件（denied.txtはエラー5）" in described
    assert "列挙できないディレクトリ: 1件（[Errno 13] 読めない: 'closed'）" in described


@pytest.mark.windows
def test_environment_broadcast_uses_pointer_sized_result(monkeypatch: pytest.MonkeyPatch) -> None:
    windll = Mock()
    monkeypatch.setattr(ctypes, "windll", windll, raising=False)
    winutils.broadcast_environment_change()
    send = windll.user32.SendMessageTimeoutW
    assert send.call_args.args[3] == "Environment"
    assert send.argtypes[-1] == ctypes.POINTER(ctypes.c_size_t)
    assert send.restype == ctypes.c_ssize_t
    assert ctypes.sizeof(send.call_args.args[-1]._obj) == ctypes.sizeof(ctypes.c_void_p)


@pytest.mark.windows
@pytest.mark.parametrize("updater", ["append", "prune", "cleanup"])
def test_user_path_is_read_and_written_under_lock(monkeypatch: pytest.MonkeyPatch, updater: str) -> None:
    removed = rf"{_PROFILE}\pnpm"
    registry = FakeEnvironmentRegistry(user_path=rf"C:\keep;{removed}", system_path=removed if updater == "cleanup" else "")
    registry.install(monkeypatch)
    accesses: list[str] = []

    def assert_locked(name: str, access: str) -> None:
        if name == "Path":
            with pytest.raises(filelock.Timeout):
                winutils.user_path_lock().acquire(blocking=False)
            accesses.append(access)

    def read(name: str) -> tuple[str | None, int]:
        assert_locked(name, "read")
        return registry.read_user(name)

    def write(name: str, value: str, reg_type: int) -> None:
        assert_locked(name, "write")
        registry.write_user(name, value, reg_type)

    monkeypatch.setattr(winutils, "read_user_env_var", read)
    monkeypatch.setattr(winutils, "write_user_env_var", write)

    if updater == "append":
        assert winutils.append_user_path(r"C:\added")
    elif updater == "prune":
        prune_foreign_tools._remove_windows_pnpm_registration(Path(removed))
    else:
        assert cleanup_user_path.run().changed

    assert accesses == ["read", "write"]
    assert registry.user_path() == (rf"C:\keep;{removed};C:\added" if updater == "append" else r"C:\keep")
    winutils.user_path_lock().acquire(blocking=False).lock.release()
