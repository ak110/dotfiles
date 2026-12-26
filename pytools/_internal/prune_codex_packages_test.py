import ctypes
import errno
import os
import pathlib
import subprocess
import types

import pytest

from pytools._internal import codex_processes, prune_codex_packages
from pytools.prune_codex_packages_test import _release

pytestmark = [pytest.mark.windows, pytest.mark.usefixtures("own_process_tree")]


@pytest.mark.skipif(os.name == "nt", reason="POSIXのflock競合を実物で検証する")
def test_official_flock_blocks_pruning(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    import fcntl  # noqa: PLC0415  # POSIX専用でありWindowsには存在しない。

    current = _release(tmp_path, "standalone", "0.162.1")
    old = _release(tmp_path, "standalone", "0.150.0")
    root = current.parent.parent
    (root / "current").symlink_to(current, target_is_directory=True)
    monkeypatch.setattr(codex_processes, "codex_processes", lambda: ())
    with (root / "install.lock").open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert prune_codex_packages.prune(home=tmp_path).deferred
        assert old.is_dir()
    assert prune_codex_packages.prune(home=tmp_path).removed == [old]


def test_unknown_incomplete_and_linked_releases_are_preserved(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    current = _release(tmp_path, "standalone", "0.162.1")
    root = current.parent.parent
    (root / "current").symlink_to(current, target_is_directory=True)
    incomplete = current.parent / "0.150.0-x86_64-unknown-linux-musl"
    incomplete.mkdir()
    unknown = current.parent / "user-files"
    unknown.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    linked = current.parent / "0.149.0-x86_64-unknown-linux-musl"
    linked.symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(codex_processes, "codex_processes", lambda: ())
    result = prune_codex_packages.prune(home=tmp_path)
    assert not result.removed
    assert all(path.exists() for path in (incomplete, unknown, outside, linked))


@pytest.mark.skipif(os.name == "nt", reason="同梱実行体による保持はPOSIXのみ")
@pytest.mark.parametrize("inside", [False, True])
def test_running_rg_retains_only_its_own_release(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, inside: bool) -> None:
    current = _release(tmp_path, "standalone", "0.162.1")
    old = _release(tmp_path, "standalone", "0.150.0")
    (current.parent.parent / "current").symlink_to(current, target_is_directory=True)
    alias = tmp_path / "alias"
    alias.symlink_to(old if inside else tmp_path, target_is_directory=True)
    executable = alias / "codex-path" / "rg"
    monkeypatch.setattr(codex_processes, "codex_processes", lambda: ())
    monkeypatch.setattr(prune_codex_packages.psutil, "pids", lambda: [123])
    monkeypatch.setattr(prune_codex_packages.psutil, "Process", lambda _pid: types.SimpleNamespace(exe=lambda: str(executable)))
    result = prune_codex_packages.prune(home=tmp_path, dry_run=True)
    assert not result.failures
    assert (old in result.retained) is inside
    assert (old in result.removed) is not inside


def test_codex_home_alias_preserves_selected_release(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    home = tmp_path / "actual"
    current = _release(home, "standalone", "0.162.1")
    old = _release(home, "standalone", "0.150.0")
    (current.parent.parent / "current").symlink_to(current, target_is_directory=True)
    alias = tmp_path / "alias"
    alias.symlink_to(home, target_is_directory=True)
    monkeypatch.setattr(codex_processes, "codex_processes", lambda: ())
    result = prune_codex_packages.prune(home=alias)
    assert current.is_dir()
    assert result.removed == [old]
    assert not old.exists()


@pytest.mark.parametrize("error_code", [None, 32, 5])
def test_windows_lock_uses_exclusive_open(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    error_code: int | None,
) -> None:
    current = _release(tmp_path, "standalone", "0.162.1")
    old = _release(tmp_path, "standalone", "0.150.0")
    (current.parent.parent / "current").symlink_to(current, target_is_directory=True)
    monkeypatch.setattr(codex_processes, "codex_processes", lambda: ())
    calls = []
    closed = []

    def create(*args):
        calls.append(args)
        return 42 if error_code is None else ctypes.c_void_p(-1).value

    def close(handle):
        closed.append(handle)
        return 1

    kernel = types.SimpleNamespace(CreateFileW=create, CloseHandle=close)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: kernel, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: error_code, raising=False)
    result = prune_codex_packages.prune(home=tmp_path, windows=True)
    assert calls[0][1:5] == (0xC0000000, 0, None, 4)
    assert bool(result.deferred) == (error_code == 32)
    assert bool(result.failures) == (error_code == 5)
    assert old.exists() == (error_code is not None)
    assert closed == ([42] if error_code is None else [])


@pytest.mark.skipif(os.name == "nt", reason="POSIXの排他APIの失敗分類を検証する")
@pytest.mark.parametrize("error_number", [errno.EACCES, errno.EAGAIN, errno.EIO])
def test_posix_lock_failure_contract(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    error_number: int,
) -> None:
    import fcntl  # noqa: PLC0415  # POSIX専用でありWindowsには存在しない。

    current = _release(tmp_path, "standalone", "0.162.1")
    old = _release(tmp_path, "standalone", "0.150.0")
    (current.parent.parent / "current").symlink_to(current, target_is_directory=True)

    def fail_lock(*args, **kwargs):
        del args, kwargs
        raise OSError(error_number, "lock failure")

    monkeypatch.setattr(fcntl, "flock", fail_lock)
    monkeypatch.setattr(fcntl, "lockf", fail_lock)
    result = prune_codex_packages.prune(home=tmp_path)
    assert old.is_dir()
    assert bool(result.failures) == (error_number == errno.EIO)
    assert bool(result.deferred) == (error_number != errno.EIO)


@pytest.mark.skipif(os.name != "nt", reason="Windowsの共有不可オープンを実機で検証する")
def test_windows_native_open_conflict(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    current = _release(tmp_path, "standalone", "0.162.1")
    old = _release(tmp_path, "standalone", "0.150.0")
    root = current.parent.parent
    subprocess.run(
        ["cmd", "/d", "/c", "mklink", "/J", str(root / "current"), str(current)],
        check=True,
        capture_output=True,
    )
    assert (root / "current").is_junction()
    monkeypatch.setattr(codex_processes, "codex_processes", lambda: ())
    with (root / "install.lock").open("a+b"):
        assert prune_codex_packages.prune(home=tmp_path).deferred
        assert old.is_dir()
    assert prune_codex_packages.prune(home=tmp_path).removed == [old]


def test_auto_update_junction_blocks_pruning(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    current = _release(tmp_path, "standalone", "0.162.1")
    old = _release(tmp_path, "standalone", "0.150.0")
    root = current.parent.parent
    (root / "current").symlink_to(current, target_is_directory=True)
    (root / "auto-update-version").write_text(old.name, encoding="utf-8")
    monkeypatch.setattr(pathlib.Path, "is_junction", lambda path: path == old)
    result = prune_codex_packages.prune(home=tmp_path)
    assert "auto-update-versionの選択先が不在またはリンク" in result.failures[0]
    assert old.is_dir()
