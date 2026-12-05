"""常駐スケジューラーの前景の実行。ロック、周期、作用の実行を担う。  pyfltr: allow-comment

1周期は、受付箱の要求、担当の会話の終了とレーンの報告、判断の子の終了、観測（60秒ごと）、時計の契機をイベントにして畳み込み、
積まれた作用を実行して写しを書く。受付箱・報告・判断・待機の子は2秒ごとに見るので、次の観測を待たずに畳み込まれる。
担当の会話の終了は報告より先に読み、報告より後に畳み込む。turnを終える前に書かれた報告が、同じturnの終了より先に相を進めるためである。
`run.lock`をプロセスの寿命の間保持し、2つ目の起動は稼働中のPIDを示して終了0で戻る。
稼働の照会（`is_running`）は`run.lock`を取らず、`runner.json`のプロセス識別が生きているかで答える。
照会が一瞬でもロックを取ると、その間の起動が稼働中と誤認して何もせずに終わるためである。
"""

from __future__ import annotations

import json
import os
import pathlib
import signal
import sys
import threading
import time
import uuid

from filelock import FileLock, Timeout

from agent_toolkit._atk import lane_report, outcome
from agent_toolkit._atk.loop import capacity, effects, judgment_runs, lanes, machine, observe, publications, sessions
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop import store as loop_store
from agent_toolkit._atk.run_skill_batch_evidence import plugin_version
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.process_identity import ProcessIdentity

CYCLE_SECONDS = 60.0
POLL_SECONDS = 2.0
VERSION_SECONDS = 600.0
PRUNE_SECONDS = 3600.0
_EFFECTS_PER_CYCLE = 200
RESTARTED_ENV = "AGENT_TOOLKIT_LOOP_RESTARTED_FROM"
"""配布物の版の変化で起動し直した新しいプロセスへ、前の版を渡す。  pyfltr: allow-comment"""
_RESTART_LOCK_SECONDS = 60.0


def lock_path(directory: pathlib.Path) -> pathlib.Path:
    return directory / "run.lock"


def is_running(directory: pathlib.Path) -> bool:
    process = (loop_store.read_heartbeat(directory) or {}).get("process")
    try:
        return ProcessIdentity.parse(process).exists()
    except ValueError:
        return False


def run(*, selection: bool = False) -> int:
    directory = loop_store.root()
    directory.mkdir(parents=True, exist_ok=True)
    lock = FileLock(lock_path(directory))
    restarted_from = os.environ.pop(RESTARTED_ENV, None)
    try:
        # 起動し直しでは、前のプロセスがロックを手放すまで待つ（Windowsのexecvは新旧が一瞬重なる）。  # pyfltr: allow-comment
        lock.acquire(timeout=_RESTART_LOCK_SECONDS if restarted_from else 0)
    except Timeout:
        heartbeat = loop_store.read_heartbeat(directory) or {}
        outcome.report_success(f"常駐スケジューラーは稼働中（PID {heartbeat.get('pid', '不明')}）のため、この起動は何もしない")
        return 0
    try:
        runner = _Runner(directory, selection=selection, restarted_from=restarted_from)
        code = runner.loop()
    finally:
        lock.release()
    if runner.restart_to is not None:
        # 状態はファイルにあるので、同じ引数で新しい配布物のコードを読み込んで続ける。  # pyfltr: allow-comment
        os.environ[RESTARTED_ENV] = runner.version
        os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])
    return code


class _Runner:
    def __init__(self, directory: pathlib.Path, *, selection: bool, restarted_from: str | None = None) -> None:
        self.directory = directory
        self.restarted_from = restarted_from
        self.restart_to: str | None = None
        self.store = loop_store.Store(directory)
        self.stop = threading.Event()
        self.started_at = time.time()
        self.version = plugin_version(pathlib.Path(__file__).resolve().parents[3])
        self.selection = selection
        self.versions: tuple[str, ...] = ()
        self.versions_at = 0.0
        self.observed_at = 0.0
        self.pruned_at = 0.0
        identity = ProcessIdentity.of(os.getpid())
        self.process = identity.payload() if identity else None
        self.waiter = sessions.Waiter(directory / "wait.log")
        self.cursor_path = directory / "cursor.json"
        self.seen_reports: set[str] = set()
        self.sessions_checked_at = 0.0

    def heartbeat(self, cycle_at: float | None) -> None:
        loop_store.write_heartbeat(
            self.directory,
            pid=os.getpid(),
            process=self.process,
            started_at=self.started_at,
            cycle_at=cycle_at,
            version=self.version,
            scheduler_id=self.store.state.scheduler_id,
        )

    def loop(self) -> int:
        for name in ("SIGTERM", "SIGINT", "SIGHUP"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), lambda *_: self.stop.set())
        self.store.record(
            f"run:{self.started_at}:{os.getpid()}",
            m.RunStarted(
                scheduler_id=str(uuid.uuid4()),
                pid=os.getpid(),
                version=self.version,
                selection=self.selection,
                restarted_from=self.restarted_from,
            ),
        )
        self.heartbeat(None)
        self._reconcile()
        print(f"常駐スケジューラーを開始した（PID {os.getpid()}、状態 {self.directory}）", flush=True)
        try:
            while not self.stop.is_set():
                self.cycle(time.time())
                if self.store.state.mode == "stopped":
                    print("中断の要求により停止した", flush=True)
                    return 0
                if self._version_changed():
                    print(f"配布物のバージョンが{self.version}から{self.restart_to}へ変わったため起動し直す", flush=True)
                    return 0
                self._wait()
        finally:
            self.waiter.close()
        print("停止の信号を受けて終了した", flush=True)
        return 0

    def cycle(self, now: float) -> None:
        for path, request in self.store.take_requests():
            self.store.record(f"request:{request.request_id}", m.RequestReceived(request=request), at=now)
            path.replace(self.store.accepted / path.name)
        self._lanes(now)
        for key, body in publications.observe(self.store.state, now):
            self.store.record(key, body, at=now)
        for finished in judgment_runs.finished(self.store.state, now):
            self.store.record(f"judgment:{finished.judgment_id}", finished, at=now)
        observed = None
        if now - self.observed_at >= CYCLE_SECONDS:
            if now - self.versions_at >= VERSION_SECONDS:
                self.versions, self.versions_at = observe.service_versions(), now
            observed = observe.observe(now, self.versions, scheduler_id=self.store.state.scheduler_id)
            self.observed_at = now
        for key, body in machine.due(self.store.state, now, observed, report_interval=effects.report_interval()):
            self.store.record(key, body, at=now)
        if now - self.store.state.capacity.evaluated_at >= capacity.EVALUATE_SECONDS:
            self.store.record(f"capacity:{int(now // capacity.EVALUATE_SECONDS)}", observe.capacity(), at=now)
        self._execute()
        self.store.snapshot()
        if now - self.pruned_at >= PRUNE_SECONDS:
            self.store.rotate(now)
            self.store.prune(now)
            for lane in self.store.state.lanes.values():
                if lane.record_path:
                    lane_report.prune(lane_report.reports_directory(pathlib.Path(lane.record_path)), now)
            self.pruned_at = now
        self.heartbeat(now)

    def _lanes(self, now: float) -> None:
        state = self.store.state
        cursor = sessions.read_cursor(self.cursor_path)
        ends, latest = sessions.ended(state, cursor)
        for lane in state.lanes.values():
            for key, body in self._reports(lane):
                self.store.record(key, body, at=now)
        for key, body in ends:
            self.store.record(key, body, at=now)
        if now - self.sessions_checked_at >= CYCLE_SECONDS:
            # 待機の子が終わった時と観測の周期ごとに、会話ごと消えた担当を探す。  # pyfltr: allow-comment
            for key, body in sessions.gone(self.store.state, now):
                self.store.record(key, body, at=now)
            # 資源を残したレーンの番号は、ユーザーが所有登録を回収したら空ける。  # pyfltr: allow-comment
            for kept in list(self.store.state.retained.values()):
                if not pathlib.Path(kept.record_path).exists():
                    self.store.record(f"released:{kept.uid}", m.LaneReleased(lane_id=kept.lane_id, uid=kept.uid), at=now)
            self.sessions_checked_at = now
        if latest != cursor:
            atomic_write(self.cursor_path, json.dumps({"seq": latest}))

    def _reports(self, lane: m.Lane) -> list[tuple[str, m.LaneReported]]:
        if lane.record_path is None:
            return []
        directory = lane_report.reports_directory(pathlib.Path(lane.record_path))
        found = []
        for path in sorted(directory.glob(f"{lane.lane_id}-*.json")) if directory.is_dir() else ():
            if str(path) in self.seen_reports:
                continue
            self.seen_reports.add(str(path))
            stamp = path.name.split("-")[2] if path.name.count("-") >= 3 else ""
            if not stamp.isdigit() or int(stamp) / 1e9 < lane.created_at:
                # 同じ番号の前のレーンが残した報告は、このレーンの区切りではない。  # pyfltr: allow-comment
                continue
            try:
                report = m.LaneReport.model_validate_json(path.read_bytes())
                record = lane_report.read_record(pathlib.Path(lane.record_path))
            except OSError, ValueError:
                continue
            body = m.LaneReported(lane_id=lane.lane_id, file=path.name, report=report, facts=lane_report.facts(record, report))
            found.append((f"lane_report:{lane.lane_id}:{path.name}", body))
        return found

    def _active(self) -> bool:
        """待つ間に、次の周期を早める出来事（報告、判断の子の終了、待機の子の終了）が起きたかを返す。  pyfltr: allow-comment"""
        state = self.store.state
        wanted = any(lane.session_id for lane in state.lanes.values()) or any(
            pub.session_id and pub.phase == "working" for pub in state.publications.values()
        )
        if self.waiter.poll(state.scheduler_id, wanted):
            self.sessions_checked_at = 0.0
            return True
        if judgment_runs.any_finished(state):
            return True
        return any(self._reports_waiting(lane) for lane in state.lanes.values())

    def _reports_waiting(self, lane: m.Lane) -> bool:
        if lane.record_path is None:
            return False
        directory = lane_report.reports_directory(pathlib.Path(lane.record_path))
        return directory.is_dir() and any(
            str(path) not in self.seen_reports for path in directory.glob(f"{lane.lane_id}-*.json")
        )

    def _version_changed(self) -> bool:
        """配布物のバージョンが変わり、終了を記録していない作用が無ければ起動し直す。  pyfltr: allow-comment"""
        try:
            current = plugin_version(pathlib.Path(__file__).resolve().parents[3])
        except OSError, ValueError, KeyError:
            return False
        if current == self.version or self.store.state.inflight:
            return False
        self.restart_to = current
        return True

    def _execute(self) -> None:
        for _ in range(_EFFECTS_PER_CYCLE):
            if self.store.state.outbox:
                effect = next(iter(self.store.state.outbox.values()))
                self.store.record(f"start:{effect.effect_id}", m.EffectStarted(effect_id=effect.effect_id))
                ok, detail = effects.execute(effect, self.store)
                finished = m.EffectFinished(effect_id=effect.effect_id, ok=ok, detail=detail)
                self.store.record(f"finish:{effect.effect_id}", finished)
                continue
            # レーンは積んだ作用を持たず、状態から次の1操作を決めて実行する（照合型）。  # pyfltr: allow-comment
            op = next((op for lane in self.store.state.lanes.values() if (op := machine.lane_op(lane)) is not None), None)
            if op is None:
                return
            outcome, detail = lanes.execute(op, self.store.state)
            body = m.LaneOpFinished(
                lane_id=op.lane_id, lane_uid=op.lane_uid, generation=op.generation, op=op.kind, outcome=outcome, detail=detail
            )
            self.store.record(f"op:{op.lane_uid}:{self.store.state.last_seq}", body)

    def _reconcile(self) -> None:
        for effect in list(self.store.state.inflight.values()):
            result = effects.reconcile(effect, self.store)
            ok, detail = result if result is not None else effects.execute(effect, self.store)
            self.store.record(f"finish:{effect.effect_id}", m.EffectFinished(effect_id=effect.effect_id, ok=ok, detail=detail))

    def _wait(self) -> None:
        deadline = self.observed_at + CYCLE_SECONDS
        while not self.stop.is_set() and time.time() < deadline:
            if any(self.store.inbox.glob("*.json")) or self._active():
                return
            self.stop.wait(POLL_SECONDS)
