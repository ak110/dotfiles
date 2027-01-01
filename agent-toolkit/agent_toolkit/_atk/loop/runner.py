"""process-loopのスーパーバイザー（`atk wi process-loop run`）の常駐プロセス。

スーパーバイザーはオーケストレーターのセッションの起動・起こし・交代・停止を担う（設計は`docs/development/design-process-loop.md`）。
記録は状態領域の`process-loop/supervisor/`に置く。
`run.lock`をプロセスの寿命の間保持し、2つ目の起動は稼働中のPIDを示して終了0で戻る。
稼働の照会（`is_running`）は`run.lock`を取らず、`runner.json`のプロセス識別が生きているかで答える。
照会が一瞬でもロックを取ると、その間の起動が稼働中と誤認して何もせずに終わるためである。
スーパーバイザーは公開中の配布物（update-dotfilesが作るローカル導入用マーケットプレイスのagent-toolkitの`source`が指す`releases/<ID>/agent-toolkit`）で動く。
作業ツリーにはプッシュ・CIの前のレーンの取り込みが入るため、作業ツリーから起動したら公開中の配布物へ移り、
`source`が別の配布物へ変わったときだけ`os.execv`で自分を起動し直す。作業ツリーの変化では起動し直さない。
公開中の配布物を求められない時と、`--launched-code`で起動した時（隔離した試走）は、起動したコードのまま動き、その世代が変わったら起動し直す。
スーパーバイザーの状態はファイルだけにあるので、どの時点でも起動し直せる。
POSIXでは起動し直し先をuvを経由しない起動器（`scripts/launch.py`）にし、同じPIDのまま新しい世代の依存環境のPythonへ置き換わる。
通常のランチャー（`scripts/atk`）は`uv run`を親として残すため、起動し直しのたびにuvが入れ子で増えるからである。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import os
import pathlib
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager
from typing import Any, Literal, TypeGuard

from filelock import FileLock, Timeout
lazy import psutil

from agent_toolkit._atk import (
    codex_connection,
    lane_records,
    launch_admission_port,
    outcome,
    publisher,
    runner_records_port,
)
from agent_toolkit._atk.loop import (
    children,
    claude_guard,
    launches,
    leases,
    merge_queue_worker,
    scheduled_release,
    sessions,
    supervisor_records,
)
from agent_toolkit._atk.loop import supervisor as sv
from agent_toolkit._atk.loop_state import drain, orchestrator_identity, place_status, publication_scope, state_file
from agent_toolkit._atk.loop_state.state_file import read_heartbeat
from agent_toolkit._common import (
    agents_db,
    agents_replacement,
    display_time,
    module_launch,
    process_tree,
    published_distribution,
    session_registry,
    stop_reasons,
)
from agent_toolkit._common import private_notes as _private_notes
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._common.process_identity import ProcessIdentity

RESTARTED_ENV = "AGENT_TOOLKIT_PROCESS_LOOP_RESTARTED"
_ROOT = children.PLUGIN_ROOT
_RESTART_LOCK_SECONDS = 30.0
_TICK_SECONDS = 2.0
_CHECK_SECONDS = 30.0
_GENERATION_SECONDS = 120.0
_TAKE_OVER_ATTEMPTS = 3


def _claim_publishers() -> None:
    try:
        targets = publication_scope.repositories()
    except (OSError, ValueError, RuntimeError) as error:
        _report_failure(f"process-loopの対象を読めないため、公開担当の登録を次の周期で再試行する: {error}")
        return
    for repo in targets:
        try:
            if publisher.get_publisher(repo) is None:
                publisher.claim_publisher(repo)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            _report_failure(f"{repo}の公開担当を登録できないため、次の周期で再試行する: {error}")


_RECORD_ERRORS = (AttributeError, KeyError, TypeError, ValueError, OSError, RuntimeError, subprocess.SubprocessError)


def _report_failure(detail: str) -> None:
    print("ERROR process-loop:", redact_secrets(detail), flush=True)


def root() -> pathlib.Path:
    return orchestrator_identity.supervisor_directory()


def restart_target(running: pathlib.Path, current: str, *, launched_code: bool) -> pathlib.Path | None:
    if not launched_code and (published := published_distribution.published_root(running)) is not None:
        if published == running:
            return None
        print(f"公開中の配布物が{published}に変わったため起動し直す（実行中は{running}）", flush=True)
        return published
    latest = published_distribution.generation(running)
    if latest == current:
        return None
    print(f"配布物の世代が{current}から{latest}へ変わったため起動し直す", flush=True)
    return running


def _inherited_children() -> set[int]:
    """`execv`はPIDと子を引き継ぎ、`Popen`は失うため、起動し直す前の子は自分で回収しないと残り続ける。
    Windowsでは新しいプロセスになり、子を引き継がない。 pyfltr: allow-comment(外部制約)
    """
    return set() if sys.platform == "win32" else {child.pid for child in psutil.Process().children()}


def _unfinished(pid: int) -> bool:
    if sys.platform == "win32":
        return False
    try:
        return os.waitpid(pid, os.WNOHANG)[0] == 0
    except ChildProcessError:
        return False


def _is_orchestrator(arguments: supervisor_records.LaunchArguments) -> TypeGuard[supervisor_records.OrchestratorArguments]:
    return arguments.get("step") == "orchestrate"


class AgentsOperations:
    def __init__(self, directory: pathlib.Path) -> None:
        self.directory = directory
        self.supervisor_id = ""
        self._reported_usage_wait: tuple[str, str, str] | None = None
        self._commands: dict[str, subprocess.Popen[bytes]] = {}
        self.inherited: set[int] = set()
        self._launch_policies: tuple[str, str | None] = ("", None)

    def start(
        self, key: str, arguments: supervisor_records.LaunchArguments, replaces: str | None = None
    ) -> supervisor_records.Launch:
        launch = launches.ensure(
            self.supervisor_id,
            key,
            lambda replaced: self._submission(key, arguments, None if replaced == replaces else replaces),
            self.directory / "launch",
            lambda: self._replaceable(replaces),
        )
        if replaces is not None and launch.state == "started" and launch.session_id != replaces:
            # どこで落ちても次の点検がここを通るため、前任の破棄と担当の引き取りは採用の直前に行う。
            # pyfltr: allow-comment(判断の理由)
            self._discard(replaces)
            if not agents_db.is_agent_id(replaces):
                self._take_over_children(replaces)
        launched, policies = self._launch_policies
        return dataclasses.replace(launch, policies=policies) if launched == key and policies is not None else launch

    def _discard(self, predecessor: str) -> None:
        if self._inert(predecessor):
            return
        self.stop(predecessor)
        if not self._inert(predecessor):
            raise OSError(f"前任オーケストレーターを破棄できたか確かめられない: {predecessor}")

    def _replaceable(self, predecessor: str | None) -> str | None:
        if predecessor is None:
            return None
        if agents_db.is_agent_id(predecessor):
            with launches.database() as connection:
                if agents_replacement.replaceable(connection, predecessor):
                    return predecessor
        self._discard(predecessor)
        return None

    def launch_status(self, key: str) -> supervisor_records.Launch:
        return launches.settled(self.supervisor_id, key)

    def withdraw(self, key: str, reason: str) -> bool:
        return launches.withdraw(self.supervisor_id, key, reason)

    def retire(self, key: str) -> None:
        if not self.withdraw(key, "要らなくなった起動") and not self._inert(
            session := launches.session_id(self.supervisor_id, key)
        ):
            self.stop(session)

    def drain_remains(self) -> supervisor_records.Remains:
        from agent_toolkit._atk.loop import drain_remains  # noqa: PLC0415

        residents = drain.resident_sessions(state_file.read(self.directory)) | {self.supervisor_id}
        return drain_remains.collect(
            self.directory, _private_notes.default_private_notes(), self.supervisor_id, frozenset(residents)
        )

    def disable_service(self) -> str | None:
        from agent_toolkit._atk.loop_state import service  # noqa: PLC0415

        try:
            service.disable_autostart()
        except (OSError, ValueError, RuntimeError) as error:
            return " ".join(redact_secrets(str(error)).split())
        return None

    def _submission(
        self, key: str, arguments: supervisor_records.LaunchArguments, stopped: str | None = None
    ) -> supervisor_records.LaunchArguments:
        submission = arguments.copy()
        if _is_orchestrator(submission):
            from agent_toolkit._atk.loop import boot_state  # noqa: PLC0415
            from agent_toolkit._atk.wi import provisional  # noqa: PLC0415

            notes = _private_notes.default_private_notes()
            state = boot_state.text(self.directory, notes, self.supervisor_id, now=time.time())
            submission["prompt"] = f"{submission['prompt']}\n{state}"
            policies = provisional.orchestrator_notice(notes, submission["cwd"])
            self._launch_policies = (key, policies)
            if policies:
                submission["prompt"] += f"\n\n## AWIの先行適用（全件）\n{policies}"
            if stopped is not None and agents_db.exists():
                with launches.database() as connection:
                    submission["prompt"] += agents_replacement.carried_section(
                        connection, agents_replacement.carried(connection, stopped)
                    )
        return submission

    def stop(self, session_id: str) -> None:
        for command in ("kill", "stop"):
            self._close(command, session_id)

    def discard_ended(self, session_id: str) -> None:
        """追送で再開した担当は、中断せず例外にする。中断すると、配送済みの指示が失われる。 pyfltr: allow-comment(判断の理由)"""
        self._close("stop", session_id)
        if not self._inert(session_id):
            raise OSError(f"終わった担当を破棄できたか確かめられない: {session_id}")

    def _close(self, command: Literal["kill", "stop"], session_id: str) -> None:
        request: dict[str, object] = {"session_id": session_id}
        if command == "kill":
            request["timeout"] = children.KILL_WAIT_SECONDS
        arguments = json.dumps(request)
        try:
            result = children.atk(
                ["agents", command, "--arguments", arguments], session_id=self.supervisor_id, timeout=children.KILL_SECONDS
            )
            ok, detail = children.outcome(result)
        except (OSError, subprocess.SubprocessError, process_tree.ReclaimError) as error:
            ok, detail = False, str(error)
        if not ok:
            _report_failure(f"セッション{session_id}を{command}できない（後任・次の監査は続ける）: {detail}")

    @staticmethod
    def _inert(session_id: str) -> bool:
        return session_registry.resolve(session_id).phase in {session_registry.Phase.STOPPED, session_registry.Phase.MISSING}

    def _take_over_children(self, predecessor: str) -> None:
        arguments = json.dumps({"predecessor_session_id": predecessor})
        detail = ""
        for _ in range(_TAKE_OVER_ATTEMPTS):
            try:
                result = children.atk(
                    ["agents", "transfer-ownership", "--arguments", arguments], session_id=self.supervisor_id, timeout=120
                )
                ok, detail = children.outcome(result)
            except (OSError, ValueError, subprocess.SubprocessError, process_tree.ReclaimError) as error:
                ok, detail = False, str(error)
            if ok:
                return
        _report_failure(f"前任オーケストレーター{predecessor}の担当を引き取れない（担当のWIは所有の確認で戻る）: {detail}")

    def info(self, session_id: str) -> sv.SessionInfo:
        try:
            result = children.atk(["agents", "show", session_id], session_id=self.supervisor_id, timeout=60)
        except (OSError, subprocess.SubprocessError, process_tree.ReclaimError) as error:
            _report_failure(f"オーケストレーターの状態を照会できない: {error}")
            return sv.SessionInfo(sv.UNREACHABLE, error=str(error))
        if result.returncode != 0:
            if sessions.UNKNOWN in result.stdout + result.stderr:
                return sv.SessionInfo(None)
            detail = children.tail(result, 300)
            _report_failure(f"オーケストレーターの状態を照会できない: {detail}")
            return sv.SessionInfo(sv.UNREACHABLE, error=detail)
        try:
            value = children.json_output(result)
        except ValueError:
            detail = "オーケストレーターの状態を解釈できない"
            _report_failure(detail)
            return sv.SessionInfo(sv.UNREACHABLE, error=detail)
        self._report_usage_wait(session_id, value)
        return sv.SessionInfo(
            str(value.get("status") or ""),
            _number(value.get("context_tokens")),
            _number(value.get("context_window")),
            supervisor_records.quota(value),
            str(value["started_at"]) if value.get("started_at") else None,
            value.get("result_held") is True,
            str(value["engine"]) if isinstance(value.get("engine"), str) else None,
            None if value.get("status") in supervisor_records.ACTIVE_STATUSES else _connection(session_id),
            supervisor_records.authentication_failed(value),
            supervisor_records.error_excerpt(value) if value.get("status") == "failed" else "",
            value.get("result_available") is True,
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
        resets = display_time.format_display_iso(resets_at)
        print(f"オーケストレーターの利用上限の解除待ち（{limit_type}）。解除予定: {resets}", flush=True)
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
            _report_failure(f"オーケストレーターの利用上限の解除待ちを記録できない: {error}")

    def deliver(self, session_id: str, delivery_id: str, text: str | None) -> supervisor_records.Delivery:
        if not agents_db.is_agent_id(session_id):
            return supervisor_records.Delivery.GONE
        try:
            return supervisor_records.Delivery(
                children.agents_server().deliver(self.supervisor_id, session_id, delivery_id, text)
            )
        except sqlite3.Error as error:
            raise OSError(f"担当のDBを読み書きできない: {error}") from error

    def journal(self) -> Iterable[Mapping[str, Any]]:
        return children.agents_server().journal(self.supervisor_id)

    def registered_lanes(self) -> set[str] | None:
        listed = lane_records.list_resources()
        if listed["errors"]:
            _report_failure(f"レーンの登録を読めないため、process-loop/lanes/の片付けを見送る: {listed['errors'][0]}")
            return None
        # 表示番号は他のレーンが使い回すため照合に使わない。 pyfltr: allow-comment(判断の理由)
        return {str(item["record"]["lane"]) for item in listed["records"] if item["record"].get("lane")}

    def _command_path(self, ident: str, suffix: str) -> pathlib.Path:
        return self.directory / "commands" / f"{ident}.{suffix}"

    def start_command(self, ident: str, key: str, since: float) -> None:
        log = self._command_path(ident, "log")
        log.parent.mkdir(parents=True, exist_ok=True)
        arguments = [
            *(key, "--directory", str(self.directory), "--supervisor-id", self.supervisor_id),
            *("--since", str(since), "--result", str(self._command_path(ident, "json"))),
        ]
        with log.open("wb") as stream:
            process = subprocess.Popen(
                module_launch.command(children.PLUGIN_ROOT, "agent_toolkit._atk.loop.periodic_commands", *arguments),
                env=children.environment(self.supervisor_id),
                stdin=subprocess.DEVNULL,
                stdout=stream,
                stderr=subprocess.STDOUT,
            )
        self._commands[ident] = process
        if (identity := ProcessIdentity.of(process.pid)) is not None:
            atomic_write(self._command_path(ident, "process"), json.dumps(identity.payload()))

    def _command_process(self, ident: str) -> ProcessIdentity | None:
        if (process := self._commands.get(ident)) is not None and process.poll() is not None:
            return None
        try:
            identity = ProcessIdentity.parse(json.loads(self._command_path(ident, "process").read_text(encoding="utf-8")))
        except OSError, ValueError:
            return None
        return identity if identity.exists() else None

    def command_result(self, ident: str) -> supervisor_records.CommandResult | supervisor_records.CommandState:
        from pydantic import TypeAdapter  # noqa: PLC0415

        running = self._command_process(ident) is not None
        try:
            data = self._command_path(ident, "json").read_bytes()
            result = TypeAdapter(supervisor_records.CommandResult).validate_json(data, strict=True)
            if (stamp := (result.queue_counts or {}).get("観測時刻")) is not None:
                datetime.datetime.fromtimestamp(stamp)
            return result
        except FileNotFoundError:
            return supervisor_records.CommandState.RUNNING if running else supervisor_records.CommandState.LOST
        except (OSError, ValueError, OverflowError) as error:
            return supervisor_records.CommandResult(True, f"コマンドの結果を読めず失敗した: {ident}（{type(error).__name__}）")

    def stop_command(self, ident: str) -> None:
        if (identity := self._command_process(ident)) is not None:
            process_tree.stop_tree_by_pid(identity.pid)

    def reap(self) -> None:
        self._commands = {ident: process for ident, process in self._commands.items() if process.poll() is None}
        self.inherited = {pid for pid in self.inherited if _unfinished(pid)}

    def audit_remotes(self) -> list[place_status.RemoteState]:
        return place_status.remote_states()

    def quota_pressed(self, now: float) -> bool:
        return claude_guard.claude_quota_pressed(now)

    def claude_recovered(self, limit_type: str | None, since: float) -> bool:
        try:
            return launch_admission_port.admissions().claude_usage_recovered(limit_type, since, "orchestrate")
        except (OSError, RuntimeError, ValueError) as error:
            _report_failure(f"Claudeの利用枠の回復を確かめられない: {redact_secrets(str(error))}")
            return False

    def refresh_codex(self) -> None:
        try:
            launch_admission_port.admissions().refresh_codex()
        except (OSError, RuntimeError, ValueError) as error:
            _report_failure(f"Codexの利用枠を取り直せない: {redact_secrets(str(error))}")

    def admissions(self, now: float) -> list[launch_admission_port.Admission]:
        return launch_admission_port.admissions().evaluate("orchestrate", now=now)

    def connection_stops(self, now: float) -> list[stop_reasons.ConnectionStop]:
        return launch_admission_port.admissions().connection_stops("orchestrate", now)

    def record_connection(self, stop: stop_reasons.ConnectionStop) -> None:
        stop_reasons.record_connection("orchestrate", stop)

    def clear_connections(self, engine: str | None, connections: Iterable[str], now: float) -> None:
        stop_reasons.clear_connections("orchestrate", engine, connections, now=now)

    def vacancy(self) -> AbstractContextManager[bool]:
        return runner_records_port.vacancy(self.supervisor_id)

    def forget_declined_starts(self) -> None:
        runner_records_port.forget_declined_starts(self.supervisor_id)

    def publishing_place(self) -> bool:
        return publication_scope.publishing_place()

    def recover_distribution(self, attempted: set[str]) -> Any:
        from agent_toolkit._atk.loop import dotfiles_update  # noqa: PLC0415
        from agent_toolkit._common import storage_locations  # noqa: PLC0415

        repo = storage_locations.home() / "dotfiles"
        if not (repo / ".git").exists():
            return None
        return dotfiles_update.apply_update(repo, attempted=attempted)

    def open_failure(self, proposal: str, title: str, *, context: Mapping[str, Any] | None = None) -> str:
        from agent_toolkit._atk.loop import failure_questions  # noqa: PLC0415

        return failure_questions.open_question(_private_notes.default_private_notes(), proposal, title, context=context)

    def close_failure(self, proposal: str, name: str | None) -> bool:
        from agent_toolkit._atk.loop import failure_questions  # noqa: PLC0415

        return failure_questions.close_question(_private_notes.default_private_notes(), proposal, name)

    def apply_budget(
        self, budget: Mapping[str, Any], before_apply: Callable[[], None]
    ) -> Literal["applied", "declined", "outdated"] | None:
        from agent_toolkit._atk.loop import failure_questions  # noqa: PLC0415

        return failure_questions.apply_budget(_private_notes.default_private_notes(), budget, before_apply)


def _connection(session_id: str) -> str | None:
    record = session_registry.resolve(session_id).resume_info
    if record is None:
        return None
    if record.engine == "codex":
        return codex_connection.recorded_explicit_kind(record.codex_model_provider, record.codex_subscription_provider)
    return record.claude_connection


def _number(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def run(*, launched_code: bool = False) -> int:
    if not launched_code and (published := published_distribution.published_root(_ROOT)) is not None and published != _ROOT:
        print(f"公開中の配布物{published}で起動し直す（起動したコードは{_ROOT}）", flush=True)
        published_distribution.restart(published, sys.argv[1:])
    directory = root()
    directory.mkdir(parents=True, exist_ok=True)
    lock = FileLock(directory / "run.lock")
    restarted = os.environ.pop(RESTARTED_ENV, None) is not None
    inherited = _inherited_children() if restarted else set()
    try:
        # 起動し直しでは、前のプロセスがロックを手放すまで待つ（Windowsのexecvは新旧が一瞬重なる）。
        # pyfltr: allow-comment(外部制約)
        lock.acquire(timeout=_RESTART_LOCK_SECONDS if restarted else 0)
    except Timeout:
        pid = (read_heartbeat(directory) or {}).get("pid", "不明")
        outcome.report_success(f"スーパーバイザーは稼働中（PID {pid}）のため、この起動は何もしない")
        return 0
    try:
        if not restarted:
            (directory / "stop.json").unlink(missing_ok=True)
        loop = _Loop(directory, launched_code=launched_code)
        if restarted:
            loop.ops.inherited = inherited
        else:
            loop.supervisor.end_failure_pause("スーパーバイザーを起動し直した")
        code, target = loop.run()
    finally:
        lock.release()
    if target is not None:
        os.environ[RESTARTED_ENV] = "1"
        published_distribution.restart(target, sys.argv[1:])
    return code


# スーパーバイザーは会話IDだけを呼出元として担当を起動するため、担当の書込主体はいつもこの名前になる。
# pyfltr: allow-comment(判断の理由)
_WRITER = "root.json"


class _Loop:
    def __init__(self, directory: pathlib.Path, *, launched_code: bool) -> None:
        self.directory = directory
        self.launched_code = launched_code
        self.ops = AgentsOperations(directory)
        self.supervisor = sv.Supervisor(directory, self.ops, box=_private_notes.default_private_notes())
        self.ops.supervisor_id = self.supervisor.supervisor_id
        if scope := self.supervisor.state.service_scope:
            children.pin_service_scope(scope)
        self.waiter = sessions.Waiter(directory / "wait.log")
        self.stopping = False
        self.stop_signal: str | None = None

    def run(self) -> tuple[int, pathlib.Path | None]:
        identity = ProcessIdentity.of(os.getpid())
        atomic_write(
            self.directory / "runner.json",
            json.dumps({"pid": os.getpid(), "process": identity.payload() if identity else None}),
        )
        self._continue_drain()
        for name in ("SIGTERM", "SIGINT"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), self._signal)
        current = published_distribution.generation(_ROOT)
        print(f"スーパーバイザーを起動した（{current}、コード {_ROOT}、記録 {self.directory}）", flush=True)
        from agent_toolkit._atk.loop_state import service  # noqa: PLC0415

        migrated = False
        last_release = -60.0
        last_check = 0.0
        last_generation = time.monotonic()
        last_leases: float | None = None
        try:
            while not self.stopping:
                now = time.monotonic()
                if last_leases is None or now - last_leases >= leases.INTERVAL_SECONDS:
                    last_leases = now
                    self._reconcile_leases()
                    if drain.read(self.directory) is None:
                        _claim_publishers()
                woke = self._poll_waiter()
                if woke or self._requested() or now - last_check >= _CHECK_SECONDS:
                    last_check = now
                    self.ops.reap()
                    if self.supervisor.step(time.time(), current) == "stop":
                        print("スーパーバイザーを止める", flush=True)
                        return 0, None
                if now - last_release >= 60:
                    last_release = now
                    if not migrated:
                        process = self.waiter.process
                        owned = {process.pid} if process is not None and process.poll() is None else set()
                        try:
                            migrated = service.migrate(owned)
                        except OSError, ValueError, RuntimeError:
                            _report_failure("process-loopのユニットを更新できないため、次の点検で再試行する")
                    try:
                        scheduled_release.advance(
                            self.directory,
                            self.ops,
                            self.ops.supervisor_id,
                            time.time(),
                            draining=drain.read(self.directory) is not None,
                        )
                    except _RECORD_ERRORS as error:
                        _report_failure(f"定時便の確認を再試行する: {type(error).__name__}: {error}")
                    try:
                        merge_queue_worker.advance(
                            self.directory,
                            self.ops,
                            time.time(),
                            self.supervisor.add_note,
                            draining=drain.read(self.directory) is not None,
                        )
                    except _RECORD_ERRORS as error:
                        _report_failure(f"マージキューの確認を再試行する: {type(error).__name__}: {error}")
                if now - last_generation >= _GENERATION_SECONDS:
                    last_generation = now
                    try:
                        target = restart_target(_ROOT, current, launched_code=self.launched_code)
                    except (OSError, ValueError) as error:
                        _report_failure(f"配布物の変化を確かめられないため、次の確認で読み直す: {error}")
                    else:
                        if target is not None:
                            return 0, target
                time.sleep(_TICK_SECONDS)
            print(f"{self.stop_signal or 'シグナル'}を受けたためスーパーバイザーを止める", flush=True)
            return 0, None
        finally:
            self.waiter.close()

    def _continue_drain(self) -> None:
        from agent_toolkit._atk.loop_state import service  # noqa: PLC0415

        record = drain.read(self.directory)
        if record is None:
            return
        if record.stopping:
            if not service.in_service(os.getpid()):
                drain.clear(self.directory)
                return
            drain.mark_stopping(self.directory, record.at, stopping=False)
        print(f"終了待ちを続ける（解除は{drain.RESUME_COMMAND}）", flush=True)

    def _reconcile_leases(self) -> None:
        result = leases.reconcile(self.supervisor.supervisor_id, datetime.datetime.now(datetime.UTC))
        if result is not None and result.updated:
            print(f"WIの所有の記録を更新した: {', '.join(result.updated)}", flush=True)

    def _signal(self, number: int, _frame: object) -> None:
        self.stop_signal = signal.Signals(number).name
        self.stopping = True

    def _requested(self) -> bool:
        st = self.supervisor.state
        paused = st.failure_pause_until is not None and time.time() < st.failure_pause_until
        if paused or self.supervisor.waiting:
            return (self.directory / "stop.json").exists()
        starting = st.pending_handoff is not None or st.orchestrator is None
        if starting and not self.supervisor.retries_at_check_interval():
            return True
        return (self.directory / "stop.json").exists() or (self.directory / "handoff.json").exists()

    def _poll_waiter(self) -> bool:
        if self.supervisor.state.orchestrator is None:
            return False
        supervisor_id = self.supervisor.supervisor_id
        waiter = self.waiter
        if waiter.busy():
            return False
        try:
            backlog = children.agents_server().backlog(supervisor_id, _WRITER)
            running = agents_db.awaited_agents(supervisor_id, _WRITER, supervisor_id, parent=None)
        except (OSError, sqlite3.Error) as error:
            _report_failure(f"待機の材料を確かめられなかった（次の周期で確かめ直す）: {error}")
            return waiter.poll(supervisor_id, False)
        # 0件の判定後に現れた結果を抑えないよう、古い登録との比較には起動時の材料を使う。
        # 移管先とランナーでは実行中と結果待ちで同じIDを使うため、確認済みの対象を優先する。 pyfltr: allow-comment(判断の理由)
        if waiter.exit_code() == sessions.ABSENT:
            waiter.absent_backlog = waiter.started_backlog
        if backlog != waiter.absent_backlog:
            waiter.absent_backlog = ()
        wanted = (
            bool(running)
            or bool(backlog and not waiter.absent_backlog)
            or any(item.startswith("transferred:") for item in backlog)
        )
        if wanted:
            waiter.started_backlog = backlog
        return waiter.poll(supervisor_id, wanted)
