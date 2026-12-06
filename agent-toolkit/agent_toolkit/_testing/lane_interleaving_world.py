"""レーンの網羅検査の偽のagents_serverとWIキュー。要求IDと配送IDの記録は実物と同じく冪等にする。  pyfltr: allow-comment

手順と性質は`.claude/skills/lane-machine-interleavings/SKILL.md`にある。
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import pathlib
import re
import subprocess
import typing
from collections.abc import Callable, Iterator, Sequence

from agent_toolkit._atk.loop import model as m

P = m.LanePhase
NOW = 1_800_000_000.0
HEAD = "a" * 40
SCHEDULER = "x"
REPO = "r"
KEYED_VERBS = frozenset({"実装開始", "統合許可"})
REDO_VERBS = frozenset({"報告の不足", "続行", "レビュー指摘の対応をせよ"})


class Crash(BaseException):
    """作用の途中でスケジューラーが止まった（外部の結果は残り、操作の結果は記録されない）。  pyfltr: allow-comment"""


class Blocked(BaseException):
    """作用が外部の完了を待とうとした（同期の起動や起動中の確定の待ち）。  pyfltr: allow-comment"""


class Held(BaseException):
    """受理の後も返らない呼び出し（killが担当の終了を待ち続ける）。レーンの仕事は残る。  pyfltr: allow-comment"""


@dataclasses.dataclass
class World:
    """agents_serverとWIキューの実物の状態。  pyfltr: allow-comment"""

    wis: dict[str, tuple[str, ...]]
    queue: dict[str, tuple[str, str | None]]
    launches: dict[str, dict[str, typing.Any]] = dataclasses.field(default_factory=dict)
    sessions: dict[str, dict[str, typing.Any]] = dataclasses.field(default_factory=dict)
    deliveries: dict[str, str] = dataclasses.field(default_factory=dict)
    received: list[tuple[str, str, str | None, str]] = dataclasses.field(default_factory=list)
    integrated: set[str] = dataclasses.field(default_factory=set)
    settled: dict[str, str] = dataclasses.field(default_factory=dict)
    """担当が統合とともに処置してキューを離れたWI（WI名→状態）。  pyfltr: allow-comment"""
    journal: list[dict[str, typing.Any]] = dataclasses.field(default_factory=list)
    records: dict[str, dict[str, typing.Any]] = dataclasses.field(default_factory=dict)
    """スケジューラーの会話が持つレーンの所有登録（lane_id→登録）。`atk lane create`が作る。  pyfltr: allow-comment"""
    counter: int = 0

    def session(self, lane_id: str, *received: tuple[str, str | None]) -> str:
        self.counter += 1
        sid = f"s-{self.counter}"
        self.sessions[sid] = {"lane": lane_id, "status": "running", "received": list(received), "reported": [], "turns": 0}
        return sid

    def turn_ends(self, sid: str, clock: float) -> None:
        """担当がturnを終える。agents_serverは待機記録に終了の行（completed）を追記する。  pyfltr: allow-comment"""
        item = self.sessions[sid]
        item["status"] = "completed"
        item["turns"] += 1
        at = datetime.datetime.fromtimestamp(clock, tz=datetime.UTC).isoformat()
        row = {"seq": len(self.journal) + 1, "keys": [f"end:{sid}:{item['turns']}:{at}"], "row": {"status": "completed"}}
        self.journal.append(row)

    def running(self, lane_id: str) -> list[str]:
        return [sid for sid, item in self.sessions.items() if item["lane"] == lane_id and item["status"] == "running"]

    def key(self) -> object:
        return [
            sorted(self.queue.items()),
            sorted(self.launches.items()),
            sorted(self.sessions.items()),
            sorted(self.deliveries.items()),
            sorted(self.received),
            sorted(self.integrated),
            sorted(self.settled.items()),
            self.journal,
            sorted((lane_id, record["ready"]) for lane_id, record in self.records.items()),
        ]


class Oracle:
    """作用の中の非決定の選択。強制した列の後は先頭を選び、選んだ位置と幅を記録する。  pyfltr: allow-comment"""

    def __init__(self, forced: Sequence[int], faults: int) -> None:
        self.forced = list(forced)
        self.taken: list[int] = []
        self.widths: list[int] = []
        self.faults = faults
        self.labels: list[str] = []

    def pick(self, *options: str) -> str:
        """先頭は正常、それ以降は障害の選択肢。障害の予算が尽きたら正常だけにする。  pyfltr: allow-comment"""
        allowed = options if self.faults > 0 else options[:1]
        index = self.forced[len(self.taken)] if len(self.taken) < len(self.forced) else 0
        self.taken.append(index)
        self.widths.append(len(allowed))
        if index > 0:
            self.faults -= 1
        self.labels.append(allowed[index])
        return allowed[index]


def choices(run: Callable[[Oracle], typing.Any], faults: int) -> Iterator[tuple[Oracle, typing.Any]]:
    stack: list[list[int]] = [[]]
    while stack:
        forced = stack.pop()
        oracle = Oracle(forced, faults)
        yield oracle, run(oracle)
        for position in range(len(forced), len(oracle.widths)):
            for alternative in range(1, oracle.widths[position]):
                stack.append([*oracle.taken[:position], alternative])


def _done(payload: dict[str, typing.Any], code: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, json.dumps(payload, ensure_ascii=False), stderr)


class Server:
    """`atk agents`・`atk wi`の応答。要求IDと配送IDの記録は実物と同じく冪等にする。  pyfltr: allow-comment"""

    def __init__(self, world: World, oracle: Oracle) -> None:
        self.world = world
        self.oracle = oracle

    def crash_point(self) -> None:
        if self.oracle.pick("continue", "crash") == "crash":
            raise Crash

    def __call__(self, args: Sequence[str], **_kwargs: typing.Any) -> subprocess.CompletedProcess[str]:
        args = list(args)
        verb = tuple(args[:2])
        handler = {
            ("agents", "start-status"): self._status,
            ("agents", "start-submit"): self._submit,
            ("agents", "start"): self._handoff,
            ("agents", "send-message"): self._send,
            ("agents", "kill"): self._kill,
            ("agents", "show"): self._show,
            ("wi", "return-to-inbox"): self._return,
            ("lane", "create"): self._create,
            ("lane", "delete"): self._delete,
        }.get(verb)
        return handler(args) if handler else _done({})

    def _status(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        rid = json.loads(args[3])["request_id"]
        record = self.world.launches.get(rid)
        if record is None:
            return _done({"request_id": rid, "request_status": "not_found"})
        value: dict[str, typing.Any] = {"request_id": rid, "request_status": record["state"]}
        if record["state"] == "started":
            value["session_id"] = record["session"]
        if record["candidate"] and record["state"] in ("pending", "unknown"):
            value["handoff_candidate"] = record["candidate"]
        if record["state"] == "failed":
            value["diagnostics"] = ["起動に失敗した"]
        return _done(value)

    def _submit(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        payload = json.loads(pathlib.Path(args[3]).read_text(encoding="utf-8"))
        rid = payload["request_id"]
        if "handoff_from" in payload["arguments"]:
            return self._submit_handoff(rid, payload["arguments"]["handoff_from"])
        lane_id = payload["arguments"]["lane"]
        if rid not in self.world.launches:
            choice = self.oracle.pick("started", "pending", "unknown_launched", "unknown_none", "refused")
            record: dict[str, typing.Any] = {"lane": lane_id, "state": "pending", "session": None, "candidate": None}
            if choice == "started":
                record.update(state="started", session=self.world.session(lane_id))
            elif choice.startswith("unknown"):
                record["state"] = "unknown"
                if choice == "unknown_launched":
                    self.world.session(lane_id)
            elif choice == "refused":
                record["state"] = "failed"
            self.world.launches[rid] = record
            self.crash_point()
        return self._status(["", "", "", json.dumps({"request_id": rid})])

    def _handoff(self, _args: list[str]) -> subprocess.CompletedProcess[str]:
        """同期のstart。サービスは後任の起動の完了まで応答しないので、統括のスレッドで待つことになる。  pyfltr: allow-comment"""
        raise Blocked

    def _submit_handoff(self, rid: str, predecessor: str) -> subprocess.CompletedProcess[str]:
        """引き継ぎの非同期受付。前任ごとの記録を予約してから応答し、後任の起動は応答の後に進む。  pyfltr: allow-comment"""
        if rid in self.world.launches:
            return self._status(["", "", "", json.dumps({"request_id": rid})])
        lane_id = self.world.sessions[predecessor]["lane"]
        choice = self.oracle.pick("started", "pending", "unknown_candidate", "unknown_none", "failed")
        record: dict[str, typing.Any] = {"lane": lane_id, "state": "failed", "session": None, "candidate": None}
        if choice == "started":
            record.update(state="started", session=self.world.session(lane_id))
        elif choice in ("pending", "unknown_candidate"):
            record.update(state=choice.removesuffix("_candidate"), candidate=self.world.session(lane_id))
        elif choice == "unknown_none":
            record["state"] = "unknown"
        self.world.launches[rid] = record
        self.crash_point()
        return self._status(["", "", "", json.dumps({"request_id": rid})])

    def _send(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        arguments = json.loads(args[3])
        sid, did = arguments["session_id"], arguments["delivery_id"]
        target = self.world.sessions.get(sid)
        if target is None or target["status"] == "lost":
            return _done({}, 1, f"unknown session: {sid}")
        if target["status"] not in ("running", "completed"):
            return _done({"delivery": "reply_handoff_required"})
        known = self.world.deliveries.get(f"{sid}|{did}")
        if known is not None:
            return _done({"delivery": "reply_duplicate" if known == "accepted" else "reply_ambiguous"})
        choice = self.oracle.pick("accepted", "ambiguous_accepted", "ambiguous_lost", "failed")
        if choice != "failed":
            verb = arguments.get("instruction") or arguments["prompt"].split(":")[0]
            found = re.search(r"承認HEAD: ([0-9a-f]{40})", arguments.get("supplement", ""))
            head = found.group(1) if found else None
            accepted = choice != "ambiguous_lost"
            self.world.deliveries[f"{sid}|{did}"] = "accepted" if accepted else "reserved"
            self.world.received.append((sid, verb, head, did))
            if accepted:
                # turnを終えた担当は、受けた入力で次のturnを始める。  # pyfltr: allow-comment
                target["status"] = "running"
                target["received"].append((verb, head))
                if verb in REDO_VERBS:
                    # 追い指示を受けた担当は相の作業をやり直し、同じ種類の報告をもう一度出せる。  # pyfltr: allow-comment
                    target["reported"] = [kind for kind in target["reported"] if kind == "blocked"]
        self.crash_point()
        delivery = {"accepted": "reply_started", "failed": "reply_failed"}.get(choice, "reply_ambiguous")
        return _done({"delivery": delivery})

    def _kill(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        """中断の受理。担当が止まる、止まらずに返る、終了を待ち続けて返らない（held）のどれか。  pyfltr: allow-comment"""
        target = self.world.sessions.get(json.loads(args[3])["session_id"])
        if target is not None and target["status"] == "running":
            choice = self.oracle.pick("stopped", "still_running", "held")
            if choice == "held":
                raise Held
            if choice == "stopped":
                target["status"] = "interrupted"
        self.crash_point()
        return _done({})

    def _create(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        """所有登録と作業ツリーの作成。作成が返らない（held）間にレーンが打ち切られうる。  pyfltr: allow-comment"""
        lane_id = args[args.index("--lane") + 1]
        choice = self.oracle.pick("created", "held", "prepare_failed")
        if choice == "held":
            raise Held
        # 所有登録は準備の前に保存される。準備に失敗しても登録は残り、同じ要求で準備を再開する。  # pyfltr: allow-comment
        record = {
            "record_path": str(Registrations() / f"{lane_id}.json"),
            "worktree": f"/wt/{lane_id}",
            "branch": f"b-{lane_id}",
            "ready": choice == "created",
        }
        self.world.records[lane_id] = record
        if choice == "prepare_failed":
            return _done({}, 1, "prepare failed")
        self.crash_point()
        return _done(record)

    def _delete(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        """統合済みレーンの回収。回収するか、生成物と同定できない無視対象などで資源を保持する（終了1）。  pyfltr: allow-comment

        保持は回収の判定の結果で、操作の失敗（終了2）とは別に扱われる。
        """
        lane_id = args[args.index("--lane") + 1]
        record = self.world.records.get(lane_id)
        if record is None:
            return _done({"removed": [], "retained": []})
        if self.oracle.pick("removed", "retained") == "retained":
            kept = {"record_path": record["record_path"], "reason": "Gitの無視対象または新たな変更がある: notes.txt"}
            return _done({"removed": [], "retained": [kept]}, 1, "警告: 未回収のレーン資源を保持した")
        del self.world.records[lane_id]
        self.crash_point()
        return _done({"removed": [lane_id], "retained": []})

    def _show(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        target = self.world.sessions.get(args[2])
        if target is None or target["status"] == "lost":
            return _done({}, 1, f"unknown session: {args[2]}")
        return _done({"status": target["status"]})

    def _return(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        for name in args[2:]:
            if self.world.queue.get(name, ("", None))[1] == SCHEDULER:
                self.world.queue[name] = ("inbox", None)
        self.crash_point()
        return _done({})


def settled_states(world: World, names: typing.Collection[str]) -> dict[str, str]:
    return {name: state for name, state in world.settled.items() if name in names}


def queue_snapshot(world: World) -> m.QueueSnapshot:
    rows = tuple(
        m.QueueRow(
            file=name, repo=REPO, type="task", state=state, ready=state == "inbox", priority="normal", summary="s", owner=owner
        )
        for name, (state, owner) in sorted(world.queue.items())
    )
    return m.QueueSnapshot(rows=rows)


# 実行中の作用が使う世界と選択。偽のatkの呼び出しがこれを読む。  # pyfltr: allow-comment
CURRENT: list[tuple[World, Oracle]] = []


class Registrations:
    """スケジューラーの所有登録のディレクトリ（`lane_records.session_directory`）。世界の登録を読む。  pyfltr: allow-comment"""

    def __truediv__(self, name: str) -> Registration:
        return Registration(name.removesuffix(".json"))

    def __str__(self) -> str:
        return "/records"


@dataclasses.dataclass(frozen=True)
class Registration:
    lane_id: str

    def exists(self) -> bool:
        return self.lane_id in CURRENT[0][0].records

    def read_text(self, encoding: str = "utf-8") -> str:
        del encoding
        return json.dumps(CURRENT[0][0].records[self.lane_id])

    def __str__(self) -> str:
        return f"/records/{self.lane_id}.json"
