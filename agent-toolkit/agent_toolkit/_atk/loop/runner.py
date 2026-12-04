"""常駐スケジューラーの前景の実行。ロック、周期、作用の実行を担う。  pyfltr: allow-comment

1周期は、受付箱の要求、観測（60秒ごと）、時計の契機をイベントにして畳み込み、積まれた作用を実行して写しを書く。
受付箱は2秒ごとに見るので、要求は次の観測を待たずに畳み込まれる。
`run.lock`をプロセスの寿命の間保持し、2つ目の起動は稼働中のPIDを示して終了0で戻る。
稼働の照会（`is_running`）は`run.lock`を取らず、`runner.json`のプロセス識別が生きているかで答える。
照会が一瞬でもロックを取ると、その間の起動が稼働中と誤認して何もせずに終わるためである。
"""

from __future__ import annotations

import os
import pathlib
import signal
import threading
import time
import uuid

from filelock import FileLock, Timeout

from agent_toolkit._atk import outcome
from agent_toolkit._atk.loop import effects, judgment_runs, machine, observe
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop import store as loop_store
from agent_toolkit._atk.run_skill_batch_evidence import plugin_version
from agent_toolkit._common.process_identity import ProcessIdentity

CYCLE_SECONDS = 60.0
POLL_SECONDS = 2.0
VERSION_SECONDS = 600.0
PRUNE_SECONDS = 3600.0
_EFFECTS_PER_CYCLE = 200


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
    try:
        lock.acquire(timeout=0)
    except Timeout:
        heartbeat = loop_store.read_heartbeat(directory) or {}
        outcome.report_success(f"常駐スケジューラーは稼働中（PID {heartbeat.get('pid', '不明')}）のため、この起動は何もしない")
        return 0
    try:
        return _Runner(directory, selection=selection).loop()
    finally:
        lock.release()


class _Runner:
    def __init__(self, directory: pathlib.Path, *, selection: bool) -> None:
        self.directory = directory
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
            m.RunStarted(scheduler_id=uuid.uuid4().hex, pid=os.getpid(), version=self.version, selection=self.selection),
        )
        self.heartbeat(None)
        self._reconcile()
        print(f"常駐スケジューラーを開始した（PID {os.getpid()}、状態 {self.directory}）", flush=True)
        while not self.stop.is_set():
            self.cycle(time.time())
            if self.store.state.mode == "stopped":
                print("中断の要求により停止した", flush=True)
                return 0
            self._wait()
        print("停止の信号を受けて終了した", flush=True)
        return 0

    def cycle(self, now: float) -> None:
        for path, request in self.store.take_requests():
            self.store.record(f"request:{request.request_id}", m.RequestReceived(request=request), at=now)
            path.replace(self.store.accepted / path.name)
        for finished in judgment_runs.finished(self.store.state, now):
            self.store.record(f"judgment:{finished.judgment_id}", finished, at=now)
        observed = None
        if now - self.observed_at >= CYCLE_SECONDS:
            if now - self.versions_at >= VERSION_SECONDS:
                self.versions, self.versions_at = observe.service_versions(), now
            observed = observe.observe(now, self.versions)
            self.observed_at = now
        for key, body in machine.due(self.store.state, now, observed, report_interval=effects.report_interval()):
            self.store.record(key, body, at=now)
        self._execute()
        self.store.snapshot()
        if now - self.pruned_at >= PRUNE_SECONDS:
            self.store.rotate(now)
            self.store.prune(now)
            self.pruned_at = now
        self.heartbeat(now)

    def _execute(self) -> None:
        for _ in range(_EFFECTS_PER_CYCLE):
            if not self.store.state.outbox:
                return
            effect = next(iter(self.store.state.outbox.values()))
            self.store.record(f"start:{effect.effect_id}", m.EffectStarted(effect_id=effect.effect_id))
            ok, detail = effects.execute(effect, self.store)
            self.store.record(f"finish:{effect.effect_id}", m.EffectFinished(effect_id=effect.effect_id, ok=ok, detail=detail))

    def _reconcile(self) -> None:
        for effect in list(self.store.state.inflight.values()):
            result = effects.reconcile(effect)
            ok, detail = result if result is not None else effects.execute(effect, self.store)
            self.store.record(f"finish:{effect.effect_id}", m.EffectFinished(effect_id=effect.effect_id, ok=ok, detail=detail))

    def _wait(self) -> None:
        deadline = self.observed_at + CYCLE_SECONDS
        while not self.stop.is_set() and time.time() < deadline:
            if any(self.store.inbox.glob("*.json")) or judgment_runs.any_finished(self.store.state):
                return
            self.stop.wait(POLL_SECONDS)
