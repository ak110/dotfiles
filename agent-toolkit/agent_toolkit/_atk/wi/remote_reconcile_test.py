import argparse
import dataclasses
import datetime
import json
import pathlib
import subprocess

import pytest

from agent_toolkit._atk import config
from agent_toolkit._atk.place import Place
from agent_toolkit._atk.serve import process_loop_remote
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


type _Given = str | tuple[str, str] | None


def _answer(monkeypatch: pytest.MonkeyPatch, given: dict[str, _Given]) -> list[tuple[str, ...]]:
    """接続先が名乗る名前（とOSの種類）を与え、照会した接続先の記録を返す。Noneなら応答しない。  pyfltr: allow-comment"""
    asked: list[tuple[str, ...]] = []

    def one(value: _Given) -> process_loop_remote.Answer:
        if value is None:
            return process_loop_remote.Answer()
        return process_loop_remote.Answer(False, *((value, None) if isinstance(value, str) else value))

    def query(hosts: list[str]) -> dict[str, process_loop_remote.Answer]:
        asked.append(tuple(hosts))
        return {host: one(given[host]) for host in hosts}

    monkeypatch.setattr(process_loop_remote, "query_running", query)
    return asked


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    monkeypatch.setattr(lease, "observer", lambda: dataclasses.replace(_observer(), host="euryale"))
    monkeypatch.setattr(
        config, "resolve_mutable_setting", lambda key: json.dumps(["stheno", "eco@circe"]) if key == "remote_hosts" else ""
    )
    _answer(monkeypatch, {"stheno": "ms@STHENO", "eco@circe": "eco@circe"})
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


def test_an_owner_behind_an_ssh_alias_is_found_by_the_name_it_gives(
    notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """SSHの別名で登録した場所の所有は、相手が名乗った名前で接続先を見つけ、別名で接続する。  pyfltr: allow-comment"""
    _write(notes, "helios")
    asked = _answer(monkeypatch, {"stheno": "aki@helios", "eco@circe": "eco@circe"})
    runner = _Runner()
    assert _run(notes, runner) == 0
    assert asked == [("stheno", "eco@circe")] and [host for host, _, _ in runner.calls] == ["stheno"]
    assert "helios（stheno）" in capsys.readouterr().out


def test_an_owner_matching_no_place_is_left_processing(
    notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """応答した名前にも当たらない所有者は、照合を頼まず、戻さずに示す。  pyfltr: allow-comment"""
    path = _write(notes, "helios")
    before = path.read_text(encoding="utf-8")
    _answer(monkeypatch, {"stheno": None, "eco@circe": "eco@circe"})
    runner = _Runner()
    assert _run(notes, runner) == 1
    assert not runner.calls and path.read_text(encoding="utf-8") == before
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
def test_match_hosts_compares_the_host_and_the_named_user(
    monkeypatch: pytest.MonkeyPatch, owner: Place, expected: str | None
) -> None:
    """OSの種類を持たない応答か記録では、名前だけで当てる。  pyfltr: allow-comment"""
    _answer(monkeypatch, {"stheno": ("ms@STHENO", "Windows"), "eco@circe": "eco@circe"})
    assert _matched(owner, ["stheno", "eco@circe"]) == ([] if expected is None else [expected])


def _matched(owner: Place, hosts: list[str]) -> list[str]:
    return [state.host for state in remote_reconcile.match_hosts([owner], hosts)[owner]]


_WINDOWS = Place("circe", "ms", "Windows")
_WSL = Place("circe", "ms", "Linux")


@pytest.mark.parametrize(
    ("given", "windows", "wsl"),
    [
        (
            {"ms@circe": ("ms@circe", "Windows"), "ms@circe-wsl": ("ms@circe", "Linux")},
            ["ms@circe"],
            ["ms@circe-wsl"],
        ),
        ({"ms@circe": ("ms@circe", "Windows")}, ["ms@circe"], []),
        ({"ms@circe": ("ms@circe", "Windows"), "ms@circe-wsl": None}, ["ms@circe"], []),
        ({"ms@circe": None, "ms@circe-wsl": ("ms@circe", "Linux")}, ["ms@circe"], ["ms@circe-wsl"]),
        ({"ms@circe": "ms@circe", "ms@circe-wsl": ("ms@circe", "Linux")}, ["ms@circe"], ["ms@circe", "ms@circe-wsl"]),
    ],
    ids=["both", "windows-only", "wsl-silent", "windows-silent", "no-system-in-the-answer"],
)
def test_windows_and_wsl_with_the_same_name_are_told_apart(
    monkeypatch: pytest.MonkeyPatch, given: dict[str, _Given], windows: list[str], wsl: list[str]
) -> None:
    _answer(monkeypatch, given)
    assert [_matched(owner, list(given)) for owner in (_WINDOWS, _WSL)] == [windows, wsl]


def test_an_owner_without_a_system_is_asked_at_every_place_of_that_name(
    notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """旧版の記録でWindowsとWSLのどちらかが決まらなければ、両方で照合し、片方の失敗を成功と示さない。  pyfltr: allow-comment"""
    _write(notes, "circe")
    given: dict[str, _Given] = {"stheno": ("eco@circe", "Windows"), "eco@circe": ("eco@circe", "Linux")}
    _answer(monkeypatch, given)
    runner = _Runner()
    assert _run(notes, runner) == 0
    assert [host for host, _, _ in runner.calls] == ["stheno", "eco@circe"]
    capsys.readouterr()
    assert _run(notes, _Runner(returncode=255)) == 1
    assert "照合した: " not in capsys.readouterr().out


def test_a_silent_entry_is_tried_but_not_reported_as_the_owners_place(
    notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """稼働の照会に応答しない接続先は値で当てて試し、届いても所有者の場所で照合したとは示さない。  pyfltr: allow-comment"""
    _write(notes, "circe")
    _answer(monkeypatch, {"stheno": None, "eco@circe": None})
    runner = _Runner()
    assert _run(notes, runner) == 1
    captured = capsys.readouterr()
    assert [host for host, _, _ in runner.calls] == ["eco@circe"]
    assert "照合した: " not in captured.out and "所有者の場所かは確かめていない" in captured.err
