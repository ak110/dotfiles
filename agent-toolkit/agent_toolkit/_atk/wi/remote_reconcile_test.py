import argparse
import dataclasses
import datetime
import json
import pathlib
import subprocess

import pytest

from agent_toolkit._atk import config
from agent_toolkit._atk.place import Place
from agent_toolkit._atk.wi import lease, remote_reconcile
from agent_toolkit._atk.wi.frontmatter import parse_frontmatter, serialize_frontmatter

_NOW = datetime.datetime(2026, 12, 10, 12, 0, tzinfo=datetime.UTC)
_NAME = "20261208-164106-001.md"


def _write(notes: pathlib.Path, host: str, name: str = _NAME) -> pathlib.Path:
    path = notes / "2026" / "12" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    owner = lease.Owner("a" * 32, host, lease.Kind.DELEGATE, "8bd07da2", None, _NOW)
    data = {"state": "processing", "type": "awi", "target_repo": "github.com/example/foo", lease.KEY: owner.to_frontmatter()}
    path.write_text(serialize_frontmatter(data, "\n# 要求\n\n本文\n"), encoding="utf-8")
    return path


class _Runner:
    def __init__(self, returncode: int = 0, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, str, int]] = []
        self.returncode = returncode
        self.error = error

    def __call__(self, host: str, operation: str, timeout: int) -> subprocess.CompletedProcess[bytes]:
        self.calls.append((host, operation, timeout))
        if self.error is not None:
            raise self.error
        return subprocess.CompletedProcess([], self.returncode, b"", b"")


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    monkeypatch.setattr(lease, "observer", lambda: dataclasses.replace(_observer(), host="euryale"))
    monkeypatch.setattr(
        config, "resolve_mutable_setting", lambda key: json.dumps(["stheno", "eco@circe"]) if key == "remote_hosts" else ""
    )
    return tmp_path / "notes"


def _observer() -> lease.Observer:
    return lease.Observer("euryale", frozenset(), lambda _session: "missing")


def _run(notes: pathlib.Path, runner: _Runner) -> int:
    return remote_reconcile.cmd_reconcile_remote(argparse.Namespace(), notes, _NOW, runner=runner)


def test_asks_the_owner_host_to_reconcile_through_its_remote_hosts_entry(
    notes: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """別ホストの処理中は、ホスト名が一致するremote_hostsの接続先で確かめさせ、ここでは書き換えない。  pyfltr: allow-comment"""
    path = _write(notes, "circe")
    before = path.read_text(encoding="utf-8")
    runner = _Runner()
    assert _run(notes, runner) == 0
    assert runner.calls == [("eco@circe", "atk wi list --count", remote_reconcile.TIMEOUT_SECONDS)]
    assert "circe（eco@circe）" in capsys.readouterr().out
    assert path.read_text(encoding="utf-8") == before


@pytest.mark.parametrize(
    "runner",
    [_Runner(returncode=255), _Runner(error=subprocess.TimeoutExpired(["ssh"], 180)), _Runner(error=ValueError("ssh無し"))],
    ids=["exit-255", "timeout", "unavailable"],
)
def test_unreachable_owner_host_leaves_the_item_processing(
    notes: pathlib.Path, capsys: pytest.CaptureFixture[str], runner: _Runner
) -> None:
    """所有者のホストへ届かない時は、このホストで戻さずに失敗を示す。  pyfltr: allow-comment"""
    path = _write(notes, "circe")
    assert _run(notes, runner) == 1
    assert "戻していない" in capsys.readouterr().err
    parsed = parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None and parsed[0]["state"] == "processing"


def test_owner_host_without_a_remote_hosts_entry_is_reported_without_connecting(
    notes: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(notes, "helios")
    runner = _Runner()
    assert _run(notes, runner) == 1
    assert not runner.calls
    assert "helios" in capsys.readouterr().err


def test_nothing_to_ask_without_other_host_items(notes: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(notes, "euryale")
    runner = _Runner()
    assert _run(notes, runner) == 0
    assert not runner.calls
    assert "無い" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("owner", "expected"),
    [
        (Place("circe"), "eco@circe"),
        (Place("STHENO", "ms"), "stheno"),
        (Place("circe.local", "eco"), "eco@circe"),
        (Place("circe", "aki"), None),
        (Place("helios"), None),
    ],
    ids=str,
)
def test_match_hosts_compares_the_host_and_the_named_user(owner: Place, expected: str | None) -> None:
    assert remote_reconcile.match_hosts([owner], ["stheno", "eco@circe"]) == {owner: expected}
