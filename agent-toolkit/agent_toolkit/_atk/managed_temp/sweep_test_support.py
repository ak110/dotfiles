from __future__ import annotations

import datetime
import hashlib
import os
import pathlib
import shutil
import typing

import pytest

from agent_toolkit._atk.managed_temp import paths, sweep
from agent_toolkit._common import private_directory

_NOW = datetime.datetime(2026, 10, 25, 12, 0, tzinfo=datetime.UTC)


@pytest.fixture(autouse=True)
def _default_free_ratio(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(sweep.MIN_FREE_RATIO_ENV, raising=False)


def _set_times(path: pathlib.Path, stamp: float) -> None:
    """リンクは辿らずに更新時刻を設定する。Windowsはリンク自身の時刻を変えられないため、リンクは据え置く。"""
    if not path.is_symlink():
        os.utime(path, (stamp, stamp))
    elif os.utime in os.supports_follow_symlinks:
        os.utime(path, (stamp, stamp), follow_symlinks=False)


def _age(path: pathlib.Path, days: float) -> None:
    """対象と配下の更新時刻を`days`日前へ揃える。"""
    stamp = (_NOW - datetime.timedelta(days=days)).timestamp()
    for item in sorted(path.rglob("*"), reverse=True) if path.is_dir() and not path.is_symlink() else []:
        _set_times(item, stamp)
    _set_times(path, stamp)


def _area(name: str, *, days: float, files: dict[str, str] | None = None) -> pathlib.Path:
    path = paths.temp_root() / name
    path.mkdir(mode=private_directory.MODE)
    for relative, content in (files or {"payload.txt": "x"}).items():
        (path / relative).parent.mkdir(parents=True, exist_ok=True)
        (path / relative).write_text(content, encoding="utf-8")
    _age(path, days)
    return path


def _legacy_lock(target: pathlib.Path) -> pathlib.Path:
    return paths.state_root() / f"{hashlib.sha256(os.fsencode(target)).hexdigest()}.json.cleanup.lock"


class _FakeDisk:
    def __init__(self, total: int, free_without_root: int, root: pathlib.Path) -> None:
        self.total, self.base, self.root = total, free_without_root, root

    def __call__(self, _path: object) -> typing.Any:
        used = sum(item.stat().st_size for item in self.root.rglob("*") if item.is_file())
        return shutil._ntuple_diskusage(self.total, 0, self.base - used)  # pylint: disable=protected-access


def _first_sweep_done() -> None:
    sweep._save_sweep_time(paths.state_root(), sweep._now_ns(_NOW))  # pylint: disable=protected-access
