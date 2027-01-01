import datetime
import math
import sqlite3
from collections.abc import Callable
from typing import Any, Literal, NamedTuple

from agent_toolkit._atk import claude_connection, config_resolution, config_stage_models
from agent_toolkit._atk.loop.supervisor_records import Operations, State
from agent_toolkit._common import payg_budget, payg_spending, usage_permissions
from agent_toolkit._common.diagnostic_redaction import redact_secrets

NOTICE = "オーケストレーターはClaudeの週予算で停止中、承認の質問に「許可する」と答えると再開する"
SHARED_NOTICE = "オーケストレーターはClaudeの週予算で停止中、設定画面でアカウントの週予算を上げると再開する"


class Change(NamedTuple):
    amount: int
    until: str
    limit: float
    used: float
    shared: bool


def proposal() -> Change | Literal["unknown"] | None:
    configured = claude_connection.payg_configured()
    if configured is None:
        return "unknown"
    if not configured:
        return None
    kinds, reason = config_resolution.allocation_with_reason("claude")
    if "payg" not in kinds:
        return "unknown" if reason == usage_permissions.Reason.PERMISSION_UNKNOWN else None
    candidates, _ = config_resolution.stage_model_candidates("orchestrate")
    estimates = []
    for raw in candidates.split(","):
        engine, model, _ = config_stage_models.parse_stage_model(raw)
        if engine == "claude" and (price := payg_spending.default().estimate_usd(engine, model, "orchestrate")) is not None:
            estimates.append(price)
    if not estimates:
        return None
    status = config_resolution.payg_budget_status("claude", reservations_when_spent=True)
    if (
        status.reason
        or status.stale_hosts
        or status.missing_hosts
        or status.shared_unresolved
        or status.requires_shared_authority
        and not status.wallet_protocol
    ):
        return "unknown"
    if not (budget := status.budget_usd) or status.unlimited:
        return None
    needed = status.used_usd + status.reserved_usd + status.margin_usd + min(estimates)
    if status.allowed and round(needed, 6) <= budget:
        return None
    until = status.week_start + datetime.timedelta(days=7)
    amount = max(math.ceil(needed), math.floor(budget) + 1)
    peers = [setting for host, setting in status.budget_settings if host] or [str(budget)] * len(status.shared_hosts)
    shared = any(limit is not None and limit < amount for limit in map(payg_budget.parse_budget, peers))
    return Change(amount, until.isoformat(), budget, status.used_usd + status.reserved_usd, shared)


def reconcile(state: State, ops: Operations, save: Callable[[], None], now: float, *, waiting: bool) -> None:
    wait = state.budget_wait
    if waiting:
        try:
            change = proposal()
        except (OSError, ValueError, sqlite3.Error) as error:
            print(
                f"WARNING process-loop: Claudeの週予算を確認できない。次の点検で再試行する: {redact_secrets(str(error))}",
                flush=True,
            )
            return
        if change == "unknown":
            return
        if change is not None and wait is not None:
            outdated = (
                bool(wait.get("replacing") or wait.get("applied"))
                or change.until != wait["until"]
                or change.shared != wait.get("shared", False)
                # ほかの端末の使用でも要る額は増えるため、知らせだけの質問は、上限が変わっても足りない時に限って出し直す。
                # pyfltr: allow-comment(判断の理由)
                or (change.limit != wait["limit"] if change.shared else change.amount > wait["amount"])
            )
            if not outdated and "uwi" in wait and not change.shared:

                def mark(current: dict[str, Any] = wait) -> None:
                    # 設定の直後に落ちても、1回の許可を2回使わない。 pyfltr: allow-comment(判断の理由)
                    current["applied"] = True
                    save()

                try:
                    applied = ops.apply_budget(wait, mark)
                except (Exception, SystemExit) as error:  # noqa: BLE001
                    if wait.pop("applied", None):
                        save()
                    print(
                        "WARNING process-loop: "
                        f"承認された週予算を設定できない。次の点検で再試行する: {redact_secrets(str(error))}",
                        flush=True,
                    )
                    return
                if applied == "applied":
                    # 待つ記録は、次の点検が止めた接続を戻して再開するまで残す。 pyfltr: allow-comment(判断の理由)
                    print(
                        f"{wait['uwi']}の承認に従い、Claudeの週予算を{wait['amount']}USDに設定した",
                        flush=True,
                    )
                    return
                if wait.pop("applied", None) or wait.get("declined", False) != (applied == "declined"):
                    wait["declined"] = applied == "declined"
                    save()
                outdated = applied == "outdated"
            if outdated:
                # 閉じる前に印を保存し、途中で落ちても次の点検が差し替えを終える。閉じてから新しい依頼を保存し、2件を同時に開かない。
                # pyfltr: allow-comment(判断の理由)
                wait["replacing"] = True
                save()
                try:
                    if not ops.close_failure(str(wait["proposal"]), wait.get("uwi")):
                        del wait["replacing"]
                        save()
                        return
                except (Exception, SystemExit) as error:  # noqa: BLE001
                    print(
                        "WARNING process-loop: "
                        f"週予算の古い質問を終了できない。次の点検で再試行する: {redact_secrets(str(error))}",
                        flush=True,
                    )
                    return
                wait = None
        if change is not None:
            # 一番小さい上限で判定するため、ほかの端末の上限が足りない時は、許可しても再開しない。 pyfltr: allow-comment(判断の理由)
            notice = SHARED_NOTICE if change.shared else NOTICE
            if wait is None:
                print(notice, flush=True)
                wait = state.budget_wait = {
                    "proposal": f"{state.supervisor_id}/weekly-budget-{int(now * 1000)}",
                    **change._asdict(),
                }
                save()
            if "uwi" not in wait:
                try:
                    wait["uwi"] = ops.open_failure(
                        str(wait["proposal"]), notice, context={"weekly_budget": change._asdict() | wait}
                    )
                except (Exception, SystemExit) as error:  # noqa: BLE001
                    print(
                        f"WARNING process-loop: 週予算の質問を保存できない。次の点検で再試行する: {redact_secrets(str(error))}",
                        flush=True,
                    )
                    return
                save()
            return
    if wait is not None:
        state.recovered_failures[wait["proposal"]] = wait.get("uwi")
        state.budget_wait = None
        save()
