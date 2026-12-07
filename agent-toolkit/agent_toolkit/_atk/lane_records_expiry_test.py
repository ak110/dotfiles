"""回収を終えたレーンの記録が、登録を持たず全ファイルが7日を超えた時だけ丸ごと消えることを確かめる。  pyfltr: allow-comment"""

import os
import pathlib
import time

import pytest

from agent_toolkit._atk import lane_records_expiry
from agent_toolkit._common import file_lock

_DAY = 24 * 60 * 60


def _write(path: pathlib.Path, *, now: float, days: float = 8, text: str = "{}") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    stamp = now - days * _DAY
    os.utime(path, (stamp, stamp))


def _age_directories(directory: pathlib.Path, *, now: float, days: float = 8) -> None:
    stamp = now - days * _DAY
    for path in sorted((p for p in directory.rglob("*") if p.is_dir()), reverse=True):
        os.utime(path, (stamp, stamp))
    os.utime(directory, (stamp, stamp))


def _retired(lanes: pathlib.Path, name: str, *, now: float) -> pathlib.Path:
    directory = lanes / name
    for member in ("cleanup-result.json", "operation.lock", "lane-a.lock", "lane-a-integration/stdout.txt"):
        _write(directory / member, now=now)
    _age_directories(directory, now=now)
    return directory


def test_retired_record_is_removed(tmp_path: pathlib.Path) -> None:
    now = time.time()
    directory = _retired(tmp_path / "lanes", "retired", now=now)
    lane_records_expiry.sweep_retired_lane_records(tmp_path, now - 7 * _DAY)
    assert not directory.exists()


def test_record_with_registration_is_kept(tmp_path: pathlib.Path) -> None:
    now = time.time()
    directory = _retired(tmp_path / "lanes", "owner", now=now)
    _write(directory / "lane-a.json", now=now)
    _age_directories(directory, now=now)
    lane_records_expiry.sweep_retired_lane_records(tmp_path, now - 7 * _DAY)
    assert (directory / "lane-a.json").exists()


def test_record_with_recent_file_is_kept(tmp_path: pathlib.Path) -> None:
    now = time.time()
    directory = _retired(tmp_path / "lanes", "recent", now=now)
    _write(directory / "lane-a-integration" / "stdout.txt", now=now, days=1)
    _age_directories(directory, now=now)
    lane_records_expiry.sweep_retired_lane_records(tmp_path, now - 7 * _DAY)
    assert directory.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIXのflockで他の保持者を作る")
def test_record_in_operation_is_kept(tmp_path: pathlib.Path) -> None:
    now = time.time()
    directory = _retired(tmp_path / "lanes", "busy", now=now)
    with (directory / "operation.lock").open("a+", encoding="utf-8") as stream:
        file_lock.acquire_lock(stream)
        try:
            _age_directories(directory, now=now)
            lane_records_expiry.sweep_retired_lane_records(tmp_path, now - 7 * _DAY)
        finally:
            file_lock.release_lock(stream)
    assert directory.exists()
