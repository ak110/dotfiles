import dataclasses
import datetime
import math
import sqlite3
from collections.abc import Callable

from agent_toolkit._atk import claude_connection, config_resolution, config_stage_models
from agent_toolkit._atk.loop.supervisor_records import Operations, State
from agent_toolkit._common import payg_spending
from agent_toolkit._common.diagnostic_redaction import redact_secrets

NOTICE = "オーケストレーターはClaudeの週予算で停止中、設定で解除できる"


def proposal() -> tuple[int, str] | None:
    if not claude_connection.payg_configured():
        return None
    if "payg" not in config_resolution.allocation_kinds("claude"):
        return None
    # 予算を使い果たした時の状態は仮計上を含まないため、仮計上を必ず足して必要額を求める。 pyfltr: allow-comment(判断の理由)
    status = config_resolution.payg_budget_status("claude", include_reservations=False)
    if (
        not (budget := status.budget_usd)
        or status.unlimited
        or status.reason
        or status.stale_hosts
        or status.missing_hosts
        or status.shared_unresolved
        or status.requires_shared_authority
        and not status.wallet_protocol
    ):
        return None
    status = payg_spending.default().with_reservations(dataclasses.replace(status, allowed=True))
    candidates, _ = config_resolution.stage_model_candidates("orchestrate")
    estimates = []
    for raw in candidates.split(","):
        engine, model, _ = config_stage_models.parse_stage_model(raw)
        if engine == "claude" and (price := payg_spending.default().estimate_usd(engine, model, "orchestrate")) is not None:
            estimates.append(price)
    if not estimates:
        return None
    needed = status.used_usd + status.reserved_usd + status.margin_usd + min(estimates)
    if status.allowed and round(needed, 6) <= budget:
        return None
    until = status.week_start + datetime.timedelta(days=7)
    return max(math.ceil(needed), math.floor(budget) + 1), until.isoformat()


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
        if change is not None:
            if wait is not None and (wait.get("replacing") or change[0] > wait["amount"] or change[1] != wait["until"]):
                # 閉じる前に印を保存し、途中で落ちても次の点検が差し替えを終える。閉じてから新しい依頼を保存し、2件を同時に開かない。
                # pyfltr: allow-comment(判断の理由)
                wait["replacing"] = True
                save()
                try:
                    closed = ops.close_failure(str(wait["proposal"]), wait.get("uwi"))
                    # 断ったユーザーへ聞き直さない。依頼の額を設定した後に足りなくなった時は、再開を望んでいるので聞き直す。
                    # pyfltr: allow-comment(判断の理由)
                    if (
                        not closed
                        and (config_resolution.payg_budget_status("claude", include_reservations=False).budget_usd or 0)
                        < wait["amount"]
                    ):
                        del wait["replacing"]
                        save()
                        return
                except (Exception, SystemExit) as error:  # noqa: BLE001
                    print(
                        "WARNING process-loop: "
                        f"週予算の古い承認依頼を終了できない。次の点検で再試行する: {redact_secrets(str(error))}",
                        flush=True,
                    )
                    return
                wait = None
            if wait is None:
                print(NOTICE, flush=True)
                amount, until = change
                wait = state.budget_wait = {
                    "proposal": f"{state.supervisor_id}/weekly-budget-{int(now * 1000)}",
                    "amount": amount,
                    "until": until,
                }
                save()
            if "uwi" not in wait:
                try:
                    wait["uwi"] = ops.open_failure(str(wait["proposal"]), NOTICE, context={"weekly_budget": wait})
                except (Exception, SystemExit) as error:  # noqa: BLE001
                    print(
                        "WARNING process-loop: "
                        f"週予算の承認依頼を保存できない。次の点検で再試行する: {redact_secrets(str(error))}",
                        flush=True,
                    )
                    return
                save()
            return
    if wait is not None:
        state.recovered_failures[wait["proposal"]] = wait.get("uwi")
        state.budget_wait = None
        save()
