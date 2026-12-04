import dataclasses
import pathlib
import sys
import threading
import time

from agent_toolkit._atk import claude_connection, config_resolution, orchestrator, usage_refresh
from agent_toolkit._atk.wi import process_loop_log, process_loop_schedule
from agent_toolkit._common import automated_prompt, process_tree

AVAILABILITY_PROBE_PROMPT = automated_prompt.wrap(
    "応答できる場合はOKだけを返してください。",
    source=automated_prompt.SOURCE_PROCESS_LOOP,
    kind=automated_prompt.KIND_AVAILABILITY_PROBE,
)


class ProbeLifetime:
    def __init__(self) -> None:
        self.cancelled = threading.Event()
        self._lock = threading.Lock()
        self._failure: process_tree.ReclaimError | None = None

    def available(self, env: dict[str, str], cwd: pathlib.Path) -> bool:
        with self._lock:
            if self.cancelled.is_set():
                return False
            try:
                return orchestrator.claude_cli_payg_available(env, cwd, AVAILABILITY_PROBE_PROMPT, cancelled=self.cancelled)
            except process_tree.ReclaimError as error:
                self._failure = error
                raise

    def close(self) -> None:
        self.cancelled.set()
        with self._lock:
            if self._failure is not None:
                raise self._failure


def check_live_connection(
    segment: float,
    connection: claude_connection.Connection,
    env: dict[str, str],
    cwd: pathlib.Path,
    probe: ProbeLifetime,
) -> None:
    try:
        _check_live_connection(segment, connection, env, cwd, probe)
    except process_tree.ReclaimError:
        raise
    except Exception as error:  # noqa: BLE001  # 補助判定の失敗だけでは操作中の統括を止めない。
        process_loop_log.append("claude_connection_refresh_failed", error=type(error).__name__)


def _check_live_connection(
    segment: float,
    connection: claude_connection.Connection,
    env: dict[str, str],
    cwd: pathlib.Path,
    probe: ProbeLifetime,
) -> None:
    if connection.kind == "payg":
        reason = "none" if config_resolution.payg_budget_status("claude").allowed else "payg_budget"
    elif connection.kind == "subscription":
        reason = _subscription_switch_reason(segment, connection, env, cwd, probe)
    else:
        return
    if reason is None or probe.cancelled.is_set() or not process_loop_schedule.record_connection_switch(segment, reason):
        return
    explanation = {
        "payg_budget": "従量課金の週予算が無効または上限に到達",
        "imminent": "次の作業の区切りまでにサブスク枠が尽きる見込み",
        "reached": "サブスク枠の上限に到達",
    }[reason]
    print(f"Claude統括の接続を切替予定: {explanation}（進行中の操作の終了後）", file=sys.stderr, flush=True)
    process_loop_log.append("claude_connection_rotation", connection=connection.kind, reason=reason)


def _subscription_switch_reason(
    segment: float,
    connection: claude_connection.Connection,
    env: dict[str, str],
    cwd: pathlib.Path,
    probe: ProbeLifetime,
) -> str | None:
    try:
        claude_connection.configured_connection("payg", env=env, interactive=True)
    except ValueError:
        return "unknown"
    windows = usage_refresh.refresh_claude(connection, env)
    if not windows:
        return "unknown"
    observed = [dataclasses.asdict(window) for window in windows]
    reason = config_resolution.claude_cli_subscription_pressure({"windows": observed}, observed[0], time.time())
    if reason not in {"imminent", "reached"}:
        return reason
    if probe.cancelled.is_set() or not process_loop_schedule.claim_payg_probe(segment, time.monotonic()):
        return None
    available = probe.available(env, cwd)
    if probe.cancelled.is_set():
        return None
    process_loop_log.append("claude_payg_availability", available=available)
    return reason if available else "unavailable"
