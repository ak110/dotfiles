import argparse
import dataclasses
import datetime
import json
import pathlib
import subprocess

import pytest

from agent_toolkit._atk import config
from agent_toolkit._atk.loop_state import place_status
from agent_toolkit._atk.place import Place
from agent_toolkit._atk.wi import lease, remote_reconcile
from agent_toolkit._atk.wi.frontmatter import parse_frontmatter, serialize_frontmatter
from agent_toolkit._common import session_registry, work_holder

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


_SLOW = place_status.Problem("時間内に答えなかった", "負荷を確かめる")

type _Given = str | tuple[str, str] | None


def _answer(
    monkeypatch: pytest.MonkeyPatch, given: dict[str, _Given], *, later: dict[str, _Given] | None = None
) -> list[tuple[str, ...]]:
    asked: list[tuple[str, ...]] = []

    def one(value: _Given) -> place_status.Answer:
        if value is None:
            return place_status.Answer(problem=_SLOW)
        return place_status.Answer(False, *((value, None) if isinstance(value, str) else value))

    def query(hosts: list[str], *, timeout: float) -> dict[str, place_status.Answer]:
        asked.append(tuple(hosts))
        answers = given if timeout == place_status.RUNNING_SECONDS else {**given, **(later or {})}
        return {host: one(answers[host]) for host in hosts}

    monkeypatch.setattr(place_status, "query_running", query)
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
    return lease.Observer(
        "euryale",
        frozenset(),
        lambda _session: work_holder.Answer(work_holder.State.ENDED, None, session_registry.Phase.MISSING),
    )


def _run(notes: pathlib.Path, runner: _Runner) -> int:
    return remote_reconcile.cmd_reconcile_remote(argparse.Namespace(), notes, _NOW, runner=runner)


def test_asks_the_owner_host_to_reconcile_through_its_remote_hosts_entry(
    notes: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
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
    path = _write(notes, "circe")
    assert _run(notes, runner) == 1
    assert "戻していない" in capsys.readouterr().err
    parsed = parse_frontmatter(path.read_text(encoding="utf-8"))
    assert parsed is not None and parsed[0]["state"] == "processing"


def test_an_owner_behind_an_ssh_alias_is_found_by_the_name_it_gives(
    notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(notes, "helios")
    asked = _answer(monkeypatch, {"stheno": "aki@helios", "eco@circe": "eco@circe"})
    runner = _Runner()
    assert _run(notes, runner) == 0
    assert asked == [("stheno", "eco@circe")] and [host for host, _, _ in runner.calls] == ["stheno"]
    assert "helios（stheno）" in capsys.readouterr().out


@pytest.mark.parametrize("silent", [True, False], ids=["silent", "all-answered"])
def test_an_owner_matching_no_place_is_left_processing(
    notes: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], silent: bool
) -> None:
    path = _write(notes, "helios")
    before = path.read_text(encoding="utf-8")
    _answer(monkeypatch, {"stheno": None if silent else "ms@STHENO", "eco@circe": "eco@circe"})
    runner = _Runner()
    assert _run(notes, runner) == 1
    assert not runner.calls and path.read_text(encoding="utf-8") == before
    told = capsys.readouterr().err
    assert "helios" in told
    assert all((text in told) is silent for text in ("stheno", *_SLOW))
    assert ("remote_hostsの設定を確かめて" in told) is not silent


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
    _answer(monkeypatch, {"stheno": ("ms@STHENO", "Windows"), "eco@circe": "eco@circe"})
    assert _matched(owner, ["stheno", "eco@circe"]) == ([] if expected is None else [expected])


def _matched(owner: Place, hosts: list[str]) -> list[str]:
    return [state.host for state in remote_reconcile.match_hosts([owner], hosts)[0][owner]]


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
    _write(notes, "circe")
    _answer(monkeypatch, {"stheno": None, "eco@circe": None})
    runner = _Runner()
    assert _run(notes, runner) == 1
    captured = capsys.readouterr()
    assert [host for host, _, _ in runner.calls] == ["eco@circe"]
    assert "照合した: " not in captured.out and "所有者の場所かは確かめていない" in captured.err
    assert all(text in captured.err for text in _SLOW)


@pytest.mark.parametrize(
    ("later", "used"),
    [
        ({"eco@circe": "eco@circe"}, "eco@circe"),
        ({"eco@circe": "eco@helios"}, None),
        ({"stheno": "eco@circe", "eco@circe": "eco@helios"}, "stheno"),
    ],
    ids=["owner", "another-place", "alias"],
)
def test_a_place_silent_only_at_first_is_asked_again_with_a_longer_limit(
    notes: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    later: dict[str, _Given],
    used: str | None,
) -> None:
    path = _write(notes, "circe")
    before = path.read_text(encoding="utf-8")
    asked = _answer(monkeypatch, {"stheno": None, "eco@circe": None}, later=later)
    runner = _Runner()
    assert _run(notes, runner) == (1 if used is None else 0)
    assert asked == [("stheno", "eco@circe")] * 2
    assert [host for host, _, _ in runner.calls] == ([] if used is None else [used])
    captured = capsys.readouterr()
    assert (f"circe（{used}）" in captured.out) is (used is not None)
    assert ("戻していない" in captured.err) is (used is None)
    assert path.read_text(encoding="utf-8") == before


def test_the_reason_a_place_did_not_answer_is_told_apart() -> None:
    async def answer(host: str, _operation: str, _args: list[str]) -> str:
        if host == "slow":
            raise TimeoutError
        if host == "refused":
            raise OSError("Connection refused")
        return "壊れた応答"

    answers = place_status.query_running(["slow", "refused", "broken"], answer)
    problems = [found.problem for found in answers.values()]
    assert None not in problems and len({found.next_action for found in problems if found}) == 3
    assert "Connection refused" in (problems[1].reason if problems[1] else "")
