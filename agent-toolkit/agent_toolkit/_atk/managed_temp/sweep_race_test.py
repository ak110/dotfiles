from __future__ import annotations

import contextlib
import datetime
import os
import pathlib
import typing

import pytest

from agent_toolkit._atk import managed_temp
from agent_toolkit._atk.managed_temp import paths, permissions, sweep

pytestmark = [pytest.mark.windows, pytest.mark.usefixtures("own_process_tree")]


@pytest.fixture(name="descriptor_walk", params=[True, False], ids=["fd", "path"])
def _descriptor_walk(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> bool:
    use_fd = bool(request.param)
    if use_fd and (os.scandir not in os.supports_fd or os.open not in os.supports_dir_fd):
        pytest.skip("記述子による相対名の走査を提供しない環境")
    monkeypatch.setattr(sweep, "_DESCRIPTOR_WALK", use_fd)
    monkeypatch.setenv(sweep.MIN_FREE_RATIO_ENV, "0")
    return use_fd


def _expire(now: datetime.datetime, *entries: pathlib.Path) -> None:
    stamp = (now - datetime.timedelta(days=8)).timestamp()
    for path in entries:
        os.utime(path, (stamp, stamp))


@pytest.mark.usefixtures("descriptor_walk")
@pytest.mark.skipif(os.name != "posix", reason="削除済みエントリのDirEntry.statがENOENTを返す環境を使う")
@pytest.mark.parametrize("recent_sibling", [False, True], ids=["expired", "recent"])
def test_forced_sweep_continues_inspecting_plugin_root_after_file_vanishes(
    monkeypatch: pytest.MonkeyPatch, recent_sibling: bool
) -> None:
    now = datetime.datetime.now(datetime.UTC)
    area = paths.temp_root() / "agents-server-plugin-root-shared-vanishing"
    parent = area / "agent-toolkit"
    parent.mkdir(parents=True)
    payload = parent / "model_tiers_test.py"
    sibling = parent / "keep.py"
    payload.touch()
    sibling.touch()
    _expire(now, area, parent, payload)
    if recent_sibling:
        os.utime(sibling, (now.timestamp(), now.timestamp()))
    else:
        _expire(now, sibling)
    parent_stat = parent.stat()
    scandir = os.scandir
    removed: list[pathlib.Path] = []

    @contextlib.contextmanager
    def scan(path: int | str | pathlib.Path) -> typing.Generator[typing.Iterator[os.DirEntry[str]]]:
        with scandir(path) as entries:
            listed = list(entries)
        matching = os.path.samestat(os.fstat(path), parent_stat) if isinstance(path, int) else pathlib.Path(path) == parent
        if matching and any(entry.name == payload.name for entry in listed):
            payload.unlink()
            removed.append(payload)
            listed.sort(key=lambda entry: entry.name != payload.name)
        yield iter(listed)

    with monkeypatch.context() as scanning:
        scanning.setattr(os, "scandir", scan)
        result = managed_temp.sweep_managed_temp(now=now, force=True)

    assert removed == [payload]
    assert not result.failed
    assert result.deleted == ([] if recent_sibling else [area])
    assert sibling.exists() is recent_sibling


def test_forced_sweep_continues_after_subdirectory_vanishes_before_open(
    monkeypatch: pytest.MonkeyPatch, descriptor_walk: bool
) -> None:
    now = datetime.datetime.now(datetime.UTC)
    area = paths.temp_root() / "expired-with-subdirectory"
    nested = area / "nested"
    nested.mkdir(parents=True)
    _expire(now, area, nested)
    open_directory = permissions.directory
    scandir = os.scandir
    removed: list[pathlib.Path] = []

    def remove_nested() -> None:
        nested.rmdir()
        removed.append(nested)

    def directory(path: pathlib.Path | str, **kwargs: typing.Any) -> contextlib.AbstractContextManager[int]:
        if kwargs.get("display_path") == nested:
            remove_nested()
        return open_directory(path, **kwargs)

    def scan(path: int | str | pathlib.Path) -> contextlib.AbstractContextManager[typing.Iterator[os.DirEntry[str]]]:
        if path == nested:
            remove_nested()
        return scandir(path)

    with monkeypatch.context() as scanning:
        if descriptor_walk:
            scanning.setattr(permissions, "directory", directory)
        else:
            scanning.setattr(os, "scandir", scan)
        result = managed_temp.sweep_managed_temp(now=now, force=True)

    assert removed == [nested]
    assert not result.failed
    assert result.deleted == [area]
    assert not area.exists()
