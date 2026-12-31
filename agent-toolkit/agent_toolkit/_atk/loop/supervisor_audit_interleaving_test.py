from __future__ import annotations

import contextlib
import dataclasses
import io
import itertools
import os
import pathlib

import pytest

from agent_toolkit._atk import place
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop import supervisor_audit
from agent_toolkit._atk.loop_state import place_status
from agent_toolkit._atk.serve import process_loop_remote
from agent_toolkit._testing.exhaustive_marks import HEAVY_SCENARIO_MARKS
from agent_toolkit._testing.interleaving_mutants import Mutant, Mutants, Swap
from agent_toolkit._testing.interleaving_properties import Property
from agent_toolkit._testing.supervisor_world_support import NOW, Session, Supervisor, World, failure

_ALL = os.environ.get("AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS") == "all"

_REMOTE_AUDIT = Property(
    "別の場所の監査と分担する",
    "この場所を含む進行中か成功した監査を見て見送ったら、10分以内ごとに照会し、相手の監査から1時間で始める。失敗や対象外なら待たない",
    "同じ範囲を複数の場所で点検して利用枠を使うか、別の場所の失敗の後も監査が欠ける",
)


@pytest.mark.parametrize("status", ["running", "success", "failed"])
@pytest.mark.parametrize("age, retry", [(0, 600), (3000, 600), (3001, 599), (3599, 1), (3600, 0)])
@pytest.mark.parametrize("covered", [True, False])
def test_remote_audit_retry(request, tmp_path, monkeypatch, status, age, retry, covered):
    MUTANTS.apply(request)
    world = World()
    supervisor = Supervisor(tmp_path / "supervisor", world)
    places = [supervisor_audit.local_key()] if covered else []
    remote = place_status.RemoteState(
        "peer", "peer", place_status.RUNNING, "Linux", {"age": age, "status": status, "places": places}
    )
    monkeypatch.setattr(world, "audit_remotes", lambda: [remote])
    deferred = covered and status != "failed" and age < 3600
    assert supervisor._plan_audit(NOW) is not deferred, _REMOTE_AUDIT.violated("別の場所の監査を見落とした")
    monkeypatch.setattr(world, "audit_remotes", lambda: [])
    delay = retry if deferred else 0
    if delay:
        assert not supervisor._plan_audit(NOW + delay - 1), _REMOTE_AUDIT.violated("待つ期限の前に起動する")
    assert supervisor._plan_audit(NOW + delay), _REMOTE_AUDIT.violated("待つ期限の後も起動しない")


_TURNS = Property(
    "2か所の監査を交互に始める",
    "2か所が動く間は、監査役が合わせておよそ1時間に1回、交互に始まり、照会できる相手が自分の場所の監査を始めてから1分以内に始めない。"
    "一方が始めないか失敗しても、もう一方が2時間以内に始める",
    "片方のオーケストレーターの判断が点検されないか、同じ範囲を2回点検するか、監査が途切れる",
)
_PAIR = ("circe", "euryale")
_TICK = 30
_REPLY_SECONDS = 5


@dataclasses.dataclass(frozen=True)
class _Fault:
    kind: str
    name: str
    begin: float
    length: float

    def hits(self, name: str, at: float) -> bool:
        return name == self.name and self.begin <= at - NOW < self.begin + self.length


class _Pair:
    def __init__(self, directory: pathlib.Path, monkeypatch: pytest.MonkeyPatch, first: tuple[float, float], fault: _Fault):
        self.fault = fault
        self.now = NOW
        self.here = _PAIR[0]
        self.starts: list[tuple[float, str]] = []
        self.failed: set[tuple[float, str]] = set()
        self.doubled: list[tuple[float, str]] = []
        monkeypatch.setattr(place, "current", lambda: place.Place(self.here, None, "Linux"))
        monkeypatch.setattr(process_loop_remote.time, "time", lambda: self.now + _REPLY_SECONDS)
        monkeypatch.setattr(process_loop_remote.state_file, "is_running", lambda _root: True)
        self.supervisors: dict[str, sv.Supervisor] = {}
        for name, started in zip(_PAIR, first, strict=True):
            world = World()
            world.sessions["orchestrator"] = Session("orchestrator")
            supervisor = sv.Supervisor(directory / name, world)
            st = supervisor.state
            st.orchestrator, st.periodic_origin = "orchestrator", NOW
            st.audit_started_at = st.audit_succeeded_at = NOW + started
            st.audit_places = {f"{other}[Linux]": "" for other in _PAIR}
            supervisor._save()
            monkeypatch.setattr(world, "audit_remotes", lambda name=name: self.remotes(name))
            monkeypatch.setattr(supervisor, "_due_jobs", lambda _now: [])
            self.supervisors[name] = supervisor

    def remotes(self, name: str) -> list[place_status.RemoteState]:
        other = next(item for item in _PAIR if item != name)
        fault = self.fault
        if (fault.kind == "切断" and fault.hits(fault.name, self.now)) or (
            fault.kind == "片側の切断" and fault.hits(name, self.now)
        ):
            return [place_status.RemoteState(other, other, place_status.UNANSWERED)]
        if fault.kind == "停止" and fault.hits(other, self.now):
            return [place_status.RemoteState(other, other, place_status.STOPPED, "Linux")]
        here, self.here = self.here, other
        try:
            answer = process_loop_remote.payload(process_loop_remote.RUNNING, {}, self.supervisors[other].directory)
        finally:
            self.here = here
        return [place_status.RemoteState(other, answer["place"], place_status.RUNNING, answer["system"], answer["audit"])]

    def step(self, name: str) -> None:
        fault, supervisor, st = self.fault, self.supervisors[name], self.supervisors[name].state
        hit = fault.hits(name, self.now)
        if fault.kind == "停止" and hit:
            return
        running = self.now - (st.audit_started_at or 0)
        reported = st.audit_session is not None and running >= 600 and not (fault.kind == "無応答" and hit)
        if not (st.audit_ended or reported or (running >= 3600 and self.now >= st.audit_retry_at)):
            return
        world = supervisor.ops
        assert isinstance(world, World)
        self.here = name
        st.last_wake_at = self.now
        world.sessions["orchestrator"].quota = failure("running-wait", self.now) if fault.kind == "利用上限" and hit else None
        supervisor._orchestrator_seen = None
        before = st.audit_attempt
        if reported and not st.audit_ended:
            report = supervisor.directory / "report.md"
            report.write_text(f"点検できた場所: {', '.join(st.audit_places)}\n", encoding="utf-8")
            failed = fault.kind == "失敗" and hit
            row = {"status": "failed" if failed else "completed", "agent_message_path": str(report)}
            if failed:
                self.failed.add((st.audit_started_at or 0, name))
            supervisor._receive_audit(before, row, self.now)
            st.pending.clear()
            supervisor._save()
        if st.audit_session is not None and not st.audit_ended:
            self.failed.add((st.audit_started_at or 0, name))
        supervisor._audit(self.now)
        if st.audit_attempt != before:
            self.doubled += [
                (at, other)
                for at, other in self.starts[-1:]
                if self.now - at < 60
                and self.remotes(name)[0].state == place_status.RUNNING
                and f"{name}[Linux]" in self.supervisors[other].state.audit_places
            ]
            self.starts.append((self.now, name))

    def run(self, seconds: float, offset: float) -> None:
        for tick in range(0, int(seconds), _TICK):
            for name, late in zip(_PAIR, (0.0, offset), strict=True):
                self.now = NOW + tick + late
                self.step(name)


def _pair_faults() -> list[_Fault]:
    faults = [_Fault("なし", "", 0, 0)]
    windows = list(itertools.product(range(0, 7200, 900), (60, 900, 7200, 86400)))
    if not _ALL:
        windows = [(900, 7200), (2700, 900), (3600, 7200), (6300, 86400)]
    for kind, name in itertools.product(("失敗", "無応答", "停止", "利用上限", "片側の切断", "切断"), _PAIR):
        if kind == "切断" and name != _PAIR[0]:
            continue
        faults += [_Fault(kind, name, begin, length) for begin, length in windows]
    return faults


@pytest.mark.parametrize(
    "first",
    [pytest.param(first, marks=HEAVY_SCENARIO_MARKS) for first in ((-3600, -60), (-60, -3600), (-3600, -3590), (-1800, -1797))],
)
def test_two_places_take_turns_auditing(request, tmp_path, monkeypatch, first):
    MUTANTS.apply(request)
    hours = 8
    for index, (fault, offset) in enumerate(itertools.product(_pair_faults(), (0.0, 15.0) if _ALL else (15.0,))):
        with monkeypatch.context() as patch, contextlib.redirect_stdout(io.StringIO()):
            pair = _Pair(tmp_path / str(index), patch, first, fault)
            pair.run(hours * 3600, offset)
        starts = [(at - NOW, name) for at, name in pair.starts]
        shown = f"{fault}、最初の監査{first}、点検のずれ{offset}秒、起動{starts}"
        done = [0.0, *(at for (at, name) in starts if (at + NOW, name) not in pair.failed), hours * 3600.0]
        assert all(late - early <= 7200 + _TICK for early, late in itertools.pairwise(done)), _TURNS.violated(
            f"監査が2時間を超えて途切れる（{shown}）"
        )
        assert not pair.doubled, _TURNS.violated(f"相手の監査から1分以内に始まる（{shown}）")
        last = max(zip(first, _PAIR, strict=True))
        settled = [item for item in starts if item[0] >= fault.begin + fault.length + 7200] if fault.length else [last, *starts]
        assert all(early[1] != late[1] for early, late in itertools.pairwise(settled)), _TURNS.violated(
            f"同じ場所が続けて始める（{shown}）"
        )
        assert all(late[0] - early[0] <= 3600 + 2 * _TICK for early, late in itertools.pairwise(settled)), _TURNS.violated(
            f"およそ1時間に1回にならない（{shown}）"
        )


_REMOTE_SILENCE = Property(
    "稼働中だった場所の無応答を照会し直す",
    "直前に稼働中だった場所が1回答えない時は10分以内に照会し直してから決め、続けて答えないか初回から答えない時は監査を始める",
    "一時的な照会の失敗で同じ範囲を両方の場所で点検するか、相手に届かない間に監査が欠ける",
)


@pytest.mark.parametrize("silence", ["unanswered", "exception"])
@pytest.mark.parametrize("second", ["covering", "silent", "idle"])
def test_remote_silence_is_rechecked_once(request, tmp_path, monkeypatch, silence, second):
    MUTANTS.apply(request)
    world = World()
    supervisor = Supervisor(tmp_path / "supervisor", world)
    local = supervisor_audit.local_key()
    covering = place_status.RemoteState(
        "peer", "peer", place_status.RUNNING, "Linux", {"age": 600, "status": "success", "places": [local]}
    )
    idle = place_status.RemoteState("peer", "peer", place_status.RUNNING, "Linux", {"age": 0, "status": "failed", "places": []})
    unanswered = place_status.RemoteState("peer", "peer", place_status.UNANSWERED)

    def silent():
        if silence == "exception":
            raise OSError("timeout")
        return [unanswered]

    monkeypatch.setattr(world, "audit_remotes", lambda: [covering])
    assert not supervisor._plan_audit(NOW), _REMOTE_SILENCE.violated("別の場所の監査を見落とした")
    retry = supervisor.state.audit_retry_at
    monkeypatch.setattr(world, "audit_remotes", silent)
    assert not supervisor._plan_audit(retry), _REMOTE_SILENCE.violated("1回の無応答で監査を始める")
    recheck = supervisor.state.audit_retry_at
    assert retry < recheck <= retry + 600, _REMOTE_SILENCE.violated("照会し直しが10分以内でない")
    assert not supervisor._plan_audit(recheck - 1), _REMOTE_SILENCE.violated("照会し直す前に監査を始める")
    answer = {"covering": lambda: [covering], "silent": silent, "idle": lambda: [idle]}[second]
    monkeypatch.setattr(world, "audit_remotes", answer)
    started = supervisor._plan_audit(recheck)
    assert started == (second != "covering"), _REMOTE_SILENCE.violated(
        "照会し直しの結果を使わない" if second == "covering" else "続けて答えない時に監査を始めない"
    )
    if second == "silent":
        monkeypatch.setattr(world, "audit_remotes", silent)
        assert supervisor._plan_audit(recheck + 3600), _REMOTE_SILENCE.violated("初回から答えない時に監査を始めない")


def test_remote_silence_after_a_late_recheck_is_rechecked_again(request, tmp_path, monkeypatch):
    MUTANTS.apply(request)
    world = World()
    supervisor = Supervisor(tmp_path / "supervisor", world)
    local = supervisor_audit.local_key()
    covering = place_status.RemoteState(
        "peer", "peer", place_status.RUNNING, "Linux", {"age": 600, "status": "success", "places": [local]}
    )
    monkeypatch.setattr(world, "audit_remotes", lambda: [covering])
    supervisor._plan_audit(NOW)
    monkeypatch.setattr(world, "audit_remotes", lambda: [place_status.RemoteState("peer", "peer", place_status.UNANSWERED)])
    assert not supervisor._plan_audit(supervisor.state.audit_retry_at)
    late = supervisor.state.audit_retry_at + 3600
    assert not supervisor._plan_audit(late), _REMOTE_SILENCE.violated("遅れた照会し直しの無応答で監査を始める")
    assert supervisor._plan_audit(supervisor.state.audit_retry_at), _REMOTE_SILENCE.violated("続けて答えない時に監査を始めない")


def test_remote_silence_of_another_place_is_rechecked(request, tmp_path, monkeypatch):
    MUTANTS.apply(request)
    world = World()
    supervisor = Supervisor(tmp_path / "supervisor", world)
    local = supervisor_audit.local_key()

    def running(name, places):
        return place_status.RemoteState(
            name, name, place_status.RUNNING, "Linux", {"age": 600, "status": "success", "places": places}
        )

    def silent(name):
        return place_status.RemoteState(name, name, place_status.UNANSWERED)

    monkeypatch.setattr(world, "audit_remotes", lambda: [running("a", [local]), running("b", [])])
    assert not supervisor._plan_audit(NOW)
    monkeypatch.setattr(world, "audit_remotes", lambda: [silent("a"), running("b", [])])
    assert not supervisor._plan_audit(supervisor.state.audit_retry_at)
    monkeypatch.setattr(world, "audit_remotes", lambda: [running("a", []), silent("b")])
    assert not supervisor._plan_audit(supervisor.state.audit_retry_at), _REMOTE_SILENCE.violated(
        "別の場所の1回の無応答で監査を始める"
    )
    assert supervisor._plan_audit(supervisor.state.audit_retry_at), _REMOTE_SILENCE.violated("続けて答えない時に監査を始めない")


def test_audit_plan_logs_each_place(request, tmp_path, monkeypatch, capsys):
    MUTANTS.apply(request)
    world = World()
    supervisor = Supervisor(tmp_path / "supervisor", world)
    local = supervisor_audit.local_key()
    covering = place_status.RemoteState(
        "peer", "peer", place_status.RUNNING, "Linux", {"age": 600, "status": "success", "places": [local]}
    )
    other = place_status.RemoteState("other", "other", place_status.STOPPED)
    monkeypatch.setattr(world, "audit_remotes", lambda: [covering, other])
    supervisor._plan_audit(NOW)
    monkeypatch.setattr(
        world, "audit_remotes", lambda: [place_status.RemoteState("peer", "peer", place_status.UNANSWERED), other]
    )
    supervisor._plan_audit(supervisor.state.audit_retry_at)
    supervisor._plan_audit(supervisor.state.audit_retry_at)
    lines = [line for line in capsys.readouterr().out.splitlines() if "監査役の起動の判断:" in line]
    assert len(lines) == 3, _REMOTE_SILENCE.violated("判断の照会結果がログにない")
    assert all("other 停止" in line for line in lines), _REMOTE_SILENCE.violated("判断の照会結果がログにない")
    assert "peer 稼働中（監査 success 600秒前" in lines[0] and "見送る" in lines[0]
    assert "peer 応答なし" in lines[1] and "照会し直す" in lines[1]
    assert "peer 応答なし" in lines[2] and "起動する" in lines[2]


def test_remote_silence_from_the_start_audits(request, tmp_path, monkeypatch):
    MUTANTS.apply(request)
    world = World()
    supervisor = Supervisor(tmp_path / "supervisor", world)
    monkeypatch.setattr(world, "audit_remotes", lambda: [place_status.RemoteState("peer", "peer", place_status.UNANSWERED)])
    assert supervisor._plan_audit(NOW), _REMOTE_SILENCE.violated("初回から答えない時に監査を始めない")


MUTANTS = Mutants(
    "AGENT_TOOLKIT_SUPERVISOR_AUDIT_INTERLEAVINGS_MUTANT",
    (
        Mutant(
            "remote-silence-trusted",
            "直前に稼働中だった場所が1回答えないだけで、照会し直さずに監査役を起動する。",
            _REMOTE_SILENCE,
            (Swap(supervisor_audit, "_silenced", lambda _real: lambda *_args: []),),
            ("test_remote_silence_is_rechecked_once",),
            detail="1回の無応答で監査を始める",
        ),
        Mutant(
            "remote-silence-always-rechecked",
            "直前に稼働中でなかった場所の無応答でも照会し直し、監査役の起動を5分待つ。",
            _REMOTE_SILENCE,
            (Swap(supervisor_audit, "_silenced", lambda real: lambda *args: real(*args) or ["peer"]),),
            ("test_remote_silence_is_rechecked_once", "test_remote_silence_from_the_start_audits"),
            detail="初回から答えない時に監査を始めない",
        ),
        Mutant(
            "audit-turn-kept",
            "直前に監査した場所も、相手を待たずに次の監査を始める。",
            _TURNS,
            (Swap(supervisor_audit, "_goes_first", lambda _real: lambda *_args: False),),
            ("test_two_places_take_turns_auditing",),
        ),
        Mutant(
            "audit-turn-by-age-only",
            "ほぼ同時に始めた2か所が、照会の遅れで食い違う順番のまま次を始める。",
            _TURNS,
            (Swap(supervisor_audit, "_SAME_START_SECONDS", lambda _real: 0),),
            ("test_two_places_take_turns_auditing",),
        ),
        Mutant(
            "remote-audit-ignored",
            "別の場所の監査を無視して、監査役を起動する。",
            _REMOTE_AUDIT,
            (Swap(sv.Supervisor, "_plan_audit", lambda _real: lambda *_args: True),),
            ("test_remote_audit_retry",),
            detail="別の場所の監査を見落とした",
        ),
    ),
)
