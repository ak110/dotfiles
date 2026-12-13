"""統合の有無に依存しない、応答時刻で区切ったAPI換算額。  pyfltr: allow-comment"""

from __future__ import annotations

import collections
import datetime
import pathlib
from typing import Any

from agent_toolkit._common import model_pricing
from wi_stage_costs_records import _LANE_ROLE, _cached, _children, _parse_time, _Session, _Usage


def period_price(
    sessions: dict[str, _Session],
    homes: dict[str, pathlib.Path | None],
    cache: dict[str, _Usage],
    period: tuple[datetime.datetime, datetime.datetime],
    orchestrators: set[str],
    supervisor_ids: set[str],
    processed: list[dict[str, Any]],
    unassigned: set[str],
    pruned: bool,
    has_wi_data: bool,
) -> dict[str, Any]:
    since, until = period
    children = _children(sessions)
    lanes = {sid for sid, item in sessions.items() if item.role == _LANE_ROLE}
    launchers = {sessions[sid].launcher for sid in lanes} - {None}
    roots = orchestrators | {sid for sid in launchers if sid and sid not in supervisor_ids and sid not in lanes}
    pending = sorted(lanes | roots)
    for supervisor in supervisor_ids:
        pending.extend(item.session_id for item in children.get(supervisor, []))
    visited: set[str] = set()
    counted: set[tuple[Any, ...]] = set()
    incomplete: dict[tuple[Any, ...], str] = {}
    missing: set[str] = set()
    by_model: dict[str, dict[str, float]] = collections.defaultdict(lambda: collections.defaultdict(int))
    roles: dict[str, float] = collections.defaultdict(float)
    conversations = {}
    while pending:
        sid = pending.pop()
        if sid in visited:
            continue
        visited.add(sid)
        item = sessions.get(sid)
        if item and item.created_at and item.created_at >= until:
            continue
        pending.extend(child.session_id for child in children.get(sid, []))
        usage = _cached(cache, sid, homes)
        role = "オーケストレーター" if sid in roots else (item.role if item else None) or "不明"
        if not usage.responses and (not item or not item.created_at or item.created_at >= since):
            missing.add(sid)
        context = responses = 0
        for response, nested in usage.responses:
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
            if not nested:
                context += sum(tokens[k] for k in model_pricing.TOKEN_COMPONENTS[:3])
                responses += 1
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
                roles[role] += response.usd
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
        "lane_conversations": conversations,
    }
