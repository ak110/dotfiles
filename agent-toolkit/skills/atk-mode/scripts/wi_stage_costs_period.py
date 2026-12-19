"""統合の有無に依存しない、応答時刻で区切ったAPI換算額。  pyfltr: allow-comment"""

from __future__ import annotations

import collections
import contextlib
import datetime
import json
import pathlib
import sqlite3
from typing import Any

from agent_toolkit._common import display_time, model_pricing
from wi_stage_costs_lane_run import LaneRun, RunCosts, integrated_wis, method_costs, method_shares, method_table
from wi_stage_costs_records import (
    _LANE_ROLE,
    _LANE_RUN_ROLE,
    _cached,
    _children,
    _parse_time,
    _RecordSources,
    _Session,
    _Usage,
    load_table_records,
)
from wi_stage_costs_use import USES

WEEKLY_TARGET = 900
"""1週間に処理し続ける採用の目標（マージ用を含む）。週の枠で続けられる1件あたりの費用の分母。

2026年のW44〜W51に投入されたAWIの最多が週889件（W50）、落ち着いていたW44〜W47が351〜429件だったことから決めた。
混んだ時にさばく速さの目標（`process_loop_status.TARGET_REGULAR_3H`）とは別の値である。
pyfltr: allow-comment
"""

FIRST_TURN = "起動した最初のturn"
"""オーケストレーターの会話の最初のturn。前任の作業を読み直す、交代の立ち上げの費用を示す。  pyfltr: allow-comment"""


def _wake_of(usage: _Usage, at: datetime.datetime) -> tuple[int, str]:
    """応答が属するturnの番号と、そのturnを始めた契機。  pyfltr: allow-comment"""
    number = max((n for n, turn in enumerate(usage.turns) if turn.started_at and turn.started_at <= at), default=0)
    if number == 0:
        return 0, FIRST_TURN
    return number, usage.turns[number].wake or "その他"


def _wake_costs(rows: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """契機ごとのturn数・応答数・消費（費用の大きい順）。`mean_context_tokens`は1応答の文脈の平均。  pyfltr: allow-comment"""
    ordered = sorted(rows.items(), key=lambda item: -item[1]["known_usd"])
    return {
        kind: {
            "turns": len(row["turns"]),
            "responses": row["responses"],
            "known_usd": row["known_usd"],
            "mean_context_tokens": row["context"] / row["responses"],
            "tokens": dict(row["tokens"]),
        }
        for kind, row in ordered
    }


def period_price(
    sessions: dict[str, _Session],
    homes: _RecordSources,
    cache: dict[str, _Usage],
    period: tuple[datetime.datetime, datetime.datetime],
    orchestrators: set[str],
    supervisor_ids: set[str],
    processed: list[dict[str, Any]],
    unassigned: set[str],
    lane_runs: list[LaneRun],
    merge_shares: dict[str, float],
    pruned: bool,
    has_wi_data: bool,
) -> dict[str, Any]:
    since, until = period
    children = _children(sessions)
    lanes = {sid for sid, item in sessions.items() if item.role == _LANE_ROLE}
    runs = RunCosts(lane_runs, since, until)
    launchers = {item.launcher for item in sessions.values() if item.role in (_LANE_ROLE, _LANE_RUN_ROLE)} - {None}
    roots = orchestrators | {sid for sid in launchers if sid and sid not in supervisor_ids and sid not in lanes}
    pending = [*sorted(lanes | roots), *runs.sessions()]
    for supervisor in supervisor_ids:
        pending.extend(item.session_id for item in children.get(supervisor, []))
    visited: set[str] = set()
    counted: set[tuple[Any, ...]] = set()
    incomplete: dict[tuple[Any, ...], str] = {}
    missing: set[str] = set()
    by_model: dict[str, dict[str, float]] = collections.defaultdict(lambda: collections.defaultdict(int))
    roles: dict[str, float] = collections.defaultdict(float)
    methods: dict[str, float] = collections.defaultdict(float)
    by_use: dict[str, dict[str, float]] = {use: collections.defaultdict(float) for use in USES}
    conversations = {}
    wakes: dict[str, dict[str, Any]] = collections.defaultdict(
        lambda: {"turns": set(), "responses": 0, "known_usd": 0.0, "context": 0, "tokens": collections.defaultdict(int)}
    )
    targets: dict[str, datetime.datetime | None] = {}
    while pending:
        sid = pending.pop()
        if sid in visited:
            continue
        visited.add(sid)
        item = sessions.get(sid)
        started = runs.started_at(sid) if sid in runs else item.created_at if item else None
        if started and started >= until:
            continue
        pending.extend(child.session_id for child in children.get(sid, []))
        targets[sid] = started
    load_table_records(homes, cache, set(targets))
    for sid, started in targets.items():
        item = sessions.get(sid)
        in_run = sid in runs
        usage = _cached(cache, sid, homes)
        role = "オーケストレーター" if sid in roots else (item.role if item else None) or "不明"
        shares = method_shares(sid, sessions, merge_shares, runs)
        if not usage.responses and (started is None or started >= since):
            missing.add(sid)
        context = responses = 0
        for response, nested, uses in usage.responses:
            at, identity, tokens = response.moment, response.identity, response.tokens
            if at is None:
                missing.add(sid)
                continue
            if not since <= at < until:
                continue
            key = identity if identity[0] == "response" else (sid, *identity)
            if key in counted:
                continue
            if response.usd is None and not any(tokens.values()):
                incomplete[key] = sid
                continue
            counted.add(key)
            read = sum(tokens[k] for k in model_pricing.TOKEN_COMPONENTS[:3])
            if not nested:
                context += read
                responses += 1
            if sid in orchestrators:
                number, kind = _wake_of(usage, at)
                wake = wakes[kind]
                wake["turns"].add((sid, number))
                wake["responses"] += 1
                wake["context"] += read
                wake["known_usd"] += response.usd or 0.0
                for component, amount in tokens.items():
                    wake["tokens"][component] += amount
            group = by_model[response.model or "不明"]
            for component, amount in tokens.items():
                group[component] += amount
            group["responses"] += 1
            group["write_5m"] += response.short_write
            group["write_1h_or_default"] += tokens["cache_creation_input_tokens"] - response.short_write
            if response.usd is None:
                missing.add(sid)
                group["unpriced"] += 1
            else:
                group["known_usd"] += response.usd
                if in_run:
                    role = runs.role_at(sid, at)
                    runs.add(sid, role, response.usd)
                roles[role] += response.usd
                for use, part in uses.items():
                    by_use[use][usage.runtime or "不明"] += part
                for method, part in shares.items():
                    methods[method] += response.usd * part
        if sid in lanes:
            positions: dict[str, list[dict[str, Any]]] = {"auto": [], "manual": [], "unknown": []}
            for event in usage.compactions:
                moment = _parse_time(event.get("timestamp"))
                if moment and since <= moment < until:
                    trigger = event.get("trigger")
                    positions[trigger if trigger in ("manual", "auto") else "unknown"].append(event)
            if responses or any(positions.values()):
                conversations[sid] = {
                    "mean_context_tokens": context / responses if responses else None,
                    "responses": responses,
                    "compactions": {key: len(value) for key, value in positions.items()},
                    "positions": positions,
                }
    unmeasured = incomplete.keys() - counted
    missing.update(incomplete[key] for key in unmeasured)
    adopted = {wi["name"] for wi in processed if wi["state"] == "adopted" and since <= wi["at"] < until}
    accepted = adopted - unassigned
    uncertain = adopted & unassigned
    known = sum(roles.values())
    complete = bool(counted) and not missing and not pruned
    return {
        "scope": "開始以上終了未満の全レーン・起動元・配下の応答（未統合・却下・再試行も含む）。同期間の割当済みAWIの採用。",
        "pricing": model_pricing.PRICE_TABLE_ID,
        "adopted": len(accepted) if has_wi_data else None,
        "unassigned_adoptions": sorted(uncertain),
        "adopted_wis": sorted(accepted),
        "pruned": pruned,
        "responses": len(counted) + len(unmeasured),
        "unmeasured_responses": len(unmeasured),
        "known_usd": known,
        "total_usd": known if complete else None,
        "usd_per_adopted": known / len(accepted) if accepted and complete and not uncertain else None,
        "missing_sessions": sorted(missing),
        "by_model": by_model,
        "known_usd_by_role": roles,
        "known_usd_by_use": by_use,
        "methods": method_costs(methods, processed, adopted, integrated_wis(lane_runs), has_wi_data, WEEKLY_TARGET),
        "lane_runs": runs.report(),
        "orchestrator_wakes": _wake_costs(wakes),
        "lane_conversations": conversations,
    }


def _quota_rows(api_cost: dict[str, Any], weekly_used: dict[str, float]) -> list[str]:
    """週枠ごとに、目標の件数を1週間続けられる1件あたりの費用と、期間の実績を並べる。  pyfltr: allow-comment

    枠の大きさは期間の費用と消費から求めるため、契約を変えた後も値を直さずに使える。
    """
    spent: dict[str, float] = collections.defaultdict(float)
    for model, stats in api_cost["by_model"].items():
        bucket = _quota_bucket_for_model(str(model))
        if bucket:
            spent[bucket] += stats.get("known_usd", 0.0)
    adopted = _all_adopted(api_cost)
    used_by_bucket = {bucket: weekly_used.get(bucket, 0.0) for bucket in spent}
    limits = {
        bucket: usd / used_by_bucket[bucket] * 100 / WEEKLY_TARGET for bucket, usd in spent.items() if used_by_bucket[bucket]
    }

    def row(name: str, used: str, usd: float, limit: float | None) -> str:
        actual = usd / adopted if adopted else None
        cells = [
            used,
            f"{usd:.2f}",
            "不明" if limit is None else f"{limit:.2f}",
            "不明" if actual is None else f"{actual:.2f}",
            f"{actual / limit:.1f}倍" if actual is not None and limit else "不明",
        ]
        return f"| {name} | {' | '.join(cells)} |"

    rows = [
        row(bucket, f"{used_by_bucket[bucket]:.1f}%" if used_by_bucket[bucket] else "不明", usd, limits.get(bucket))
        for bucket, usd in sorted(spent.items(), key=lambda item: -item[1])
    ]
    return [*rows, row("合計", "", sum(spent.values()), sum(limits.values()) or None)]


def _all_adopted(api_cost: dict[str, Any]) -> int | None:
    """期間内の全ての採用。代表へまとめた分など、レーンを1つに決められない採用も費用の成果に数える。  pyfltr: allow-comment"""
    return None if api_cost["adopted"] is None else api_cost["adopted"] + len(api_cost["unassigned_adoptions"])


def cost_table(
    api_cost: dict[str, Any], weekly_used: dict[str, float], since: datetime.datetime, until: datetime.datetime
) -> str:
    """週枠別・進め方別・役割別・使い道別・契機別の費用を、費用の大きい順の表にする。  pyfltr: allow-comment

    JSONの全体は数百KBになり、一部の値だけを読んで他の役割の費用を見落とせるため、全役割を1画面に収める。
    """
    known = api_cost["known_usd"]
    adopted = _all_adopted(api_cost)

    def share(value: float) -> str:
        return f"{value / known:.1%}" if known else "不明"

    def per_adopted(value: float) -> str:
        return f"{value / adopted:.2f}" if adopted else "不明"

    lines = [
        f"期間: {display_time.format_display_time(since.timestamp())}〜{display_time.format_display_time(until.timestamp())}",
        f"合計（API換算）: {known:.2f}ドル、採用: {'不明' if adopted is None else adopted}件",
    ]
    if not api_cost["known_usd_by_role"]:
        lines.append("このホストに、期間内のprocess-loopの記録がない。process-loopを動かしているホストで実行する")
    if api_cost["missing_sessions"] or api_cost["pruned"]:
        pruned = "、保持期間を過ぎたオーケストレーターの世代を含まない" if api_cost["pruned"] else ""
        lines.append(f"欠測: 費用を読めない会話{len(api_cost['missing_sessions'])}件{pruned}。合計と割合は読めた分だけを示す")
    lines += [
        "",
        f"| 週枠 | 期間の消費 | ドル | 週{WEEKLY_TARGET}件を続けられる1件あたりドル | 採用1件あたりドル | 実績÷続けられる額 |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
        *_quota_rows(api_cost, weekly_used),
    ]
    lines += ["", *method_table(api_cost["methods"], known, WEEKLY_TARGET)]
    lines += ["", "| 役割 | ドル | 割合 | 採用1件あたりドル |", "| --- | ---: | ---: | ---: |"]
    for role, usd in sorted(api_cost["known_usd_by_role"].items(), key=lambda item: -item[1]):
        lines.append(f"| {role} | {usd:.2f} | {share(usd)} | {per_adopted(usd)} |")
    by_use = api_cost["known_usd_by_use"]
    engines = sorted({engine for row in by_use.values() for engine in row})
    lines += ["", f"| {' | '.join(['使い道', 'ドル', '割合', *engines])} |", f"| --- |{' ---: |' * (2 + len(engines))}"]
    for use, row in sorted(by_use.items(), key=lambda item: -sum(item[1].values())):
        usd = sum(row.values())
        cells = [f"{usd:.2f}", share(usd), *(f"{row.get(engine, 0.0):.2f}" for engine in engines)]
        lines.append(f"| {use} | {' | '.join(cells)} |")
    lines += [
        "",
        "| オーケストレーターを起こした契機 | turn | 応答 | 1応答の平均文脈 | ドル | 割合 |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for kind, row in api_cost["orchestrator_wakes"].items():
        usd, context = row["known_usd"], row["mean_context_tokens"]
        lines.append(f"| {kind} | {row['turns']} | {row['responses']} | {context:,.0f} | {usd:.2f} | {share(usd)} |")
    return "\n".join(lines)


def _quota_bucket_for_window(window: dict[str, Any]) -> str | None:
    engine = window.get("engine")
    window_id = str(window.get("window_id") or "")
    scope = window.get("scope")
    duration = window.get("duration_seconds")
    if engine == "claude":
        if scope == "all" and window_id in ("weekly_all", "seven_day"):
            return "claude"
        return None
    if engine == "codex":
        if scope == "all" and (window_id == "codex:primary" or (isinstance(duration, int | float) and duration >= 6 * 86400)):
            return "codex"
        return None
    if engine == "agy":
        if window_id == "gemini-weekly":
            return "agy:gemini"
        if window_id == "3p-weekly":
            return "agy:3p"
        return None
    return None


def _quota_bucket_for_model(model: str) -> str | None:
    lowered = model.lower()
    if any(token in lowered for token in ("claude", "opus", "sonnet", "haiku", "fable")):
        if lowered.endswith(("-low", "-medium", "-high")):
            return "agy:3p"
        return "claude"
    if any(token in lowered for token in ("gpt", "codex", "astra", "sol", "luna", "terra", "o1", "o3", "o4")):
        return "codex"
    if "gemini" in lowered or "neon" in lowered or "hydrogen" in lowered:
        return "agy:gemini"
    return None


def weekly_quota_percent_used(
    state_dir: pathlib.Path | None,
    since: datetime.datetime,
    until: datetime.datetime,
    warnings: list[str],
) -> dict[str, float]:
    """`usage-observations.sqlite3`から期間内の週枠消費量（%）をバケット別に集計する。

    同じアカウントの同じ枠を別の識別子で読んだ値は、重ねて数えないよう大きい方を使う。
    リセット時刻が変わらない間の値の低下は読み取りの揺れとして扱い、消費に数えない。
    pyfltr: allow-comment
    """
    if state_dir is None:
        return {}
    db_path = state_dir / "usage-observations.sqlite3"
    if not db_path.exists():
        return {}
    series: dict[tuple[str, str, str], list[tuple[float | None, float]]] = collections.defaultdict(list)
    try:
        with contextlib.closing(sqlite3.connect(db_path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            oldest = db.execute("SELECT MIN(stamp) FROM history").fetchone()[0]
            if oldest is None or oldest > since.timestamp():
                warnings.append(
                    "週枠の観測履歴が集計期間の開始まで残っていないため、期間の消費量と週枠に基づく効率は不明です。"
                    "観測履歴が残っている期間に絞って再集計してください。"
                )
                return {}
            rows = db.execute(
                "SELECT identity, payload FROM history WHERE stamp >= ? AND stamp <= ? ORDER BY stamp ASC, seq ASC",
                (since.timestamp(), until.timestamp()),
            ).fetchall()
    except sqlite3.Error, OSError:
        return {}
    for identity, raw in rows:
        try:
            payload = json.loads(raw)
        except ValueError:
            continue
        window = payload.get("window") if isinstance(payload, dict) else None
        if not isinstance(window, dict):
            continue
        bucket = _quota_bucket_for_window(window)
        used = window.get("used_percent")
        if bucket is None or isinstance(used, bool) or not isinstance(used, int | float):
            continue
        resets_at = window.get("resets_at")
        reset_val = float(resets_at) if isinstance(resets_at, int | float) and not isinstance(resets_at, bool) else None
        series[(bucket, str(window.get("account")), str(identity))].append((reset_val, float(used)))
    by_account: dict[tuple[str, str], float] = {}
    for (bucket, account, _identity), points in series.items():
        if len(points) < 2:
            continue
        consumed = 0.0
        prev_reset, peak = points[0]
        for reset_val, used in points[1:]:
            renewed = reset_val - prev_reset > 3600.0 if reset_val is not None and prev_reset is not None else used < peak
            if renewed:
                # 週枠がリセットされた後は新しい枠の0%からの消費として加算する。  pyfltr: allow-comment
                consumed += max(0.0, used)
                peak = used
            else:
                consumed += max(0.0, used - peak)
                peak = max(peak, used)
            prev_reset = reset_val
        by_account[(bucket, account)] = max(by_account.get((bucket, account), 0.0), consumed)
    totals: dict[str, float] = collections.defaultdict(float)
    for (bucket, _account), consumed in by_account.items():
        totals[bucket] += consumed
    return {bucket: round(consumed, 3) for bucket, consumed in totals.items()}


def quota_efficiency(
    state_dir: pathlib.Path | None,
    since: datetime.datetime,
    until: datetime.datetime,
    api_cost: dict[str, Any],
    integration_ready_count: int,
    warnings: list[str],
) -> dict[str, Any]:
    """モデル別の週枠1%あたり採用件数、3時間あたり採用件数、統合準備1回あたりWI数を集計する。  pyfltr: allow-comment"""
    adopted = api_cost.get("adopted")
    period_3h = (until - since).total_seconds() / 10800.0
    adopted_per_3h = round(adopted / period_3h, 3) if isinstance(adopted, int) and period_3h > 0 else None
    wis_per_integration_ready = (
        round(adopted / integration_ready_count, 3) if isinstance(adopted, int) and integration_ready_count > 0 else None
    )
    weekly_used = weekly_quota_percent_used(state_dir, since, until, warnings)
    by_model_raw = api_cost.get("by_model") or {}
    total_responses = sum(int(stats.get("responses", 0)) for stats in by_model_raw.values())
    bucket_responses: dict[str, int] = collections.defaultdict(int)
    for model, stats in by_model_raw.items():
        bucket = _quota_bucket_for_model(str(model))
        if bucket:
            bucket_responses[bucket] += int(stats.get("responses", 0))
    by_model: dict[str, dict[str, Any]] = {}
    for model, stats in sorted(by_model_raw.items()):
        responses = int(stats.get("responses", 0))
        bucket = _quota_bucket_for_model(str(model))
        response_share = (responses / total_responses) if total_responses > 0 else 0.0
        bucket_used = weekly_used.get(bucket) if bucket else None
        estimated_pct: float | None = None
        if bucket and bucket_used is not None and bucket_responses[bucket] > 0:
            estimated_pct = round(bucket_used * (responses / bucket_responses[bucket]), 3)
        adopted_per_pct: float | None = None
        if isinstance(adopted, int) and estimated_pct is not None and estimated_pct > 0 and total_responses > 0:
            adopted_per_pct = round((adopted * response_share) / estimated_pct, 3)
        by_model[str(model)] = {
            "quota_bucket": bucket,
            "responses": responses,
            "response_share": round(response_share, 4),
            "estimated_weekly_percent_used": estimated_pct,
            "adopted_per_weekly_percent": adopted_per_pct,
        }
    return {
        "adopted": adopted,
        "adopted_per_3h": adopted_per_3h,
        "integration_ready_count": integration_ready_count,
        "wis_per_integration_ready": wis_per_integration_ready,
        "weekly_quota_percent_used": weekly_used,
        "by_model": by_model,
    }
