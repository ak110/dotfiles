from __future__ import annotations

import os
import pathlib
import time
from collections.abc import Mapping

from agent_toolkit._common import process_loop_session, runtime_environment, service_distribution, service_load
from agent_toolkit._common.delegated_session import is_delegated
from agent_toolkit._common.display_time import format_display_time
from agent_toolkit._common.session_state import update_state

_SERVICE_LOAD_KEY = "progress_service_load"


def claim_service_load_notice(
    session_id: str,
    *,
    now: float | None = None,
    directory: pathlib.Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    environment = os.environ if environ is None else environ
    if is_delegated(environment) or not process_loop_session.is_identified_process_loop_session(session_id, environment):
        return ""
    if directory is None:
        try:
            caller = runtime_environment.CallerContext(environment, pathlib.Path.cwd())
            directory = service_distribution.scoped_namespace(
                service_distribution.normal_namespace(caller), environment.get(service_distribution.SCOPE_ENV)
            )
        except OSError, ValueError:
            return ""
    _, sample = service_load.read_current(directory, now=time.time() if now is None else now)
    if sample is None:
        return ""
    excessive = [row for row in sample.windows if row.status() in ("excessive", "quiet_excessive")]
    if not excessive:
        return ""
    claimed: list[service_load.Window] = []
    identity = f"{sample.generation}/{sample.process}"

    def claim(state: dict) -> dict | None:
        seen = state.get(_SERVICE_LOAD_KEY)
        seen = seen if isinstance(seen, dict) else {}
        sequence = seen.get(identity)
        previous = sequence if isinstance(sequence, int) and not isinstance(sequence, bool) else 0
        claimed.extend(row for row in excessive if row.sequence > previous)
        if not claimed:
            return None
        # 受付先が旧世代へ戻った場合も同じプロセスの区間を再通知しない。pyfltr: allow-comment
        state[_SERVICE_LOAD_KEY] = {**seen, identity: max(row.sequence for row in claimed)}
        return state

    if not update_state(session_id, claim):
        return ""
    lines = []
    for row in claimed:
        ended = format_display_time(row.ended_at, seconds=True)
        cpu = "未計測" if row.cpu_seconds is None else f"{row.cpu_seconds:.2f}秒"
        counts = _service_io_pair(row.read_count, row.write_count, "回")
        sizes = _service_io_pair(row.read_bytes, row.write_bytes, "B")
        tag = "0イベントで過大" if row.events == 0 else "過大"
        lines.append(
            f"- 区間{row.sequence}（{ended}までの{row.elapsed_seconds:.0f}秒、{tag}）: "
            f"稼働担当最大{row.active_agents_peak}、イベント{row.events}、CPU {cpu}、"
            f"I/O 読み/書き {counts}・{sizes}（{row.io_source or '未計測'}）"
        )
    if not lines:
        return ""
    return (
        f"\nagents_serverの負荷が注意線を超えた（世代 {sample.generation}、起動 {sample.process}）。\n"
        + "\n".join(lines)
        + "\n点検の材料とし、これだけで作業や公開を止めないでください。\n"
    )


def _service_io_pair(read: int | None, written: int | None, unit: str) -> str:
    return "/".join("未計測" if value is None else f"{value}{unit}" for value in (read, written))
