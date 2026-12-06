"""常駐スケジューラーの前景の実行。ロック、周期、作用の実行を担う。  pyfltr: allow-comment

1周期は、終わった仕事の結果、受付箱の要求、担当の会話の終了とレーンの報告、判断の子の終了、観測（60秒ごと）、時計の契機を
イベントにして畳み込み、状態から決めた操作と積まれた作用を受け付けて写しを書く。受付箱・報告・判断・待機の子は2秒ごとに見て、
仕事の終了は即座に周期を起こすので、次の観測を待たずに畳み込まれる。
外部（atkの子、agents_server、Git、GitHub、通知）を呼ぶ操作・作用・観測は`jobs.Jobs`の仕事として受け付けるだけで、
周期は外部の完了を待たない（周期のスレッドに残す呼び出しと上限は`cycle_calls_test.py`が確かめる）。
担当の会話の終了は報告より先に読み、報告より後に畳み込む。turnを終える前に書かれた報告が、同じturnの終了より先に相を進めるためである。
`run.lock`をプロセスの寿命の間保持し、2つ目の起動は稼働中のPIDを示して終了0で戻る。
稼働の照会（`is_running`）は`run.lock`を取らず、`runner.json`のプロセス識別が生きているかで答える。
照会が一瞬でもロックを取ると、その間の起動が稼働中と誤認して何もせずに終わるためである。
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import pathlib
import signal
import sys
import threading
import time
import typing
import uuid

from filelock import FileLock, Timeout

from agent_toolkit._atk import lane_report, outcome
from agent_toolkit._atk.loop import (
    capacity,
    checks,
    effects,
    jobs,
    judgment_runs,
    lane_rules,
    lanes,
    legacy,
    machine,
    observe,
    publication_rules,
    publications,
    sessions,
)
from agent_toolkit._atk.loop import model as m
from agent_toolkit._atk.loop import store as loop_store
from agent_toolkit._atk.run_skill_batch_evidence import plugin_version
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._common.service_code_identity import code_digest

CYCLE_SECONDS = 60.0
POLL_SECONDS = 2.0
VERSION_SECONDS = 600.0
PRUNE_SECONDS = 3600.0
CLEANUP_RETRY_SECONDS = 1800.0
_EFFECTS_PER_CYCLE = 200
STOP_JOBS_SECONDS = 10.0
"""停止で、中止した仕事の子の回収と仕事のスレッドの終わりを待つ上限（秒）。  pyfltr: allow-comment"""
PENDING_RETRY_SECONDS = 10.0
"""起動中の記録を待つレーンの照会の間隔。仕事の終了ごとに周期が起きても、この間は照会し直さない。  pyfltr: allow-comment"""
RESTARTED_ENV = "AGENT_TOOLKIT_LOOP_RESTARTED_FROM"
"""配布物の世代の変化で起動し直した新しいプロセスへ、前の世代と目標の世代をJSONで渡す。  pyfltr: allow-comment"""
_ROOT = pathlib.Path(__file__).resolve().parents[3]
_RESTART_LOCK_SECONDS = 60.0


def lock_path(directory: pathlib.Path) -> pathlib.Path:
    return directory / "run.lock"


def is_running(directory: pathlib.Path) -> bool:
    process = (loop_store.read_heartbeat(directory) or {}).get("process")
    try:
        return ProcessIdentity.parse(process).exists()
    except ValueError:
        return False


def run(*, once: bool = False) -> int:
    bodies, conversations = legacy.running()
    if bodies or conversations:
        found = "、".join([f"本体 PID {pid}" for pid in bodies] + [f"会話 PID {pid}" for pid in conversations])
        stop = f"本体をkill {' '.join(map(str, bodies))}で止め、" if bodies else "会話を/exitで終えるかkillで止め、"
        outcome.report_failure(
            f"旧統括（対話CLIのprocess-loop。{found}）が動いているため起動しない",
            next_action=f"旧統括の{stop}本体と会話のプロセスが全て終わったことを確かめてから起動し直す",
        )
        return 1
    directory = loop_store.root()
    directory.mkdir(parents=True, exist_ok=True)
    lock = FileLock(lock_path(directory))
    restart = _restart_record(os.environ.pop(RESTARTED_ENV, None))
    restarted_from = restart.get("from")
    try:
        # 起動し直しでは、前のプロセスがロックを手放すまで待つ（Windowsのexecvは新旧が一瞬重なる）。  # pyfltr: allow-comment
        lock.acquire(timeout=_RESTART_LOCK_SECONDS if restarted_from else 0)
    except Timeout:
        heartbeat = loop_store.read_heartbeat(directory) or {}
        outcome.report_success(f"常駐スケジューラーは稼働中（PID {heartbeat.get('pid', '不明')}）のため、この起動は何もしない")
        return 0
    try:
        left = _legacy_requests(directory)
        if left:
            outcome.report_failure(
                f"旧版の受付箱{directory / 'inbox' / 'cli'}に未処置の要求が残っているため、選定を始めない: {left}",
                next_action="各要求を示した処置で依頼し直し、旧版の受付箱から取り除いてから起動し直す",
            )
            return 1
        runner = _Runner(directory, restarted_from=restarted_from, restart_target=restart.get("to"), once=once)
        code = runner.loop()
    except loop_store.UnreadableRecord as error:
        outcome.report_failure(str(error), next_action=error.next_action)
        return 1
    finally:
        lock.release()
    if runner.restart_to is not None:
        # 通常のランチャーで新しい世代のコードと依存環境を選び直し、同じ引数で続ける。  # pyfltr: allow-comment
        os.environ[RESTARTED_ENV] = json.dumps({"from": runner.generation, "to": runner.restart_to})
        argv = launcher_argv(_ROOT, sys.argv[1:])
        os.execv(argv[0], argv)
    return code


_LEGACY_REDO = {
    "abort": "新版のatk wi process-loop abortでやり直す",
    "abort_cancel": "新版のatk wi process-loop abort-cancelでやり直す",
    "comment": "/interveneの会話で内容を確かめ、必要な操作を依頼し直す",
}


def _legacy_requests(directory: pathlib.Path) -> str:
    """旧版が受付箱`inbox/cli/`へ書いた未処置の要求と、それぞれの処置。新版はこの場所を取り込まない。  pyfltr: allow-comment"""
    found = []
    for path in sorted((directory / "inbox" / "cli").glob("*.json")):
        try:
            kind = json.loads(path.read_bytes()).get("kind")
        except OSError, ValueError, AttributeError:
            kind = None
        redo = _LEGACY_REDO.get(str(kind), "中身を確かめ、必要な操作を新版のサブコマンドで依頼し直す")
        found.append(f"{path.name}（{kind or '形の読めない要求'}。{redo}）")
    return "、".join(found)


def generation(root: pathlib.Path) -> str:
    """配布物の世代。コードの内容と依存の固定内容（launch.py.lock）から決める。  pyfltr: allow-comment

    コードは配布rootのPythonモジュールと起動スクリプトの内容のハッシュで、Gitの管理外の配布物（プラグインのキャッシュ）でも
    同じ版のまま中身が変われば世代が変わる。
    """
    files = sorted(
        path
        for pattern in ("agent_toolkit/**/*.py", "scripts/*")
        for path in root.glob(pattern)
        if path.is_file() and not path.name.endswith("_test.py") and "__pycache__" not in path.parts
    )
    code = code_digest(plugin_version(root), ((path.relative_to(root), path.read_bytes()) for path in files))
    lock = root / "scripts" / "launch.py.lock"
    dependencies = hashlib.sha256(lock.read_bytes()).hexdigest()[:12] if lock.is_file() else "nolock"
    return f"code-{code[:12]}+deps-{dependencies}"


def launcher_argv(root: pathlib.Path, arguments: list[str]) -> list[str]:
    """通常のランチャー（scripts/atk）の起動引数。ランチャーが依存の固定内容から依存環境を選ぶ。  pyfltr: allow-comment"""
    if os.name == "nt":
        return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", str(root / "scripts" / "atk.cmd"), *arguments]
    return [str(root / "scripts" / "atk"), *arguments]


def _restart_record(value: str | None) -> dict[str, str]:
    try:
        record = json.loads(value) if value else {}
    except ValueError:
        return {}
    return {key: str(item) for key, item in record.items() if key in ("from", "to")} if isinstance(record, dict) else {}


class _Runner:
    def __init__(
        self,
        directory: pathlib.Path,
        *,
        restarted_from: str | None = None,
        restart_target: str | None = None,
        once: bool = False,
    ) -> None:
        self.directory = directory
        self.once = once
        self.once_selected = False
        self.once_observed = False
        self.restarted_from = restarted_from
        self.pending_generation: str | None = None
        """見つけた新しい世代。受け付けた仕事の終わりを待つ間だけ持つ。  pyfltr: allow-comment"""
        self.restart_to: str | None = None
        """起動し直しを決めて周期を抜けた時だけ持つ目標の世代。停止で抜けた時は持たない。  pyfltr: allow-comment"""
        self.generation = generation(_ROOT)
        self.generation_checked_at = time.monotonic()
        # 起動し直しても目標の世代を読み込めなかった時は、同じ目標へは起動し直さない。  # pyfltr: allow-comment
        self.refused = restart_target if restart_target and restart_target != self.generation else None
        self.store = loop_store.Store(directory)
        self.stop = threading.Event()
        self.started_at = time.time()
        self.version = plugin_version(_ROOT)
        self.versions: tuple[str, ...] = ()
        self.versions_at = 0.0
        self.observed_at = 0.0
        self.pruned_at = 0.0
        self.alert_checks_at = self.review_batch_at = self.started_at
        identity = ProcessIdentity.of(os.getpid())
        self.process = identity.payload() if identity else None
        self.waiter = sessions.Waiter(directory / "wait.log")
        self.cursor_path = directory / "cursor.json"
        self.seen_reports: set[str] = set()
        self.sessions_checked_at = 0.0
        self.cleanup_retried_at = 0.0
        self.wake = threading.Event()
        self.jobs = jobs.Jobs(self.wake)
        self.observed: m.Observed | None = None
        self.reflects_next = False
        self.retry_at: dict[str, float] = {}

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
                signal.signal(getattr(signal, name), lambda *_: self._signal())
        self.store.record(
            f"run:{self.started_at}:{os.getpid()}",
            m.RunStarted(
                scheduler_id=str(uuid.uuid4()),
                pid=os.getpid(),
                version=self.version,
                restarted_from=self.restarted_from,
                generation=self.generation,
            ),
        )
        if self.refused:
            print(
                f"起動し直したが目標の世代{self.refused}を読み込めていない（{self.generation}）。同じ目標へは起動し直さない",
                flush=True,
            )
        self.heartbeat(None)
        self._reconcile()
        print(f"常駐スケジューラーを開始した（PID {os.getpid()}、状態 {self.directory}）", flush=True)
        try:
            while not self.stop.is_set():
                self.cycle(time.time())
                if self.store.state.mode == "stopped":
                    self._finish_effects()
                    print("中断の要求により停止した", flush=True)
                    return 0
                if self._restart_due():
                    print(f"配布物の世代が{self.generation}から{self.restart_to}へ変わったため起動し直す", flush=True)
                    return 0
                self._wait()
        finally:
            self._close()
        print("停止の信号を受けて終了した", flush=True)
        return 0

    def _signal(self) -> None:
        self.stop.set()
        self.wake.set()

    def _finish_effects(self) -> None:
        """積まれた作用（停止の応答・報告・通知）を全て終えるまで続ける。ロックはその後に放す。  pyfltr: allow-comment

        先に積まれた外部の作用が仕事として残っていても、その終わりを待ってから停止の報告を書く。停止の信号で打ち切る。
        """
        while not self.stop.is_set():
            self.wake.clear()
            self.jobs.harvest()
            self._effects()
            self.store.snapshot()
            state = self.store.state
            if not state.outbox and not state.inflight and not self.jobs.busy("effects"):
                return
            self.wake.wait(POLL_SECONDS)

    def _close(self) -> None:
        """新しい仕事の受付を閉じ、仕事の中の子を止めて上限まで回収を待ち、待機の子を回収する。  pyfltr: allow-comment"""
        left = self.jobs.close(STOP_JOBS_SECONDS)
        if left:
            print(
                f"{STOP_JOBS_SECONDS}秒で終わらない仕事を残して終了する（次の起動で照合し直す）: {'、'.join(left)}", flush=True
            )
        self.waiter.close()

    def cycle(self, now: float) -> None:
        self.wake.clear()
        self.jobs.harvest()
        for path, request in self.store.take_requests():
            self.store.record(f"request:{request.request_id}", m.RequestReceived(request=request), at=now)
            path.replace(self.store.accepted / path.name)
        self._lanes(now)
        self._observe_publications(now)
        for finished in judgment_runs.finished(self.store.state, now):
            self.store.record(f"judgment:{finished.judgment_id}", finished, at=now)
        if now - self.observed_at >= CYCLE_SECONDS:
            self._observe(now)
        self._checks(now)
        observed, self.observed = self.observed, None
        for key, body in machine.due(self.store.state, now, observed, report_interval=effects.report_interval()):
            self.store.record(key, body, at=now)
        if self.once:
            self._once(now, observed)
        if now - self.store.state.capacity.evaluated_at >= capacity.EVALUATE_SECONDS:
            self.store.record(f"capacity:{int(now // capacity.EVALUATE_SECONDS)}", observe.capacity(), at=now)
        self._execute(now)
        self.store.snapshot()
        if now - self.pruned_at >= PRUNE_SECONDS:
            self.store.rotate(now)
            self.store.prune(now)
            for lane in self.store.state.lanes.values():
                if lane.record_path:
                    lane_report.prune(lane_report.reports_directory(pathlib.Path(lane.record_path)), now)
            self.pruned_at = now
        self.heartbeat(now)

    def _checks(self, now: float) -> None:
        """定期確認（30分ごと）と振り返り（3時間ごと）を、起動から数えて背景で起動する仕事にする。  pyfltr: allow-comment"""
        if now - self.alert_checks_at >= checks.ALERT_CHECK_SECONDS and self.jobs.submit(
            "alert_checks", checks.launch_alert_checks, lambda _launched: None
        ):
            self.alert_checks_at = now
        if now - self.review_batch_at >= checks.REVIEW_BATCH_SECONDS and self.jobs.submit(
            "review_batch", functools.partial(checks.launch_review_batch, pathlib.Path.cwd()), lambda _launched: None
        ):
            self.review_batch_at = now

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
            # 待機の子の終了と観測の周期ごとに、消えた担当を探す（照会は仕事にする）。  # pyfltr: allow-comment
            current = self.store.state
            self.jobs.submit("sessions", lambda: sessions.gone(current, now), functools.partial(self._record_all, now))
            # 資源を残したレーンの番号は、ユーザーが所有登録を回収したら空ける。  # pyfltr: allow-comment
            for kept in list(self.store.state.retained.values()):
                if not pathlib.Path(kept.record_path).exists():
                    self.store.record(f"released:{kept.uid}", m.LaneReleased(lane_id=kept.lane_id, uid=kept.uid), at=now)
            self.sessions_checked_at = now
        cleanups = [kept for kept in self.store.state.retained.values() if kept.cleanup is not None]
        # 統合済みのレーンで保持した資源は、回収の判定が変わるか原因が消えた後に回収できる。  # pyfltr: allow-comment
        if (
            cleanups
            and now - self.cleanup_retried_at >= CLEANUP_RETRY_SECONDS
            and self.jobs.submit(
                "retained-cleanup",
                functools.partial(lanes.retry_cleanup, cleanups, self.store.state.scheduler_id),
                lambda _result: None,
            )
        ):
            self.cleanup_retried_at = now
        if latest != cursor:
            atomic_write(self.cursor_path, json.dumps({"seq": latest}))

    def _record_all(self, at: float, found: list[tuple[str, typing.Any]]) -> None:
        for key, body in found:
            self.store.record(key, body, at=at)

    def _once(self, now: float, observed: m.Observed | None) -> None:
        """`--once`: この起動の最初の観測で選定し、仕事が全て終わったら中断と同じ経路で止める。  pyfltr: allow-comment"""
        state = self.store.state
        if not self.once_selected:
            # 起動の前に置いた要求の処置を先に済ませ、その優先度や停止を選定へ効かせる。  # pyfltr: allow-comment
            self.once_observed = self.once_observed or observed is not None
            if self.once_observed and not state.waiting_responses:
                self.store.record(f"once-select:{self.started_at}", m.ClockTick(purpose="select"), at=now)
                self.once_selected = True
            return
        working = state.lanes or state.judgments or state.waiting_responses or state.outbox or state.inflight
        if state.mode == "running" and not working and not publication_rules.busy(state):
            stop = m.Request(request_id=f"once-{int(self.started_at)}", at=now, kind="abort")
            self.store.record(f"once-stop:{self.started_at}", m.RequestReceived(request=stop), at=now)

    def _observe(self, now: float) -> None:
        """外部（WIキュー、Git、サービス）の観測を仕事にする。結果は次の周期の`due`へ渡す。  pyfltr: allow-comment"""
        versions = self.versions if now - self.versions_at < VERSION_SECONDS else None
        scheduler_id = self.store.state.scheduler_id

        def work() -> tuple[tuple[str, ...] | None, m.Observed]:
            fresh = observe.service_versions() if versions is None else None
            return fresh, observe.observe(now, fresh if fresh is not None else versions or (), scheduler_id=scheduler_id)

        def then(result: tuple[tuple[str, ...] | None, m.Observed]) -> None:
            fresh, self.observed = result
            if fresh is not None:
                self.versions, self.versions_at = fresh, now

        if self.jobs.submit("observe", work, then):
            self.observed_at = now

    def _observe_publications(self, now: float) -> None:
        """公開と反映を交互に観測する。反映は、前の観測の検収を畳み込んだ後の目標と照合する。  pyfltr: allow-comment"""
        current = self.store.state
        if not current.publications:
            return
        reflects = self.reflects_next
        if self.jobs.submit(
            "publications",
            functools.partial(publications.observe, current, now, reflects=reflects),
            functools.partial(self._record_all, now),
        ):
            self.reflects_next = not reflects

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
            body = m.LaneReported(
                lane_id=lane.lane_id, file=path.name, report=report, facts=lane_report.facts(record, report, lane.approved_head)
            )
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

    def _restart_due(self) -> bool:
        """配布物の世代が変わったら新しい仕事の受付を閉じ、受け付けた仕事が終わった区切りで起動し直す。  pyfltr: allow-comment

        観測と担当の照会は世代の確認と同じ周期に毎回受け付けられるので、受付を閉じずに空きを待つと区切りが来ない。
        担当のturn終了の待機（`atk agents wait`の子）は仕事ではなく、終了時に止めても次の起動が読み位置から読み直す。
        終了を記録していない作用は、次の起動の照会（`_reconcile`）と`_effects`が引き継ぐ。
        待つ間に中断が成立した時は、停止の報告と通知を実行して止まる（作用の列の受付は残す）。
        """
        if self.pending_generation is None:
            self.pending_generation = self._changed_generation()
            if self.pending_generation is None:
                return False
            self.jobs.drain("effects")
            print(f"配布物の世代が{self.pending_generation}へ変わった。受け付けた仕事の終わりを待って起動し直す", flush=True)
        if not self.jobs.idle():
            return False
        self.restart_to = self.pending_generation
        return True

    def _changed_generation(self) -> str | None:
        # 世代は配布物の内容を読んで求めるので、周期（CYCLE_SECONDS）ごとに1回だけ確かめる。  # pyfltr: allow-comment
        now = time.monotonic()
        if now - self.generation_checked_at < CYCLE_SECONDS:
            return None
        self.generation_checked_at = now
        try:
            current = generation(_ROOT)
        except OSError, ValueError, KeyError:
            return None
        return None if current in (self.generation, self.refused) else current

    def _execute(self, now: float) -> None:
        """状態から決めた操作と作用を、鍵（公開、レーン、作用の列）ごとに1つずつ仕事にする。  pyfltr: allow-comment

        結果は次の周期に畳み込み、その後の状態から次の操作を決める。失敗した操作も次の周期まで繰り返さない。
        """
        state = self.store.state
        for op in publication_rules.ops(state):
            key = f"publication:{op.session_id if isinstance(op, m.StopSession) else op.key}"
            self.jobs.submit(key, functools.partial(publications.execute, op, state), self._publication_finished)
        for lane in state.lanes.values():
            op = lane_rules.lane_op(lane)
            if op is None or self.retry_at.get(lane.uid, 0.0) > now:
                continue
            self.jobs.submit(
                f"lane:{lane.uid}", functools.partial(lanes.execute, op, state), functools.partial(self._lane_finished, now)
            )
        self._effects()

    def _publication_finished(self, body: m.PublicationOpFinished) -> None:
        self.store.record(f"publication_op:{body.op}:{body.pub_uid or body.session_id}:{self.store.state.last_seq}", body)

    def _lane_finished(self, submitted_at: float, body: m.LaneOpFinished) -> None:
        if body.outcome == "pending":
            # 起動中の記録を待つレーンは、間隔を置いてから照会し直す。  # pyfltr: allow-comment
            self.retry_at[body.lane_uid] = submitted_at + PENDING_RETRY_SECONDS
        self.store.record(f"op:{body.lane_uid}:{self.store.state.last_seq}", body)

    def _effects(self) -> None:
        """作用を積んだ順に実行する。外部を呼ぶ作用は仕事にし、終わるまで後の作用を始めない。  pyfltr: allow-comment

        開始を記録して終了の記録が無い作用（再起動の照会で決まらなかったもの、仕事が例外で終わったもの）から先に実行する。
        """
        if self.pending_generation is not None and self.store.state.mode != "stopped":
            # 起動し直しを待つ間は作用を始めない。中断の成立後は停止の報告と通知を実行して止まる。  # pyfltr: allow-comment
            return
        for _ in range(_EFFECTS_PER_CYCLE):
            if self.jobs.busy("effects"):
                return
            state = self.store.state
            effect = next(iter(state.inflight.values()), None) or next(iter(state.outbox.values()), None)
            if effect is None:
                return
            if effect.effect_id not in state.inflight:
                self.store.record(f"start:{effect.effect_id}", m.EffectStarted(effect_id=effect.effect_id))
            prepared = effects.prepare(effect, self.store)
            if not isinstance(prepared, tuple):
                self.jobs.submit("effects", prepared, functools.partial(self._effect_finished, effect.effect_id))
                return
            self._effect_finished(effect.effect_id, prepared)

    def _effect_finished(self, effect_id: str, result: effects.Outcome) -> None:
        ok, detail = result
        self.store.record(f"finish:{effect_id}", m.EffectFinished(effect_id=effect_id, ok=ok, detail=detail))

    def _reconcile(self) -> None:
        """再起動時に終了の記録が無い作用の結果を実物から記録する。残りは`_effects`が実行し直す。  pyfltr: allow-comment"""
        for effect in list(self.store.state.inflight.values()):
            result = effects.reconcile(effect, self.store)
            if result is not None:
                self._effect_finished(effect.effect_id, result)

    def _wait(self) -> None:
        # 観測を受け付けない間（起動し直しの待ち、前の観測の継続）も、間隔を置かずに周期を回さない。  # pyfltr: allow-comment
        deadline = max(self.observed_at + CYCLE_SECONDS, time.time() + POLL_SECONDS)
        while not self.stop.is_set() and time.time() < deadline:
            if self.store.has_requests() or self._active():
                return
            # 仕事の終了と停止の信号はwakeを立てるので、間隔を待たずに次の周期へ進む。  # pyfltr: allow-comment
            if self.wake.wait(POLL_SECONDS):
                return
