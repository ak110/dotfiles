"""process-loopの監督（`atk wi process-loop run`）の常駐プロセス。  pyfltr: allow-comment

監督は統括セッションの起動・起こし・交代・停止を担う（設計は`docs/development/design-process-loop-llm-orchestrator.md`）。
記録は状態領域の`process-loop/supervisor/`に置き、旧スケジューラーの記録（`process-loop/`直下）は読まない。
`run.lock`をプロセスの寿命の間保持し、2つ目の起動は稼働中のPIDを示して終了0で戻る。
稼働の照会（`is_running`）は`run.lock`を取らず、`runner.json`のプロセス識別が生きているかで答える。
照会が一瞬でもロックを取ると、その間の起動が稼働中と誤認して何もせずに終わるためである。
配布物の世代が変わったら`os.execv`で自分を起動し直す。監督の状態はファイルだけにあるので、どの時点でも起動し直せる。
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import pathlib
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterable, Mapping
from typing import Any

from filelock import FileLock, Timeout

from agent_toolkit._atk import outcome
from agent_toolkit._atk.loop import children, launches, leases, sessions, urgent
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.run_skill_batch_evidence import plugin_version
from agent_toolkit._common import display_time, private_notes, state_paths
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.process_identity import ProcessIdentity
from agent_toolkit._common.service_code_identity import code_digest

RESTARTED_ENV = "AGENT_TOOLKIT_PROCESS_LOOP_RESTARTED"
_ROOT = children.PLUGIN_ROOT
_RESTART_LOCK_SECONDS = 30.0
_TICK_SECONDS = 2.0
_CHECK_SECONDS = 30.0
"""契機が無い時に統括の状態を照会する間隔。照会は`atk`の子を起動するので毎回は行わない。  pyfltr: allow-comment"""
_GENERATION_SECONDS = 120.0
_WAIT_NOTICE_SECONDS = 20.0


def root() -> pathlib.Path:
    return state_paths.state_dir() / "process-loop" / "supervisor"


def read_heartbeat(directory: pathlib.Path) -> dict[str, Any] | None:
    try:
        value = json.loads((directory / "runner.json").read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    return value if isinstance(value, dict) else None


def is_running(directory: pathlib.Path) -> bool:
    process = (read_heartbeat(directory) or {}).get("process")
    try:
        return ProcessIdentity.parse(process).exists()
    except ValueError:
        return False


def generation(plugin_root: pathlib.Path) -> str:
    """配布物の世代。コードの内容と依存の固定内容（launch.py.lock）から決める。  pyfltr: allow-comment"""
    files = sorted(
        path
        for pattern in ("agent_toolkit/**/*.py", "scripts/*", "skills/**/*.md")
        for path in plugin_root.glob(pattern)
        if path.is_file() and not path.name.endswith("_test.py") and "__pycache__" not in path.parts
    )
    code = code_digest(plugin_version(plugin_root), ((path.relative_to(plugin_root), path.read_bytes()) for path in files))
    lock = plugin_root / "scripts" / "launch.py.lock"
    dependencies = hashlib.sha256(lock.read_bytes()).hexdigest()[:12] if lock.is_file() else "nolock"
    return f"code-{code[:12]}+deps-{dependencies}"


def launcher_argv(plugin_root: pathlib.Path, arguments: list[str]) -> list[str]:
    """通常のランチャー（scripts/atk）の起動引数。ランチャーが依存の固定内容から依存環境を選ぶ。  pyfltr: allow-comment"""
    if os.name == "nt":
        return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", str(plugin_root / "scripts" / "atk.cmd"), *arguments]
    return [str(plugin_root / "scripts" / "atk"), *arguments]


class AgentsOperations:
    """監督の操作をatkの子で行う。呼出元の会話は監督の会話ID（`supervisor_id`）にする。  pyfltr: allow-comment"""

    def __init__(self, directory: pathlib.Path) -> None:
        self.directory = directory
        self.supervisor_id = ""
        self._urgent = urgent.UrgentScan(sync_remote=True)
        self._reported_usage_wait: tuple[str, str, str] | None = None

    def start(self, key: str, arguments: Mapping[str, Any]) -> sv.Launch:
        launch = launches.ensure(self.supervisor_id, key, lambda: dict(arguments), self.directory / "launch")
        return sv.Launch(launch.state, launch.session_id, launch.detail)

    def stop(self, session_id: str) -> None:
        # 前任の会話を破棄する（turn中なら先に中断する）。失敗しても後任は動けるので記録だけ残す。  # pyfltr: allow-comment
        for command in ("kill", "stop"):
            arguments = json.dumps({"session_id": session_id})
            result = children.atk(
                ["agents", command, "--arguments", arguments], session_id=self.supervisor_id, timeout=children.KILL_SECONDS
            )
            ok, detail = children.outcome(result)
            if not ok:
                print(f"前任の統括を{command}できない: {detail}", flush=True)

    def info(self, session_id: str) -> sv.SessionInfo:
        try:
            result = children.atk(["agents", "show", session_id], session_id=self.supervisor_id, timeout=60)
        except (OSError, subprocess.SubprocessError) as error:
            print(f"統括の状態を照会できない: {error}", flush=True)
            return sv.SessionInfo(sv.UNREACHABLE)
        if result.returncode != 0:
            if sessions.UNKNOWN in result.stdout + result.stderr:
                return sv.SessionInfo(None)
            print(f"統括の状態を照会できない: {children.tail(result, 300)}", flush=True)
            return sv.SessionInfo(sv.UNREACHABLE)
        try:
            value = children.json_output(result)
        except ValueError:
            return sv.SessionInfo(sv.UNREACHABLE)
        limited, resets_at = sv.usage_limit(value)
        self._report_usage_wait(session_id, value)
        return sv.SessionInfo(
            str(value.get("status") or ""),
            _number(value.get("context_tokens")),
            _number(value.get("context_window")),
            limited,
            resets_at,
        )

    def _report_usage_wait(self, session_id: str, value: Mapping[str, Any]) -> None:
        error = value.get("api_error")
        if value.get("status") != "running" or not isinstance(error, dict) or error.get("type") != "usage_limit":
            self._reported_usage_wait = None
            return
        limit_type = str(error.get("limit_type") or "不明")
        resets_at = str(error.get("resets_at") or "")
        key = (session_id, limit_type, resets_at)
        if key == self._reported_usage_wait:
            return
        self._reported_usage_wait = key
        print(f"統括の利用上限の解除待ち（{limit_type}）。解除予定: {display_time.format_display_iso(resets_at)}", flush=True)
        try:
            atomic_write(
                self.directory / "usage-limit-wait.json",
                json.dumps(
                    {
                        "event": "usage_limit_wait",
                        "at": time.time(),
                        "session_id": session_id,
                        "limit_type": limit_type,
                        "resets_at": resets_at or None,
                    },
                    ensure_ascii=False,
                )
                + "\n",
            )
        except OSError as error:
            print(f"統括の利用上限の解除待ちを記録できない: {error}", flush=True)

    def send(self, session_id: str, text: str) -> str | None:
        arguments = json.dumps({"session_id": session_id, "prompt": text, "timeout": 120}, ensure_ascii=False)
        path = self.directory / "launch" / "send.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, arguments)
        result = children.atk(
            ["agents", "send-message", "--arguments-file", str(path)], session_id=self.supervisor_id, timeout=180
        )
        ok, detail = children.outcome(result)
        if not ok:
            print(f"統括へ送れない: {detail}", flush=True)
            return None
        try:
            delivery = children.json_output(result).get("delivery")
        except ValueError:
            delivery = None
        return str(delivery) if delivery else None

    def journal(self) -> Iterable[Mapping[str, Any]]:
        return children.agents_server().journal(self.supervisor_id)

    def urgent(self) -> Iterable[str] | None:
        try:
            return self._urgent(private_notes.default_private_notes())
        except OSError as error:
            print(f"急ぎのWIを確かめられない: {error}", flush=True)
            return None

    def notify(self, title: str) -> None:
        try:
            from agent_toolkit._atk.serve import web_push  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

            if web_push.send(title, "/process-loop").failed:
                print("通知を購読したどの端末にも送れない", flush=True)
        except Exception as error:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            print(f"通知を送れない: {error}", flush=True)


def _number(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def run() -> int:
    directory = root()
    directory.mkdir(parents=True, exist_ok=True)
    lock = FileLock(directory / "run.lock")
    restarted = os.environ.pop(RESTARTED_ENV, None) is not None
    try:
        # 起動し直しでは、前のプロセスがロックを手放すまで待つ（Windowsのexecvは新旧が一瞬重なる）。  # pyfltr: allow-comment
        lock.acquire(timeout=_RESTART_LOCK_SECONDS if restarted else 0)
    except Timeout:
        pid = (read_heartbeat(directory) or {}).get("pid", "不明")
        outcome.report_success(f"監督は稼働中（PID {pid}）のため、この起動は何もしない")
        return 0
    try:
        code, restart = _Loop(directory).run()
    finally:
        lock.release()
    if restart:
        os.environ[RESTARTED_ENV] = "1"
        argv = launcher_argv(_ROOT, sys.argv[1:])
        os.execv(argv[0], argv)
    return code


class _Loop:
    def __init__(self, directory: pathlib.Path) -> None:
        self.directory = directory
        self.ops = AgentsOperations(directory)
        self.supervisor = sv.Supervisor(directory, self.ops)
        self.ops.supervisor_id = self.supervisor.supervisor_id
        # 統括と担当はどちらも監督の会話IDを呼出元に起動するので、1つの待機で両方のturn終了を受け取る。  # pyfltr: allow-comment
        self.waiter = sessions.Waiter(directory / "wait.log")
        self.stopping = False
        self.stop_signal: str | None = None

    def run(self) -> tuple[int, bool]:
        identity = ProcessIdentity.of(os.getpid())
        atomic_write(
            self.directory / "runner.json",
            json.dumps({"pid": os.getpid(), "process": identity.payload() if identity else None}),
        )
        (self.directory / "stopped.json").unlink(missing_ok=True)
        started = time.monotonic()
        try:
            self._ensure_service(started)
        except KeyboardInterrupt:
            print(f"管理サービスの起動待ちを中断した（{time.monotonic() - started:.0f}秒経過）", flush=True)
            return 130, False
        for name in ("SIGTERM", "SIGINT"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), self._signal)
        current = generation(_ROOT)
        print(f"監督を起動した（{current}、記録 {self.directory}）", flush=True)
        last_check = 0.0
        last_generation = time.monotonic()
        last_leases: float | None = None
        try:
            while not self.stopping:
                now = time.monotonic()
                if last_leases is None or now - last_leases >= leases.INTERVAL_SECONDS:
                    last_leases = now
                    self._renew_leases()
                woke = self._poll_waiters()
                if woke or self._requested() or now - last_check >= _CHECK_SECONDS:
                    last_check = now
                    if self.supervisor.step(time.time(), current) == "stop":
                        print("監督を止める", flush=True)
                        return 0, False
                if now - last_generation >= _GENERATION_SECONDS:
                    last_generation = now
                    latest = generation(_ROOT)
                    if latest != current:
                        print(f"配布物の世代が{current}から{latest}へ変わったため起動し直す", flush=True)
                        return 0, True
                time.sleep(_TICK_SECONDS)
            print(f"{self.stop_signal or 'シグナル'}を受けたため監督を止める", flush=True)
            return 0, False
        finally:
            self.waiter.close()

    def _renew_leases(self) -> None:
        # 監督の会話IDが持つリースを延長する。結果は監督の記録へ残す（失敗の警告はreconcileが出す）。  # pyfltr: allow-comment
        result = leases.renew(self.supervisor.supervisor_id, datetime.datetime.now(datetime.UTC))
        if result is not None and result.renewed:
            print(f"WIのリースを延長した: {', '.join(result.renewed)}", flush=True)

    def _ensure_service(self, started: float) -> None:
        print("管理サービスの起動を確かめている", flush=True)
        done = threading.Event()

        def remind() -> None:
            while not done.wait(_WAIT_NOTICE_SECONDS):
                print(f"管理サービスの起動を待っている（{time.monotonic() - started:.0f}秒経過）", flush=True)

        reminder = threading.Thread(target=remind, daemon=True)
        reminder.start()
        try:
            children.ensure_service(self.supervisor.supervisor_id)
        finally:
            done.set()
            reminder.join()

    def _signal(self, number: int, _frame: object) -> None:
        self.stop_signal = signal.Signals(number).name
        self.stopping = True

    def _requested(self) -> bool:
        st = self.supervisor.state
        if st.pending_handoff is not None or st.orchestrator is None:
            return True
        inbox = self.directory / "inbox"
        return (
            (self.directory / "stop.json").exists()
            or (self.directory / "handoff.json").exists()
            or (inbox.is_dir() and any(inbox.glob("*.json")))
        )

    def _poll_waiters(self) -> bool:
        if self.supervisor.state.orchestrator is None:
            return False
        return self.waiter.poll(self.supervisor.supervisor_id, True)
