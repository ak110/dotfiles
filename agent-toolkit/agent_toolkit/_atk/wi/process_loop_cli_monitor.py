"""起動した統括のCLIを待ち、会話IDの公開、利用上限、無出力、定期の判定を監視する。  pyfltr: allow-comment"""

import contextlib
import json
import pathlib
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Collection

import psutil

from agent_toolkit._atk import claude_connection as _connection
from agent_toolkit._atk import codex_connection as _codex_connection
from agent_toolkit._atk import managed_temp, usage_limit_policy, usage_refresh
from agent_toolkit._atk.wi import process_loop_checks, process_loop_observe
from agent_toolkit._atk.wi import process_loop_compaction as _compaction
from agent_toolkit._atk.wi import process_loop_connection as _live_connection
from agent_toolkit._atk.wi import process_loop_control as _control
from agent_toolkit._atk.wi import process_loop_env as _pl_env
from agent_toolkit._atk.wi import process_loop_identity as startup_identity
from agent_toolkit._atk.wi import process_loop_log as _process_loop_log
from agent_toolkit._atk.wi import process_loop_schedule as _schedule
from agent_toolkit._atk.wi import process_loop_session_argv as _argv
from agent_toolkit._atk.wi import process_loop_startup as _startup
from agent_toolkit._common import antigravity_cli, process_tree
from agent_toolkit._common import claude_usage_limit as _claude_usage_limit
from agent_toolkit._common import codex_usage_limit as _codex_usage_limit
from agent_toolkit._common import host_homes as _host_homes
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common import process_loop_session as _coordinator_identity
from agent_toolkit._common import session_record_paths as _record_paths
from agent_toolkit._common import session_registry as _registry
from agent_toolkit._common.next_action import recover_from_failure
from agent_toolkit._common.process_loop_migration import ACTIVE_HOME_ENV
lazy from agent_toolkit._atk.wi import process_loop_herdr as _herdr
lazy from agent_toolkit._atk.wi import process_loop_linux_supervisor as _supervision
lazy from agent_toolkit._atk.wi import process_loop_state_migration as _migration

_PRUNE_CHILDREN_INTERVAL_SECONDS = 30.0


class ClaudeUsageLimit(Exception):
    def __init__(self, session_id: str, limit: _claude_usage_limit.UsageLimitState | None = None) -> None:
        super().__init__(session_id)
        self.session_id = session_id
        self.limit = limit


def _attach_orchestrator_child(identifier: str, child: _registry.ProcessIdentity) -> None:
    resolution = _registry.resolve(identifier)
    info = resolution.resume_info
    owner = _registry.owner_process()
    if resolution.state is not _registry.Resolution.RUNNING or info is None or owner is None:
        return
    _registry.publish(
        identifier,
        state=_registry.PublicationState.PENDING_RUNNING,
        engine="claude",
        cwd=info.cwd,
        model=info.model,
        effort=info.effort,
        turn_seq=info.turn_seq,
        model_type="cli",
        claude_api_env_file=info.claude_api_env_file,
        claude_connection=info.claude_connection,
        claude_role="orchestrator",
        processes=(owner, child),
    )


def _unconfirmed_supervisor(
    error: _supervision.SupervisorLost, *, context: str, known: Collection[psutil.Process] = ()
) -> process_tree.ReclaimError:
    return process_tree.ReclaimError(
        [f"生成の停止を確認できない: {error}"], list(known), context=context, unresolved=[str(error)]
    )


def _report_reclaim_failure(
    failure: process_tree.ReclaimError,
    on_residual: Callable[[process_tree.ReclaimError], None] | None,
) -> None:
    process_tree.log_residual(failure.residual, context=failure.context)
    if on_residual is not None:
        on_residual(failure)


def _stop_orchestrator(
    process: subprocess.Popen[bytes] | _supervision.LinuxSupervisor,
    *,
    context: str,
    on_residual: Callable[[process_tree.ReclaimError], None] | None,
    known: Collection[psutil.Process] | None = None,
    pins: process_tree.ProcessIdentityPins | None = None,
) -> None:
    if isinstance(process, _supervision.LinuxSupervisor):
        try:
            process.stop()
        except _supervision.SupervisorLost as error:
            failure = _unconfirmed_supervisor(error, context=context, known=known or ())
        else:
            failure = None
    else:
        failure = process_tree.stop_owned_process(process, context=context, known=known or (), pins=pins)
    if failure is None:
        return
    _report_reclaim_failure(failure, on_residual)
    raise failure


def _raise_claude_usage_limit(
    process: subprocess.Popen[bytes] | _supervision.LinuxSupervisor,
    env: dict[str, str],
    identifier: str | None,
    on_residual: Callable[[process_tree.ReclaimError], None] | None = None,
    *,
    known: Collection[psutil.Process],
    pins: process_tree.ProcessIdentityPins,
) -> None:
    if identifier is None:
        return
    request = _host_homes.claude_config_dir(env) / "agent-toolkit-function-hooks" / f"rate-limit-{identifier}.txt"
    try:
        limited = request.read_text(encoding="utf-8") == "requested"
    except FileNotFoundError:
        return
    if not limited:
        return
    _stop_orchestrator(
        process,
        context="process-loop usage-limit switch",
        on_residual=on_residual,
        known=known,
        pins=pins,
    )
    request.unlink(missing_ok=True)
    raise ClaudeUsageLimit(identifier)


def _unwaited_weekly_limit(
    connection: _connection.Connection, env: dict[str, str]
) -> _claude_usage_limit.UsageLimitState | None:
    if connection.kind not in {"subscription", "inherit"} or usage_limit_policy.should_wait("claude", "seven_day"):
        return None
    if connection.kind == "inherit" and any(
        env.get(key) for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")
    ):
        return None
    try:
        windows = usage_refresh.refresh_claude(connection, env)
    except OSError, ValueError, subprocess.TimeoutExpired:
        return None
    now = time.time()
    for window in windows:
        if (
            window.window_id in {"weekly_all", "seven_day"}
            and window.scope == "all"
            and window.used_percent is not None
            and window.used_percent >= 100
            and window.resets_at is not None
            and window.resets_at > now
        ):
            return _claude_usage_limit.UsageLimitState("rejected", "seven_day", int(window.resets_at))
    return None


class _BackgroundCall[T]:
    """無出力の監視を止めないよう、戻らないおそれのある外部の照会を別スレッドで実行する。

    照会が戻らなくても監視の待機ループは進み、終了時にもスレッドの終了を待たない。
    照会の例外は`result`で呼び出し側へ送出する。  pyfltr: allow-comment
    """

    def __init__(self, function: Callable[..., T], *args: object) -> None:
        self._result: T | None = None
        self._error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, args=(function, *args), daemon=True)
        self._thread.start()

    def _run(self, function: Callable[..., T], *args: object) -> None:
        try:
            self._result = function(*args)
        except BaseException as error:  # pylint: disable=broad-exception-caught  # 呼び出し側のスレッドで送出し直す
            self._error = error

    def wait(self, timeout: float) -> bool:
        """最大`timeout`秒だけ終了を待ち、終了していれば真を返す。  pyfltr: allow-comment"""
        self._thread.join(timeout)
        return not self._thread.is_alive()

    def result(self) -> T | None:
        if self._error is not None:
            raise self._error
        return self._result


def _refresh_schedule(initial: bool, segment: float, notice: _startup.Notice, orchestrator: str | None) -> None:
    try:
        with _startup.waiting("起動後の版・公開状況の確認", notice=notice) if initial else contextlib.nullcontext():
            _schedule.refresh(time.time(), expected_segment=segment, orchestrator=orchestrator)
    except Exception as error:  # noqa: BLE001  # 時機の判定の失敗で巡回を止めない
        _process_loop_log.append("schedule_refresh_failed", error=type(error).__name__, detail=str(error))


class _ActivityRecord:
    def __init__(self) -> None:
        self.identifier: str | None = None
        self.paths: tuple[pathlib.Path, ...] = ()
        self.next_lookup = 0.0


def _last_record_update(
    identifier: str | None,
    env: dict[str, str],
    started_at: float,
    activity: _ActivityRecord,
    force: bool = False,
) -> float:
    if identifier is None:
        return started_at
    if activity.identifier != identifier:
        activity.identifier, activity.paths, activity.next_lookup = identifier, (), 0.0
    now = time.monotonic()
    if force or (not activity.paths and now >= activity.next_lookup):
        record = _record_paths.find_session_record(
            identifier, codex_home=_host_homes.codex_home(env), claude_home=_host_homes.claude_config_dir(env)
        )
        activity.paths = () if record is None else record.paths
        activity.next_lookup = now + 5.0
    updates = []
    retained = []
    for path in activity.paths:
        try:
            updates.append(path.stat().st_mtime)
        except FileNotFoundError:
            continue
        retained.append(path)
    activity.paths = tuple(retained)
    return max(updates, default=started_at)


def _prune_exited_descendants(known: set[psutil.Process], observed: list[psutil.Process], root_pid: int) -> None:
    for target in known.difference(observed):
        if target.pid != root_pid:
            with contextlib.suppress(psutil.Error, OSError):
                if not target.is_running():
                    known.discard(target)


def _receive_stream_lines(pending: bytearray, chunk: bytes, *, exited: bool = False) -> list[bytes]:
    if not chunk:
        if not exited or not pending:
            return []
        last = bytes(pending)
        pending.clear()
        return [last]
    lines = chunk.split(b"\n")
    pending.extend(lines[0])
    if len(lines) == 1:
        return []
    lines[0] = bytes(pending)
    pending[:] = lines.pop()
    return lines


def run_cli_session(
    argv: list[str],
    env: dict[str, str],
    cwd: pathlib.Path,
    *,
    orchestrator: str = "codex",
    model: str | None = None,
    effort: str | None = None,
    on_session_started: Callable[[str], None] | None = None,
    on_process_started: Callable[[_registry.ProcessIdentity], None] | None = None,
    on_residual: Callable[[process_tree.ReclaimError], None] | None = None,
    codex_provider: str | None = None,
    codex_subscription_only: bool = False,
    claude_subscription_only: bool = False,
    resume_request_id: str | None = None,
    prepare_resume: Callable[[], None] | None = None,
    publish_resume: Callable[[_registry.PublicationState], None] | None = None,
    claude_connection: _connection.Connection | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """既存のCLI待機で実行主体を保持し、上限停止と無出力停止を監視する。

    Codexの`codex_provider`は再開時に同じ接続を使うため、セッション記録へ保存する。
    """
    started_at = time.time()
    last_usage_check = time.monotonic()
    next_prune = last_usage_check + _PRUNE_CHILDREN_INTERVAL_SECONDS
    scheduled = env.get(_coordinator_identity.ONCE_ENV) != "1"
    herdr_watch = _herdr.HerdrWatch.detect(env) if env.get("HERDR_ENV") == "1" else None
    herdr_call: _BackgroundCall[None] | None = None
    next_herdr = last_usage_check
    next_herdr_metadata = last_usage_check
    next_refresh = last_usage_check
    next_inspection = last_usage_check + process_loop_observe.INSPECTION_INTERVAL_SECONDS
    # CI失敗の定期確認は巡回の開始直後にも行い、その後は点検と同じ周期で起動する。  # pyfltr: allow-comment
    next_alert_check = last_usage_check
    refresh_call: _BackgroundCall[None] | None = None
    connection_call: _BackgroundCall[None] | None = None
    version_notice = _startup.Notice()
    live_probe = _live_connection.ProbeLifetime()
    segment = _schedule.segment_started_at() if scheduled else None
    usage_check: tuple[_BackgroundCall[_claude_usage_limit.UsageLimitState | None], float] | None = None
    rollout: pathlib.Path | None = None
    rollout_monitor = _codex_usage_limit.RolloutMonitor()
    activity = _ActivityRecord()
    published: str | None = None
    identity_pending = True
    captured = None
    # 時間上限なし: 長時間の子セッションの実行そのものであり、無出力の監視と中断は呼び出し側の待機ループが扱う。
    with contextlib.ExitStack() as resources, process_tree.ProcessIdentityPins() as pins:
        stream_reader = None
        stream_buffer = bytearray()
        stdout = None
        stream_path: pathlib.Path | None = None
        streamed = (orchestrator == "codex" and "--json" in argv) or (orchestrator == "agy" and "-p" in argv)
        if streamed:
            stream_path = managed_temp.create_output_temp("process-loop-stream") / "stdout.jsonl"
            stdout = resources.enter_context(stream_path.open("wb"))
            stream_reader = resources.enter_context(stream_path.open("rb"))
            print(f"{orchestrator}の実行出力: {stream_path}", flush=True)

        def receive_identity() -> bool:
            if stream_reader is None:
                return False
            chunk = stream_reader.read(64 * 1024)
            exited = not chunk and bool(stream_buffer) and process is not None and process.poll() is not None
            for raw in _receive_stream_lines(stream_buffer, chunk, exited=exited):
                line = raw.decode("utf-8", errors="replace")
                identifier = _codex_usage_limit.thread_id_from_stream_lines((line,)) if orchestrator == "codex" else None
                if orchestrator == "agy":
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    identifier = antigravity_cli.event_session_id(event) if isinstance(event, dict) else None
                if identifier is not None:
                    previous = env.get(_pl_env.PROCESS_LOOP_SESSION_ID_ENV)
                    if previous is not None and previous != identifier:
                        raise ValueError("CLIが返した実会話IDが再開対象と一致しない")
                    env[_pl_env.PROCESS_LOOP_SESSION_ID_ENV] = identifier
            return bool(chunk)

        process: subprocess.Popen[bytes] | _supervision.LinuxSupervisor | None = None
        known: set[psutil.Process] = set()
        try:
            with _control.resume_launch(resume_request_id) as request:
                if prepare_resume is not None:
                    try:
                        with _startup.waiting("再開前の圧縮"):
                            prepare_resume()
                    except _compaction.CompactionFailed as error:
                        _process_loop_log.append(
                            "session_resume_without_compaction",
                            session_id=env[_pl_env.PROCESS_LOOP_SESSION_ID_ENV],
                            detail=str(error),
                        )
                    _argv.clear_rate_limit_request(env, env[_pl_env.PROCESS_LOOP_SESSION_ID_ENV])
                with _process_loop_log.launch_instructions(starting_process=True) as instructions:
                    if instructions:
                        argv = [*argv[:-1], f"{argv[-1]}\n\n追加指示:\n{instructions}"]
                    with _startup.waiting("統括CLIの起動準備"):
                        child_env, migrated_home = _migration.prepare_launch(request, env, cwd, orchestrator)
                    if publish_resume is not None:
                        publish_resume(_registry.PublicationState.PENDING_RUNNING)
                    try:
                        process = resources.enter_context(
                            _supervision.LinuxSupervisor.launch(argv, env=child_env, cwd=cwd, stdout=stdout)
                        )
                        if process is None:
                            process = resources.enter_context(
                                subprocess.Popen(
                                    argv,
                                    env=child_env,
                                    cwd=cwd,
                                    stdout=stdout,
                                    creationflags=_pl_env.session_creation_flags(orchestrator),
                                )
                            )
                    except _supervision.SupervisorLost as error:
                        failure = _unconfirmed_supervisor(error, context="process-loop launch")
                        _report_reclaim_failure(failure, on_residual)
                        raise failure from error
                    except OSError:
                        if publish_resume is not None:
                            publish_resume(_registry.PublicationState.RESULT_INTERRUPTED)
                        raise
                    if migrated_home is not None:
                        env[ACTIVE_HOME_ENV] = migrated_home
            supervised = isinstance(process, _supervision.LinuxSupervisor)
            if supervised:
                with contextlib.suppress(psutil.Error):
                    known.add(psutil.Process(process.pid))
            else:
                known.update(process_tree.collect_descendants(process.pid, pins=pins, include_root=True))
            engine_identity = _registry.ProcessIdentity.of(process.pid)
            if engine_identity is None:
                raise _next_action.ActionableError(
                    "統括CLIのPIDと起動時刻を取得できない",
                    next_action=recover_from_failure(
                        component="統括CLIの識別",
                        evidence="診断と実行元",
                        first_step="起動するCLIの実体を確認する",
                        retry="CLIを修復し、統括が未起動の場合だけ再試行する",
                    ),
                )
            if on_process_started is not None:
                on_process_started(engine_identity)
            if isinstance(process, _supervision.LinuxSupervisor):
                process.acknowledge_identity()
            while True:
                if not supervised:
                    observed = process_tree.collect_descendants(process.pid, pins=pins)
                    # Windowsでは終了した親からも保持中のハンドルとPPIDで子を辿る。  # pyfltr: allow-comment
                    if sys.platform != "win32" and (now := time.monotonic()) >= next_prune:
                        _prune_exited_descendants(known, observed, process.pid)
                        next_prune = now + _PRUNE_CHILDREN_INTERVAL_SECONDS
                    known.update(observed)
                receive_identity()
                if identity_pending:
                    captured = startup_identity.read(env)
                    if captured is None:
                        identity_pending = False
                    elif captured.get("session_id"):
                        if captured.get("host") != orchestrator:
                            raise ValueError("SessionStartの実行engineが起動したCLIと一致しない")
                        env[_pl_env.PROCESS_LOOP_SESSION_ID_ENV] = captured["session_id"]
                if (
                    orchestrator == "codex"
                    and not streamed
                    and rollout is None
                    and (captured is None or captured.get("session_id"))
                ):
                    known_session = env.get(_pl_env.PROCESS_LOOP_SESSION_ID_ENV)
                    if known_session is not None:
                        record = _record_paths.find_session_record(known_session, codex_home=_host_homes.codex_home(env))
                        rollout = record.paths[0] if record and record.paths else None
                    else:
                        rollout = _codex_usage_limit.find_session_rollout(
                            cwd, started_at, codex_home=_host_homes.codex_home(env)
                        )
                    if rollout is not None:
                        env[_pl_env.PROCESS_LOOP_SESSION_ID_ENV] = _record_paths.codex_session_id(rollout)
                identifier = (
                    captured.get("session_id") if captured is not None else env.get(_pl_env.PROCESS_LOOP_SESSION_ID_ENV)
                )
                if identifier is not None and identifier != published:
                    identity = engine_identity if supervised else _registry.ProcessIdentity.of(process.pid)
                    if orchestrator == "claude" and identity is not None and captured is None:
                        _attach_orchestrator_child(identifier, identity)
                    else:
                        _registry.publish(
                            identifier,
                            state=_registry.PublicationState.PENDING_RUNNING,
                            engine=orchestrator,
                            model=model,
                            effort=effort,
                            cwd=captured["cwd"] if captured is not None else str(cwd),
                            model_type="cli",
                            claude_api_env_file=claude_connection.api_env_file if claude_connection is not None else None,
                            claude_connection=claude_connection.kind if claude_connection is not None else None,
                            claude_role="orchestrator" if orchestrator == "claude" else None,
                            codex_model_provider=codex_provider,
                            codex_subscription_provider=(
                                _codex_connection.SUBSCRIPTION_PROVIDER
                                if codex_subscription_only
                                else _codex_connection.subscription_provider_for(codex_provider)
                            ),
                            processes=tuple(item for item in (_registry.owner_process(), identity) if item),
                        )
                    if on_session_started is not None:
                        on_session_started(identifier)
                    if captured is not None:
                        startup_identity.acknowledge(env)
                        identity_pending = False
                    published = identifier
                try:
                    returncode = process.wait(timeout=1)
                    if streamed and published is None:
                        more = receive_identity()
                        if more or env.get(_pl_env.PROCESS_LOOP_SESSION_ID_ENV) is not None:
                            continue
                        raise ValueError(f"CLIの実会話IDを取得できない。実行出力を確認する: {stream_path}")
                    if orchestrator == "claude":
                        _raise_claude_usage_limit(process, env, identifier, on_residual, known=known, pins=pins)
                    version_notice.close()
                    if isinstance(process, _supervision.LinuxSupervisor):
                        process.finish()
                    return subprocess.CompletedProcess(argv, returncode)
                except subprocess.TimeoutExpired:
                    if orchestrator == "claude":
                        _raise_claude_usage_limit(process, env, identifier, on_residual, known=known, pins=pins)
                    if (
                        herdr_watch is not None
                        and not herdr_watch.failed
                        and published is not None
                        and (herdr_now := time.monotonic()) >= next_herdr
                        and (herdr_call is None or herdr_call.wait(0))
                    ):
                        refresh_metadata = herdr_now >= next_herdr_metadata
                        herdr_call = _BackgroundCall(
                            lambda now, root, refresh: herdr_watch.observe(now, root, refresh_metadata=refresh),
                            herdr_now,
                            published,
                            refresh_metadata,
                        )
                        next_herdr = herdr_now + _herdr.STATUS_INTERVAL_SECONDS
                        if refresh_metadata:
                            next_herdr_metadata = herdr_now + _schedule.EVALUATE_INTERVAL_SECONDS
                    if scheduled and (now_monotonic := time.monotonic()) >= next_refresh:
                        # 判定は外部の照会を伴うため別スレッドで行い、前回の終了前は重ねない。  # pyfltr: allow-comment
                        if segment is not None and (refresh_call is None or refresh_call.wait(0)):
                            refresh_call = _BackgroundCall(
                                _refresh_schedule, refresh_call is None, segment, version_notice, published
                            )
                        if (
                            segment is not None
                            and not claude_subscription_only
                            and claude_connection is not None
                            and (connection_call is None or connection_call.wait(0))
                        ):
                            if connection_call is not None:
                                try:
                                    connection_call.result()
                                except process_tree.ReclaimError:
                                    _stop_orchestrator(
                                        process,
                                        context="process-loop PAYG probe",
                                        on_residual=on_residual,
                                        known=known,
                                        pins=pins,
                                    )
                                    raise
                            connection_call = _BackgroundCall(
                                _live_connection.check_live_connection, segment, claude_connection, dict(env), cwd, live_probe
                            )
                        next_refresh = now_monotonic + _schedule.EVALUATE_INTERVAL_SECONDS
                        if now_monotonic >= next_inspection:
                            process_loop_checks.launch_inspection(cwd)
                            next_inspection = now_monotonic + process_loop_observe.INSPECTION_INTERVAL_SECONDS
                        if now_monotonic >= next_alert_check:
                            process_loop_checks.launch_alert_checks()
                            next_alert_check = now_monotonic + process_loop_observe.INSPECTION_INTERVAL_SECONDS
                    updated = _last_record_update(identifier, env, started_at, activity)
                    if (
                        orchestrator == "claude"
                        and identifier is not None
                        and claude_connection is not None
                        and usage_check is None
                        and time.time() - updated >= _claude_usage_limit.RECHECK_SECONDS
                        and time.monotonic() - last_usage_check >= _claude_usage_limit.RECHECK_SECONDS
                    ):
                        last_usage_check = time.monotonic()
                        usage_check = (_BackgroundCall(_unwaited_weekly_limit, claude_connection, dict(env)), updated)
                    if identifier is not None and usage_check is not None and usage_check[0].wait(1.0):
                        (call, checked_update), usage_check = usage_check, None
                        limit = call.result()
                        latest_update = _last_record_update(identifier, env, started_at, activity, limit is not None)
                        if limit is not None and latest_update == checked_update and process.poll() is None:
                            _stop_orchestrator(
                                process,
                                context="process-loop weekly usage limit",
                                on_residual=on_residual,
                                known=known,
                                pins=pins,
                            )
                            raise ClaudeUsageLimit(identifier, limit) from None
                        updated = latest_update
                    if (
                        time.time() - updated > 9600
                        and time.time() - _last_record_update(identifier, env, started_at, activity, True) > 9600
                    ):
                        _process_loop_log.append("session_stalled", session_id=identifier or "")
                        _stop_orchestrator(
                            process,
                            context="process-loop stalled",
                            on_residual=on_residual,
                            known=known,
                            pins=pins,
                        )
                        return subprocess.CompletedProcess(argv, 1)
                    if rollout is not None and rollout_monitor.check(rollout) is not None:
                        _process_loop_log.append("session_usage_limit", rollout_path=str(rollout))
                        _stop_orchestrator(
                            process,
                            context="process-loop usage-limit",
                            on_residual=on_residual,
                            known=known,
                            pins=pins,
                        )
                        return subprocess.CompletedProcess(argv, 0)
        except BaseException as error:
            version_notice.close()
            live_probe.cancelled.set()
            if process is not None and not isinstance(error, (ClaudeUsageLimit, process_tree.ReclaimError)):
                _stop_orchestrator(
                    process,
                    context="process-loop exception",
                    on_residual=on_residual,
                    known=known,
                    pins=pins,
                )
            raise
        finally:
            version_notice.close()
            try:
                live_probe.close()
            except process_tree.ReclaimError as error:
                _report_reclaim_failure(error, on_residual)
                raise
