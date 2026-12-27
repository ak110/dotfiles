from __future__ import annotations

import collections
import copy
import datetime
import json
import os
import pathlib
import subprocess
import time
from collections.abc import Iterator
from typing import Any, NamedTuple
from unittest.mock import Mock

import pytest

from agent_toolkit._atk.loop import launches, supervisor_records
from agent_toolkit._atk.loop import scheduled_release as schedule
from agent_toolkit._testing.exhaustive_marks import HEAVY_SCENARIO_MARKS
from agent_toolkit._testing.interleaving_mutants import Mutant, Mutants, Swap
from agent_toolkit._testing.interleaving_properties import Property

_ALL = os.environ.get("AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS") == "all"
_OWNER = "owner"
_START = time.mktime((2026, 12, 21, 2, 1, 0, 0, 0, -1))
_TICK = 61
_LONG = 1801
_SLOT = 6 * 3600
_FIX = "f" * 40
_LIVE = ("pending", "running")
_FAVORABLE_TICKS = 40

_SINGLE = Property(
    "公開担当は1人だけ",
    "公開担当が動くか始まるのを待つ間に、別の公開担当を起動しない",
    "同じ便を2回公開するか、2つの公開が互いのリリースブランチを壊す",
)
_SUPERSEDED = Property(
    "入れ替わった試行は公開できない",
    "便の今の試行だけが、公開の前の照合を通る",
    "見限った担当が後任と並んで公開する",
)
_PROMPT = Property(
    "起動した担当は待たずに始められる",
    "動いている今の試行の担当は、常駐が次の点検で記録する前でも、公開の前の照合を通る",
    "担当が始めた直後に断られ、待ってからやり直す",
)
_CONTINUED = Property(
    "始まった便を見送らない",
    "担当が始まった便は、次の便の締切を過ぎても見送りにしない",
    "公開の途中で止まった便の採番の戻しや検収が、誰にも引き継がれない",
)
_CANDIDATE = Property(
    "確定した候補を替えない",
    "ある試行が候補を確定したら、後の試行も同じ候補を使う",
    "確かめた候補と違うコミットを、同じ便で公開する",
)
_TRUTHFUL = Property(
    "起きていない結末を記録しない",
    "公開済みは公開された便だけに、候補なしは担当が候補なしと判定した便だけに記録する",
    "公開されていない便が終わった扱いになる",
)
_SURVIVES = Property(
    "点検を例外で終えない",
    "担当の記録が壊れていても、点検は例外を出さずに終わる",
    "定時便の点検が毎回失敗し、どの便も進まない",
)
_FINISHES = Property(
    "いつかは終わる",
    "失敗が起きなくなれば、どの便も終わるか、理由を残して再試行をやめる",
    "便が未処理のまま残り続ける",
)


class _Killed(BaseException):
    pass


class _Violated(Exception):
    pass


class _Move(NamedTuple):
    seconds: int
    event: tuple[str, ...]
    start: str
    info: str

    @property
    def faults(self) -> int:
        return (self.event[0] not in _HARMLESS) + (self.start not in ("started", "pending")) + (self.info != "ok")


_HARMLESS = {"none", "begin", "merge", "publish"}
_STARTS = ("started", "pending", "full", "failed", "quota", "killed")
_ENDINGS = ("publish", "lost", "nothing", "waiting", "step", "broken-candidate", "broken-result", "broken-progress", "die")


def _oid(number: int) -> str:
    return f"{number:040x}"


class _World:
    def __init__(self, directory: pathlib.Path, repo: pathlib.Path) -> None:
        self.directory = directory
        self.repo = repo
        self.state: dict[str, Any] = {
            "now": _START,
            "files": {},
            "workers": {},
            "published": {},
            "heads": {},
            "confirmed": {},
            "empty": [],
            "other": False,
            "merged": False,
            "killed": False,
            "jumped": False,
        }
        self.move = _Move(0, ("none",), "started", "ok")
        self.consulted: set[str] = set()

    def restore(self, state: dict[str, Any]) -> None:
        self.state = copy.deepcopy(state)
        for path in sorted(self.directory.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            else:
                path.rmdir()
        for name, text in self.state["files"].items():
            path = self.directory / name
            if text is None:
                path.mkdir(parents=True, exist_ok=True)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    def save(self) -> dict[str, Any]:
        self.state["files"] = {
            path.relative_to(self.directory).as_posix(): path.read_text(encoding="utf-8") if path.is_file() else None
            for path in sorted(self.directory.rglob("*"))
        }
        return self.state

    def rows(self) -> dict[str, dict[str, Any]]:
        path = self.directory / "scheduled-releases.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def live(self) -> list[str]:
        found = [key for key, worker in self.state["workers"].items() if worker in _LIVE]
        return [*found, *(["別の公開担当"] if self.state["other"] else [])]

    def listing(self, *_args: Any, **_options: Any) -> subprocess.CompletedProcess[str]:
        rows = [
            {"session_id": launches.session_id(_OWNER, key), "label": "定時公開", "status": worker}
            for key, worker in self.state["workers"].items()
        ]
        if self.state["other"]:
            rows.append({"session_id": "other", "label": "公開", "status": "running"})
        return subprocess.CompletedProcess([], 0, json.dumps({"sessions": rows}), "")

    def git(self, argv: list[str], **_options: Any) -> subprocess.CompletedProcess[str]:
        published = self.state["published"]
        if argv[0] == "log":
            lines = [f"{head} Merge pull request #1 from ak110/{branch}" for branch, head in published.items()]
            return subprocess.CompletedProcess(argv, 0, "\n".join(lines), "")
        _command, _option, commit, head = argv
        if head == "origin/develop":
            contained = self.state["merged"] and commit == _FIX
        elif head == "origin/master":
            contained = commit in published.values()
        else:
            contained = self.state["heads"].get(head) in (commit, "すべて")
        return subprocess.CompletedProcess(argv, 0 if contained else 1, "", "")

    def start(self, key: str, _arguments: Any) -> supervisor_records.Launch:
        workers = self.state["workers"]
        session = launches.session_id(_OWNER, key)
        if key not in workers:
            self.consulted.add("start")
            outcome = self.move.start
            if outcome == "full":
                return supervisor_records.Launch("full")
            if outcome in ("failed", "quota"):
                workers[key] = "refused"
                failure = {"kind": "quota_exhausted", "excluded": []} if outcome == "quota" else None
                return supervisor_records.Launch("failed", detail="失敗", failure=failure)
            if live := self.live():
                raise _Violated(_SINGLE.violated(f"{'、'.join(live)}がいる間に{key}を起動した"))
            workers[key] = "pending" if outcome == "pending" else "running"
            if outcome == "killed":
                self.state["killed"] = True
                raise _Killed
        if workers[key] == "refused":
            return supervisor_records.Launch("failed", detail="失敗")
        if workers[key] == "pending":
            return supervisor_records.Launch("pending")
        return supervisor_records.Launch("started", session)

    def info(self, session: str) -> supervisor_records.SessionInfo:
        self.consulted.add("info")
        if self.move.info != "ok":
            return supervisor_records.SessionInfo("unreachable")
        (status,) = [worker for key, worker in self.state["workers"].items() if launches.session_id(_OWNER, key) == session]
        return supervisor_records.SessionInfo(status)

    def tick(self, move: _Move) -> None:
        self.move = move
        self.consulted = set()
        self.state["killed"] = False
        self.state["jumped"] |= move.seconds == _SLOT
        self.happen(move.event)
        self.admit()
        self.advance()
        self.judge()
        self.admit()

    def admit(self) -> None:
        for key, worker in self.state["workers"].items():
            if worker == "running":
                try:
                    self.confirm(key)
                except ValueError as error:
                    raise _Violated(_PROMPT.violated(f"動いている{key}が断られた: {error}")) from error

    def advance(self) -> None:
        self.state["now"] += self.move.seconds
        ops = Mock(start=self.start, info=self.info)
        try:
            schedule.advance(self.directory, ops, _OWNER, self.state["now"])
        except _Killed:
            return
        except _Violated:
            raise
        except Exception as error:
            raise _Violated(_SURVIVES.violated(repr(error))) from error

    def confirm(self, key: str) -> dict[str, Any] | None:
        stamp = key.split("-")[1]
        cutoff = datetime.datetime.fromtimestamp(int(stamp), datetime.UTC)
        return schedule.confirmed_evidence(self.directory / key / "candidate.json", cutoff)

    def _candidate(self, key: str) -> str | None:
        stamp = key.split("-")[1]
        confirmed = self.state["confirmed"]
        try:
            evidence = self.confirm(key)
        except ValueError:
            return None
        if evidence is None:
            # 引き継ぎの漏れが必ず別の値として現れるよう、選ぶたびに新しいコミットにする。
            # pyfltr: allow-comment(判断の理由)
            candidate = _oid(len(self.state["workers"]) * 16 + len(self.state["heads"]) + 1)
            evidence = {"cutoff": self.rows()[stamp]["cutoff"], "exit": 0, "candidate": candidate, "ci_run": "ci"}
            (self.directory / key / "candidate.json").write_text(json.dumps(evidence), encoding="utf-8")
        if confirmed.setdefault(stamp, evidence["candidate"]) != evidence["candidate"]:
            raise _Violated(_CANDIDATE.violated(f"{key}が、前の試行の候補と違う候補を使った"))
        return str(evidence["candidate"])

    def end(self, key: str, ending: str) -> None:
        stamp = key.split("-")[1]
        base = self.directory / key
        workers = self.state["workers"]
        if ending == "die":
            workers[key] = "failed"
            return
        if ending == "nothing":
            if self.rows()[stamp].get("evidence") is None and stamp not in self.state["confirmed"]:
                evidence = {"cutoff": self.rows()[stamp]["cutoff"], "exit": 1, "candidate": None, "reason": "変更なし"}
                (base / "candidate.json").write_text(json.dumps(evidence), encoding="utf-8")
                self.state["empty"].append(stamp)
            workers[key] = "completed"
            return
        candidate = self._candidate(key)
        if candidate is None:
            return
        workers[key] = "completed"
        if ending in ("publish", "lost", "broken-result"):
            head = self._publish(stamp, candidate)
            result = json.dumps({"outcome": "released", "candidate": candidate, "head": head})
            if ending == "lost":
                workers[key] = "interrupted"
            else:
                (base / "result.json").write_text(result if ending == "publish" else result[:-9], encoding="utf-8")
        elif ending == "waiting":
            progress = {"reason": "CIの修正待ち", "step": "工程3", "wait_for": _FIX}
            (base / "progress.json").write_text(json.dumps(progress), encoding="utf-8")
        elif ending == "step":
            (base / "progress.json").write_text(json.dumps({"reason": "中断", "step": "工程6"}), encoding="utf-8")
        elif ending == "broken-progress":
            (base / "progress.json").write_text("[]", encoding="utf-8")
        elif (base / "candidate.json").exists():
            (base / "candidate.json").write_text("{", encoding="utf-8")
            self.state["confirmed"].pop(stamp)

    def _publish(self, stamp: str, candidate: str | None) -> str:
        slot = self.rows()[stamp]["slot"]
        branch = f"release/{slot[:10]}-{slot[11:13]}"
        published = self.state["published"]
        if branch not in published:
            published[branch] = _oid(0xE000 + len(published))
            self.state["heads"][published[branch]] = candidate or "すべて"
        return published[branch]

    def happen(self, event: tuple[str, ...]) -> None:
        match event:
            case ("begin", key):
                self.state["workers"][key] = "running"
            case ("merge",):
                self.state["merged"] = True
            case ("other-starts",):
                self.state["other"] = True
            case ("other-publishes",):
                self.state["other"] = False
                self._publish(max(self.rows()), None)
            case (ending, key):
                self.end(key, ending)

    def events(self) -> Iterator[tuple[str, ...]]:
        yield ("none",)
        for key, worker in self.state["workers"].items():
            if worker == "pending":
                yield ("begin", key)
            elif worker == "running":
                yield from ((ending, key) for ending in _ENDINGS)
        if not self.state["merged"] and any("wait_for" in row for row in self.rows().values()):
            yield ("merge",)
        if self.state["other"]:
            yield ("other-publishes",)
        elif self.rows() and not self.live():
            yield ("other-starts",)

    def judge(self) -> None:
        rows = self.rows()
        begun = {key.split("-")[1] for key, worker in self.state["workers"].items() if worker != "refused"}
        for stamp, row in rows.items():
            slot = row["slot"]
            if not row.get("done"):
                continue
            if row["status"].startswith("見送り") and stamp in begun and not row.get("stopped"):
                raise _Violated(_CONTINUED.violated(f"{row['status']}"))
            if row["status"].startswith("公開済み") and f"release/{slot[:10]}-{slot[11:13]}" not in self.state["published"]:
                raise _Violated(_TRUTHFUL.violated("公開していない便を公開済みにした"))
            if row["status"].startswith("候補なし") and stamp not in self.state["empty"]:
                raise _Violated(_TRUTHFUL.violated("候補なしの判定がない便を終えた"))
        for key in self.state["workers"]:
            try:
                self.confirm(key)
            except ValueError:
                continue
            row = rows[key.split("-")[1]]
            replaced = key != f"release-{key.split('-')[1]}-{row['attempt']}"
            if replaced or row.get("session") not in (None, launches.session_id(_OWNER, key)):
                raise _Violated(_SUPERSEDED.violated(f"担当でない{key}が照合を通った"))

    def finish(self) -> None:
        for _ in range(_FAVORABLE_TICKS):
            rows = [row for row in self.rows().values() if not row.get("done") and not row.get("stopped")]
            if self.rows() and not rows:
                return
            self.state["merged"] = True
            if self.state["other"]:
                self.happen(("other-publishes",))
            for key, worker in list(self.state["workers"].items()):
                if worker == "pending":
                    self.happen(("begin", key))
                elif worker == "running":
                    self.end(key, "publish")
            wait = min((row.get("retry", 0) for row in rows), default=0) - self.state["now"]
            self.move = _Move(max(_TICK, int(wait) + 1), ("none",), "started", "ok")
            self.advance()
            self.judge()
        raise _Violated(_FINISHES.violated(f"{_FAVORABLE_TICKS}回点検しても終わらない: {rows[0]['status']}"))

    def fingerprint(self) -> str:
        state = {name: value for name, value in self.state.items() if name not in ("now", "files")}
        rows = self.rows()
        for row in rows.values():
            row["status"] = row["status"][:3]
            row.pop("failure", None)
            row["retry"] = max(0, int(row.get("retry", 0) - self.state["now"]))
            if "since" in row:
                row["since"] = True
        files = {name: text for name, text in self.state["files"].items() if name != "scheduled-releases.json"}
        return json.dumps([state, rows, files], sort_keys=True)


def _moves(world: _World) -> Iterator[_Move]:
    # 常駐は、止まっても次の便の締切より前に起動し直すものとする。 pyfltr: allow-comment(判断の理由)
    waits = [_TICK] if world.state["killed"] else [_TICK, _LONG]
    if not world.state["killed"] and not world.state["jumped"] and world.rows():
        waits.append(_SLOT)
    for event in world.events():
        for seconds in waits:
            yield _Move(seconds, event, "started", "ok")


@pytest.fixture(name="world")
def _world(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> _World:
    repo, directory = tmp_path / "repo", tmp_path / "supervisor"
    marker = repo / ".claude/skills/release-dotfiles/scheduled.md"
    marker.parent.mkdir(parents=True)
    marker.touch()
    directory.mkdir()
    world = _World(directory, repo)
    monkeypatch.setattr(schedule.publication_scope, "repositories", lambda: {"repo": {"path": str(repo)}})
    monkeypatch.setattr(schedule.publisher, "get_publisher", lambda _name: schedule.publisher.here())
    monkeypatch.setattr(schedule.publication_workers.session_registry, "resolve", lambda _session: Mock(resume_info=None))
    monkeypatch.setattr(schedule.publication_workers.publication_mark, "repository", lambda _session: repo)
    monkeypatch.setattr(schedule.children, "atk", world.listing)
    monkeypatch.setattr(schedule.git, "run", world.git)
    monkeypatch.setattr(schedule, "atomic_write", lambda path, text: path.write_text(text, encoding="utf-8"))
    return world


def _strict_finish(real: Any) -> Any:
    def run(repo: pathlib.Path, base: pathlib.Path, *values: Any) -> None:
        if (base / "result.json").exists():
            json.loads((base / "result.json").read_text(encoding="utf-8"))
        real(repo, base, *values)

    return run


def _without_attempt(_real: Any) -> Any:
    def run(receipt: pathlib.Path, cutoff: datetime.datetime) -> dict[str, Any] | None:
        row = schedule._read(receipt.parent.parent / "scheduled-releases.json")[str(int(cutoff.timestamp()))]
        if row.get("done"):
            raise ValueError
        return row.get("evidence")

    return run


def _wait_for_record(real: Any) -> Any:
    def run(receipt: pathlib.Path, cutoff: datetime.datetime) -> dict[str, Any] | None:
        evidence = real(receipt, cutoff)
        row = schedule._read(receipt.parent.parent / "scheduled-releases.json")[str(int(cutoff.timestamp()))]
        if not row.get("session"):
            raise ValueError("担当が確定していない")
        return evidence

    return run


def _forget_evidence(real: Any) -> Any:
    def run(*values: Any) -> dict[str, Any] | None:
        real(*values)
        return None

    return run


MUTANTS = Mutants(
    "AGENT_TOOLKIT_SCHEDULED_RELEASE_INTERLEAVINGS_MUTANT",
    (
        Mutant(
            "skip-interrupted",
            "担当がいなければ、途中で止まった便も次の便の締切で見送る。",
            _CONTINUED,
            (Swap(schedule, "_idle", lambda _real: lambda row: "session" not in row and "since" not in row),),
        ),
        Mutant(
            "skip-undecided",
            "起動を受け付けた後の確定待ちの便を、次の便の締切で見送る。",
            _CONTINUED,
            (Swap(schedule, "_idle", lambda _real: lambda row: "session" not in row and "previous" not in row),),
        ),
        Mutant(
            "ignore-publisher",
            "ほかの公開担当を確かめずに起動する。",
            _SINGLE,
            (Swap(schedule, "_busy", lambda _real: lambda *_values: []),),
        ),
        Mutant(
            "own-worker-blocks",
            "起動の直後に常駐が止まって記録できなかった自分の担当を、ほかの公開担当と数える。",
            _CONTINUED,
            (Swap(schedule, "_busy", lambda real: lambda owner, repo, _key: real(owner, repo, "")),),
        ),
        Mutant(
            "accept-superseded",
            "公開の前の照合で、試行の番号を比べない。",
            _SUPERSEDED,
            (Swap(schedule, "confirmed_evidence", _without_attempt),),
        ),
        Mutant(
            "wait-for-record",
            "公開の前の照合で、常駐が次の点検で担当を記録するまで断る。",
            _PROMPT,
            (Swap(schedule, "confirmed_evidence", _wait_for_record),),
        ),
        Mutant(
            "forget-candidate",
            "後の試行へ、確定済みの候補を渡さない。",
            _CANDIDATE,
            (Swap(schedule, "confirmed_evidence", _forget_evidence),),
        ),
        Mutant(
            "strict-result",
            "壊れた結果の記録を、担当の終了を片付ける前に読んで失敗する。",
            _FINISHES,
            (Swap(schedule, "_finish", _strict_finish),),
        ),
    ),
)


@pytest.mark.parametrize(
    ("depth", "limit"),
    [
        pytest.param(3, 2, id="short", marks=pytest.mark.cpu_limit(9.0, reason="点検3回までの組を列挙する")),
        pytest.param(
            5,
            3,
            id="deep",
            marks=[
                pytest.mark.skipif(
                    not _ALL,
                    reason="重い検査のため通常の試験から外す。"
                    "実行方法は.claude/skills/process-loop-supervisor-interleavings/SKILL.md",
                ),
                *HEAVY_SCENARIO_MARKS,
            ],
        ),
    ],
)
def test_every_order_keeps_one_publication_and_finishes(
    request: pytest.FixtureRequest, world: _World, depth: int, limit: int
) -> None:
    MUTANTS.apply(request)
    seen: set[str] = set()
    outcomes: collections.Counter[str] = collections.Counter()
    queue: collections.deque[tuple[dict[str, Any], int, tuple[_Move, ...]]] = collections.deque([(world.state, 0, ())])
    steps = 0
    while queue:
        state, faults, history = queue.popleft()
        world.restore(state)
        moves = list(_moves(world))
        while moves:
            move = moves.pop()
            if faults + move.faults > limit:
                continue
            world.restore(state)
            steps += 1
            try:
                world.tick(move)
                if move.start == "started" and "start" in world.consulted:
                    moves += [move._replace(start=name) for name in _STARTS[1:]]
                if move.info == "ok" and "info" in world.consulted:
                    moves.append(move._replace(info="unreachable"))
                after = copy.deepcopy(world.save())
                if (mark := world.fingerprint()) in seen:
                    continue
                seen.add(mark)
                outcomes.update(row["status"].partition("（")[0].split()[0] for row in world.rows().values())
                if len(history) + 1 < depth:
                    queue.append((after, faults + move.faults, (*history, move)))
                world.finish()
            except _Violated as error:
                trace = "\n".join(f"  {taken}" for taken in (*history, move))
                pytest.fail(f"{error}\n手順:\n{trace}", pytrace=False)
    print(f"定時便: 状態{len(seen)}、点検{steps}、結末{dict(outcomes)}")
    assert {"公開済み", "候補なし", "見送り"} <= outcomes.keys()
