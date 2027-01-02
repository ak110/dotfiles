"""取り込みの有無に依存しない、応答時刻で区切ったAPI換算額。 pyfltr: allow-comment(判断の理由)"""

from __future__ import annotations

import collections
import contextlib
import datetime
import json
import pathlib
import re
import sqlite3
from typing import Any

from agent_toolkit._common import display_time, effort, model_pricing, usage_consumption, usage_observation
from wi_stage_costs_daily import kind_shares, purpose
from wi_stage_costs_index import load_records
from wi_stage_costs_methods import method_costs, method_shares, method_table
from wi_stage_costs_records import (
    _LANE_ROLE,
    _cached,
    _children,
    _RecordSources,
    _Session,
    _Usage,
)
from wi_stage_costs_use import BASE, DOCUMENT, TOOL, USES, split_use

WEEKLY_TARGET = 900
"""1週間に処理し続ける採用の目標（マージ用を含む）。週の枠で続けられる1件あたりの費用の分母。

2026年のW44〜W51に投入されたAWIの最多が週889件（W50）、落ち着いていたW44〜W47が351〜429件だったことから決めた。
pyfltr: allow-comment(判断の理由)
"""

FIRST_TURN = "起動した最初のターン"
"""オーケストレーターの会話の最初のターン。前任の作業を読み直す、交代の立ち上げの費用を示す。
pyfltr: allow-comment(判断の理由)
"""


def _wake_of(usage: _Usage, at: datetime.datetime) -> tuple[int, str]:
    """応答が属するターンの番号と、そのターンを始めた契機。 pyfltr: allow-comment(判断の理由)"""
    number = max((n for n, turn in enumerate(usage.turns) if turn.started_at and turn.started_at <= at), default=0)
    if number == 0:
        return 0, FIRST_TURN
    return number, usage.turns[number].wake or "その他"


def _wake_costs(rows: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """契機ごとのターン数・応答数・消費（費用の大きい順）。`mean_context_tokens`は1応答のコンテキストの平均。
    pyfltr: allow-comment(判断の理由)
    """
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


def _top_lane(session_id: str, sessions: dict[str, _Session]) -> str | None:
    top: str | None = None
    seen: set[str] = set()
    item = sessions.get(session_id)
    while item is not None and item.session_id not in seen:
        seen.add(item.session_id)
        if item.role == _LANE_ROLE:
            top = item.session_id
        item = sessions.get(item.launcher) if item.launcher else None
    return top


def _outside(session_id: str, sessions: dict[str, _Session], anchors: set[str]) -> bool:
    """起動元をたどって、スーパーバイザーの配下でない会話（process-loopの外の対話など）に着くか。

    登録のない起動元に着けば外とする。起動元の記録がない登録に着いた時は、起点が分からないので外としない。
    pyfltr: allow-comment(判断の理由)
    """
    seen: set[str] = set()
    current: str | None = session_id
    while current is not None and current not in seen:
        if current in anchors:
            return False
        seen.add(current)
        item = sessions.get(current)
        if item is None:
            return True
        current = item.launcher
    return False


_NAMED_SHARE = 0.01
"""名前を示す費用の、合計に対する割合の下限。これより小さい仕事まで並べると、大きい費用が行に埋もれる。
pyfltr: allow-comment(判断の理由)
"""
_NAME_STEM = re.compile(r"[^\s_:/-]+")
_WITHOUT_ROLE = re.compile(r"(?:delegate|explore|shell|write): ")


def _without_role(spent: dict[tuple[str, str], float], total: float) -> dict[str, float]:
    """役割の文書を使わずに起動した担当の費用を、起動の種類と名前の先頭の語でまとめる。

    同じ仕事を分担する担当の名前は、先頭の語が同じで後ろだけが違うことが多い。 pyfltr: allow-comment(判断の理由)
    """
    groups: dict[tuple[str, str], dict[str, float]] = collections.defaultdict(dict)
    for (kind, label), usd in spent.items():
        stem = _NAME_STEM.match(label)
        groups[kind, stem[0] if stem else label][label] = usd
    rows: dict[str, float] = collections.defaultdict(float)
    for (kind, stem), labels in groups.items():
        usd = sum(labels.values())
        name = "その他" if not stem or usd < total * _NAMED_SHARE else next(iter(labels)) if len(labels) == 1 else f"{stem}…"
        rows[f"{kind}: {name}"] += usd
    return rows


def period_price(
    sessions: dict[str, _Session],
    homes: _RecordSources,
    cache: dict[str, _Usage],
    period: tuple[datetime.datetime, datetime.datetime],
    orchestrators: set[str],
    supervisor_ids: set[str],
    processed: list[dict[str, Any]],
    unassigned: dict[str, str],
    merge_shares: dict[str, float],
    pruned: bool,
    has_wi_data: bool,
    surplus: dict[str, float],
    *,
    registration_gap: bool = False,
) -> dict[str, Any]:
    since, until = period
    children = _children(sessions)
    lanes = {sid for sid, item in sessions.items() if item.role == _LANE_ROLE}
    anchors = orchestrators | supervisor_ids
    launchers = {item.launcher for item in sessions.values() if item.role == _LANE_ROLE} - {None}
    roots = orchestrators | {
        sid
        for sid in launchers
        if sid and sid not in supervisor_ids and sid not in lanes and not _outside(sid, sessions, anchors)
    }
    outside_roots = {sid for sid in launchers if sid and sid not in supervisor_ids and sid not in lanes} - roots
    pending = sorted(lanes | roots | outside_roots)
    for supervisor in supervisor_ids:
        pending.extend(item.session_id for item in children.get(supervisor, []))
    visited: set[str] = set()
    counted: set[tuple[Any, ...]] = set()
    incomplete: dict[tuple[Any, ...], str] = {}
    missing: set[str] = set()
    by_model: dict[str, dict[str, float]] = collections.defaultdict(lambda: collections.defaultdict(int))
    roles: dict[str, float] = collections.defaultdict(float)
    without_role: dict[tuple[str, str], float] = collections.defaultdict(float)
    methods: dict[str, float] = collections.defaultdict(float)
    by_cell: dict[tuple[str, str, str], list[float]] = collections.defaultdict(lambda: [0.0, 0.0])
    by_use: dict[str, dict[str, float]] = {use: collections.defaultdict(float) for use in USES}
    by_document: dict[str, float] = collections.defaultdict(float)
    read_items: dict[str, list[Any]] = {}
    conversations = {}
    wakes: dict[str, dict[str, Any]] = collections.defaultdict(
        lambda: {"turns": set(), "responses": 0, "known_usd": 0.0, "context": 0, "tokens": collections.defaultdict(int)}
    )
    targets: dict[str, datetime.datetime | None] = {}
    later: set[str] = set()
    outside_usd = 0.0
    outside_counted: set[tuple[Any, ...]] = set()
    outside_sessions: set[str] = set()
    while pending:
        sid = pending.pop()
        if sid in visited:
            continue
        visited.add(sid)
        item = sessions.get(sid)
        started = item.created_at if item else None
        if started and started >= until:
            later.add(sid)
            continue
        pending.extend(child.session_id for child in children.get(sid, []))
        targets[sid] = started
    pending = list(later)
    while pending:
        found = {child.session_id for child in children.get(pending.pop(), [])} - visited - later
        later |= found
        pending.extend(found)
    load_records(homes, cache, set(targets), name="others", retained=later)
    for sid, started in targets.items():
        item = sessions.get(sid)
        usage = _cached(cache, sid, homes)
        if _outside(sid, sessions, anchors):
            for response, _nested, _uses, _reads in usage.responses:
                at, identity = response.moment, response.identity
                key = identity if identity[0] == "response" else (sid, *identity)
                if at is not None and since <= at < until and key not in outside_counted and response.usd is not None:
                    outside_counted.add(key)
                    outside_usd += response.usd
                    outside_sessions.add(sid)
            continue
        role = "オーケストレーター" if sid in roots else item.role if item else None
        top = _top_lane(sid, sessions)
        shares = method_shares(top, merge_shares)
        kinds = kind_shares(top, surplus)
        models_seen: set[str] = set()
        if not usage.responses and not usage.zero_cost_responses and (started is None or started >= since):
            missing.add(sid)
        context = responses = 0
        for response, nested, uses, reads in usage.responses:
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
                name = role or "不明"
                if role is None and item is not None and item.launch_kind is not None:
                    without_role[item.launch_kind, item.label] += response.usd
                    name = purpose(item.launch_kind, item.label)
                else:
                    roles[name] += response.usd
                model = response.model or "不明"
                for kind, part in kinds.items():
                    cell = by_cell[name, model, kind]
                    cell[0] += response.usd * part
                    cell[1] += 0.0 if model in models_seen else part
                models_seen.add(model)
                for use, part in uses.items():
                    use_kind, item_name = split_use(use)
                    by_use[use_kind][usage.runtime or "不明"] += part
                    if item_name is not None:
                        if use_kind == DOCUMENT:
                            by_document[item_name] += part
                        if use_kind in {TOOL, BASE, DOCUMENT}:
                            entry = read_items.get(item_name)
                            if entry is None:
                                read_items[item_name] = [part, 0, 0, 0]
                            else:
                                entry[0] += part
                for use, (cnt, total_c, max_c) in reads.items():
                    use_kind, item_name = split_use(use)
                    if item_name is not None and use_kind in {TOOL, BASE, DOCUMENT}:
                        entry = read_items.get(item_name)
                        if entry is None:
                            read_items[item_name] = [0.0, cnt, total_c, max_c]
                        else:
                            entry[1] += cnt
                            entry[2] += total_c
                            if max_c > entry[3]:
                                entry[3] = max_c
                for method, part in shares.items():
                    methods[method] += response.usd * part
        if sid in lanes:
            positions: dict[str, list[dict[str, Any]]] = {"auto": [], "manual": [], "unknown": []}
            for event in usage.compactions:
                moment = display_time.parse_or_utc(event.get("timestamp"))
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
    adopted = {wi["name"] for wi in processed if wi["counted"] and since <= wi["at"] < until}
    uncertain = adopted & unassigned.keys()
    accepted = adopted - uncertain
    known = sum(roles.values()) + sum(without_role.values())
    roles.update(_without_role(without_role, known))
    complete = bool(counted) and not missing and not pruned and not registration_gap
    return {
        "scope": (
            "開始以上終了未満の、スーパーバイザーの配下の全レーン・起動元・配下の応答（未取り込み・却下・再試行も含む）。"
            "同期間の割当済みAWIの採用。process-loopの外の会話が起動した分はoutside_usdに分ける。"
        ),
        "pricing": model_pricing.PRICE_TABLE_ID,
        "adopted": len(accepted) if has_wi_data else None,
        "unassigned_adoptions": sorted(uncertain),
        "unassigned_adoption_reasons": dict(collections.Counter(unassigned[name] for name in sorted(uncertain)).most_common()),
        "adopted_wis": sorted(accepted),
        "pruned": pruned,
        "registration_gap": registration_gap,
        "responses": len(counted) + len(unmeasured),
        "unmeasured_responses": len(unmeasured),
        "known_usd": known,
        "total_usd": known if complete else None,
        "usd_per_adopted": known / len(accepted) if accepted and complete and not uncertain else None,
        "missing_sessions": sorted(missing),
        "by_model": by_model,
        "usd_by_role_model_kind": [[*key, *value] for key, value in sorted(by_cell.items())],
        "known_usd_by_role": roles,
        "known_usd_by_use": by_use,
        "known_usd_by_document": dict(sorted(by_document.items(), key=lambda item: -item[1])),
        "read_items": dict(sorted(read_items.items(), key=lambda item: -item[1][0])),
        "methods": method_costs(methods, processed, adopted, has_wi_data, WEEKLY_TARGET, cost_gap=not complete),
        "orchestrator_wakes": _wake_costs(wakes),
        "lane_conversations": conversations,
        "outside_usd": outside_usd,
        "outside_sessions": sorted(outside_sessions),
    }


def _cost_gap(cost: dict[str, Any]) -> bool:
    return bool(cost.get("registration_gap") or cost.get("missing_sessions") or cost.get("pruned"))


def _spent_by_quota(api_cost: dict[str, Any]) -> dict[str, float]:
    spent: dict[str, float] = collections.defaultdict(float)
    for model, stats in api_cost["by_model"].items():
        if bucket := _quota_bucket_for_model(str(model)):
            spent[bucket] += stats.get("known_usd", 0.0)
    return dict(spent)


def _quota_table(
    spent: dict[str, float],
    used_by_bucket: dict[str, float],
    limits: dict[str, float | None],
    adopted: int | None,
    *,
    cost_gap: bool,
) -> list[str]:
    def row(name: str, used: str, usd: float, limit: float | None) -> str:
        if cost_gap:
            limit = None
        actual = usd / adopted if adopted and not cost_gap else None
        cells = [
            used,
            f"{usd:.2f}",
            "不明" if limit is None else f"{limit:.2f}",
            "不明" if actual is None else f"{actual:.2f}",
            f"{actual / limit:.1f}倍" if actual is not None and limit else "不明",
        ]
        return f"| {name} | {' | '.join(cells)} |"

    total_limit = sum(value for value in limits.values() if value is not None)
    return [
        QUOTA_HEADER,
        "| --- | ---: | ---: | ---: | ---: | ---: |",
        *(
            row(bucket, f"{used_by_bucket[bucket]:.1f}%" if used_by_bucket[bucket] else "不明", usd, limits.get(bucket))
            for bucket, usd in sorted(spent.items(), key=lambda item: -item[1])
        ),
        row("合計", "", sum(spent.values()), total_limit or None),
    ]


def _all_adopted(api_cost: dict[str, Any]) -> int | None:
    """期間内の全ての採用。代表へまとめた分など、レーンを1つに決められない採用も費用の成果に含める。
    pyfltr: allow-comment(判断の理由)
    """
    return None if api_cost["adopted"] is None else api_cost["adopted"] + len(api_cost["unassigned_adoptions"])


def place_summary(
    api_cost: dict[str, Any],
    by_account: dict[str, dict[str, float]],
    host: str,
    since: datetime.datetime,
    until: datetime.datetime,
) -> dict[str, Any]:
    """別の場所の集計へ`--remote`で渡す、この場所の費用・利用枠の消費・採用。 pyfltr: allow-comment(判断の理由)"""
    return {
        "kind": PLACE_KIND,
        "registration_gap": api_cost.get("registration_gap", False),
        "missing_sessions": len(api_cost.get("missing_sessions", [])),
        "pruned": api_cost.get("pruned", False),
        "host": host,
        "since": since.isoformat(),
        "until": until.isoformat(),
        "known_usd": api_cost["known_usd"],
        "outside_usd": api_cost.get("outside_usd", 0.0),
        "usd_by_quota": _spent_by_quota(api_cost),
        "weekly_quota_percent_by_account": by_account,
        "adopted_wis": None
        if api_cost["adopted"] is None
        else sorted({*api_cost["adopted_wis"], *api_cost["unassigned_adoptions"]}),
    }


PLACE_KIND = "wi-stage-costs-place"
QUOTA_HEADER = (
    f"| 週枠 | 期間の消費 | ドル | 週{WEEKLY_TARGET}件を続けられる1件あたりドル | 採用1件あたりドル | 実績÷続けられる額 |"
)


def _combined_quota(places: list[dict[str, Any]]) -> tuple[dict[str, float], dict[str, float], dict[str, float | None]]:
    """場所ごとの費用と利用枠の消費を、週枠ごとに足す。

    同じアカウントを使う場所どうしは、ドルを足し、消費の割合は1つ分（大きい方）として数える。
    アカウントを記録していない消費は、場所ごとに別のアカウントとして数える。
    返す値は、週枠ごとのドル、消費の割合、目標の件数を1週間続けられる1件あたりの額（消費が分からない分があれば None）。
    pyfltr: allow-comment(判断の理由)
    """
    groups: dict[tuple[str, str], list[float]] = {}
    for place in places:
        accounts = place["weekly_quota_percent_by_account"]
        for bucket, usd in place["usd_by_quota"].items():
            used = accounts.get(bucket) or {}
            named = sorted(account for account in used if account not in ("", "None"))
            key = (bucket, "|".join(named) if named else f"{place['host']}:不明")
            group = groups.setdefault(key, [0.0, 0.0])
            group[0] += usd
            group[1] = max(group[1], sum(used.values()))
    spent: dict[str, float] = collections.defaultdict(float)
    used_by_bucket: dict[str, float] = collections.defaultdict(float)
    limits: dict[str, float | None] = {}
    for (bucket, _account), (usd, used) in groups.items():
        spent[bucket] += usd
        used_by_bucket[bucket] += used
        limit = usd / used * 100 / WEEKLY_TARGET if used else None
        limits[bucket] = (
            None if limit is None or bucket in limits and limits[bucket] is None else (limits.get(bucket) or 0.0) + limit
        )
    return dict(spent), dict(used_by_bucket), limits


def _places_lines(api_cost: dict[str, Any], places: list[dict[str, Any]], excluded: dict[str, str]) -> list[str]:
    """全部の場所を合わせた週枠別の表と、場所ごとの行。受け取れない場所があれば、採用1件あたりと倍率を不明にする。
    pyfltr: allow-comment(判断の理由)
    """
    spent, used_by_bucket, limits = _combined_quota(places)
    names: set[str] = set()
    for place in places:
        if place["adopted_wis"] is None:
            names = set()
            break
        names.update(place["adopted_wis"])
    adopted = len(names) if names or all(place["adopted_wis"] is not None for place in places) else None
    if adopted is None:
        adopted = _all_adopted(api_cost)
    gaps = [place["host"] for place in places if place.get("registration_gap")]
    total = sum(place["known_usd"] for place in places)
    return [
        f"合計（API換算、{len(places)}か所）: {total:.2f}ドル、採用: {'不明' if adopted is None else adopted}件"
        + (f"（受け取れない場所{len(excluded)}か所の分を含まない。採用1件あたりと倍率は不明）" if excluded else "")
        + (
            f"（{'、'.join(gaps)}の担当の登録に欠落の可能性。件数不明。合計は既知分、採用1件あたりと倍率は不明）"
            if gaps
            else ""
        ),
        "",
        *(
            f"欠測: {place['host']}で費用を読めない会話{place.get('missing_sessions', 0)}件"
            + ("、保持期間を過ぎた世代は件数不明" if place.get("pruned") else "")
            + "。合計は既知分、採用1件あたりと倍率は不明"
            for place in places
            if place.get("missing_sessions") or place.get("pruned")
        ),
        "| 場所 | ドル | process-loopの外の会話の分（合計外） |",
        "| --- | ---: | ---: |",
        *(f"| {place['host']} | {place['known_usd']:.2f} | {place.get('outside_usd', 0.0):.2f} |" for place in places),
        *(f"| {host} | 受け取れない（{reason}） | 不明 |" for host, reason in excluded.items()),
        f"| 合計 | {total:.2f} |  |",
        "",
        *_quota_table(
            spent, used_by_bucket, limits, None if excluded else adopted, cost_gap=any(_cost_gap(place) for place in places)
        ),
    ]


def cost_table(
    api_cost: dict[str, Any],
    weekly_used: dict[str, float],
    since: datetime.datetime,
    until: datetime.datetime,
    *,
    places: list[dict[str, Any]] | None = None,
    excluded: dict[str, str] | None = None,
) -> str:
    """週枠別・進め方別・役割別・使い道別・契機別の費用を、費用の大きい順の表にする。

    JSONの全体は数百KBになり、一部の値だけを読んで他の役割の費用を見落とせるため、全役割を1画面に収める。
    `places`（この場所を先頭に、`--remote`で受け取った場所の`place_summary`）を渡すと、週枠別の表を全部の場所の合計にし、
    場所ごとの行を足す。進め方別以降の表はこの場所の分である。 pyfltr: allow-comment(判断の理由)
    """
    known = api_cost["known_usd"]
    adopted = _all_adopted(api_cost)

    gap = _cost_gap(api_cost)

    def share(value: float) -> str:
        return f"{value / known:.1%}" if known else "不明"

    def per_adopted(value: float) -> str:
        return f"{value / adopted:.2f}" if adopted and not gap else "不明"

    lines = [
        f"期間: {display_time.format_display_time(since.timestamp())}〜{display_time.format_display_time(until.timestamp())}",
        f"合計（API換算）: {known:.2f}ドル、採用: {'不明' if adopted is None else adopted}件",
    ]
    if api_cost.get("registration_gap"):
        lines.append("欠測: 担当の登録が回収対象の期間を含む。欠けた件数と金額は不明。合計は既知分のみで、採用1件あたりは不明")
    if reasons := api_cost["unassigned_adoption_reasons"]:
        details = "、".join(f"{reason} {count}件" for reason, count in reasons.items())
        lines.append(f"うち、この場所のレーンに付かない採用: {sum(reasons.values())}件（{details}）")
    if not api_cost["known_usd_by_role"]:
        lines.append("このホストに、期間内のprocess-loopの記録がない。process-loopを動かしているホストで実行する")
    if api_cost["missing_sessions"] or api_cost["pruned"]:
        pruned = "、保持期間を過ぎたオーケストレーターの世代を含まない" if api_cost["pruned"] else ""
        lines.append(
            f"欠測: 費用を読めない会話{len(api_cost['missing_sessions'])}件{pruned}。合計と割合は既知分、採用1件あたりは不明"
        )
    if outside := api_cost.get("outside_usd"):
        sessions = len(api_cost["outside_sessions"])
        lines.append(f"process-loopの外の会話が起動した分（合計に含めない）: {outside:.2f}ドル（会話{sessions}件）")
    if places is not None:
        lines += [
            "",
            *_places_lines(api_cost, places, excluded or {}),
            "",
            f"以下の表は、この場所（{places[0]['host']}）の分である。",
        ]
    else:
        spent = _spent_by_quota(api_cost)
        used = {bucket: weekly_used.get(bucket, 0.0) for bucket in spent}
        # 枠の大きさは期間の費用と消費から求めるため、契約を変えた後も値を直さずに使える。 pyfltr: allow-comment(判断の理由)
        limits = {bucket: usd / used[bucket] * 100 / WEEKLY_TARGET if used[bucket] else None for bucket, usd in spent.items()}
        lines += ["", *_quota_table(spent, used, limits, adopted, cost_gap=gap)]
    lines += ["", *method_table(api_cost["methods"], known, WEEKLY_TARGET)]
    lines += ["", "| 役割 | ドル | 割合 | 採用1件あたりドル |", "| --- | ---: | ---: | ---: |"]
    for role, usd in sorted(api_cost["known_usd_by_role"].items(), key=lambda item: -item[1]):
        lines.append(f"| {role} | {usd:.2f} | {share(usd)} | {per_adopted(usd)} |")
    if any(map(_WITHOUT_ROLE.match, api_cost["known_usd_by_role"])):
        lines += [
            "",
            "「delegate: 名前」の形の行は、役割の文書を使わず依頼文だけで起動した担当を、起動の種類と名前の先頭の語でまとめた分。"
            f"合計の{_NAMED_SHARE:.0%}未満の仕事は「その他」に入れる",
        ]
    by_use = api_cost["known_usd_by_use"]
    engines = sorted({engine for row in by_use.values() for engine in row})
    lines += ["", f"| {' | '.join(['使い道', 'ドル', '割合', *engines])} |", f"| --- |{' ---: |' * (2 + len(engines))}"]
    for use, row in sorted(by_use.items(), key=lambda item: -sum(item[1].values())):
        usd = sum(row.values())
        cells = [f"{usd:.2f}", share(usd), *(f"{row.get(engine, 0.0):.2f}" for engine in engines)]
        lines.append(f"| {use} | {' | '.join(cells)} |")
    lines += [
        "",
        "| オーケストレーターを起こした契機 | ターン | 応答 | 1応答の平均コンテキスト | ドル | 割合 |",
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
        if lowered.rpartition("-")[2] in effort.ORDER:
            return "agy:3p"
        return "claude"
    if any(token in lowered for token in ("gpt", "codex", "astra", "sol", "luna", "terra", "o1", "o3", "o4")):
        return "codex"
    if any(token in lowered for token in ("gemini", "neon", "hydrogen", "helium")):
        return "agy:gemini"
    return None


def weekly_quota_percent_used(
    state_dir: pathlib.Path | None,
    since: datetime.datetime,
    until: datetime.datetime,
    warnings: list[str],
) -> dict[str, float]:
    """`usage-observations.sqlite3`から期間内の週枠消費量（%）をバケット別に集計する（アカウントを足す）。
    pyfltr: allow-comment(判断の理由)
    """
    by_account = weekly_quota_percent_by_account(state_dir, since, until, warnings)
    return {bucket: round(sum(values.values()), 3) for bucket, values in by_account.items()}


def weekly_quota_percent_by_account(
    state_dir: pathlib.Path | None,
    since: datetime.datetime,
    until: datetime.datetime,
    warnings: list[str],
) -> dict[str, dict[str, float]]:
    """`usage-observations.sqlite3`から期間内の週枠消費量（%）をバケット・アカウント別に集計する。

    同じアカウントの同じ枠を別の識別子で読んだ値は、重ねて数えないよう大きい方を使う。
    期間の途中で枠が回復した時は、回復の前と後に使った分を足す。
    pyfltr: allow-comment(判断の理由)
    """
    if state_dir is None:
        return {}
    db_path = state_dir / "usage-observations.sqlite3"
    if not db_path.exists():
        return {}
    series: dict[tuple[str, str, str], list[usage_consumption.Observation]] = collections.defaultdict(list)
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
                (since.timestamp() - usage_observation.HISTORY_SLOT_SECONDS, until.timestamp()),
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
        series[(bucket, str(window.get("account")), str(identity))] += [
            usage_consumption.Observation(seen["observed_at"], None, reset_val, float(used))
            for seen in usage_observation.observed_windows(payload)
            if since.timestamp() <= seen["observed_at"] <= until.timestamp()
        ]
    by_account: dict[tuple[str, str], float] = {}
    for (bucket, account, _identity), points in series.items():
        if len(points) < 2:
            continue
        consumed = sum(row.percent for row in usage_consumption.increases(points))
        by_account[(bucket, account)] = max(by_account.get((bucket, account), 0.0), consumed)
    totals: dict[str, dict[str, float]] = collections.defaultdict(dict)
    for (bucket, account), consumed in by_account.items():
        totals[bucket][account] = consumed
    return {bucket: dict(values) for bucket, values in totals.items()}


def quota_efficiency(
    state_dir: pathlib.Path | None,
    since: datetime.datetime,
    until: datetime.datetime,
    api_cost: dict[str, Any],
    warnings: list[str],
) -> dict[str, Any]:
    """モデル別の週枠1%あたり採用件数、3時間あたり採用件数を集計する。 pyfltr: allow-comment(判断の理由)"""
    adopted = _all_adopted(api_cost)
    period_3h = (until - since).total_seconds() / 10800.0
    adopted_per_3h = round(adopted / period_3h, 3) if isinstance(adopted, int) and period_3h > 0 else None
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
        "weekly_quota_percent_used": weekly_used,
        "by_model": by_model,
    }
