from __future__ import annotations

import collections
from typing import Any

from wi_stage_costs_records import _LANE_ROLE, _Session

METHODS = {
    "exec": "execの担当",
    "merge": "マージ用の取り込み",
    "other": "作業項目に付かない役割",
}
"""進め方の識別子と表の見出し。 pyfltr: allow-comment(判断の理由)"""


def merge_shares(instances: list[dict[str, Any]], processed: list[dict[str, Any]]) -> dict[str, float]:
    """レーン担当ごとに、割り当てた作業項目のうちマージ用の割合を返す。 pyfltr: allow-comment(判断の理由)"""
    merge = {wi["name"]: wi["merge"] for wi in processed}
    shares = {}
    for instance in instances:
        known = [merge[name] for name in instance["assigned_wis"] if name in merge]
        if known:
            shares.update(dict.fromkeys(instance["sessions"], sum(known) / len(known)))
    return shares


def method_shares(session_id: str, sessions: dict[str, _Session], merge: dict[str, float]) -> dict[str, float]:
    """会話の費用を進め方へ分ける割合。配下の担当は、最も上のレーンの進め方に入れる。
    pyfltr: allow-comment(判断の理由)
    """
    top: _Session | None = None
    seen: set[str] = set()
    item = sessions.get(session_id)
    while item is not None and item.session_id not in seen:
        seen.add(item.session_id)
        if item.role == _LANE_ROLE:
            top = item
        item = sessions.get(item.launcher) if item.launcher else None
    if top is None:
        return {"other": 1.0}
    share = merge.get(top.session_id, 0.0)
    return {"exec": 1.0 - share, "merge": share}


def method_costs(
    usd: dict[str, float],
    processed: list[dict[str, Any]],
    adopted: set[str],
    has_wi_data: bool,
    target: int,
    *,
    cost_gap: bool = False,
) -> dict[str, Any]:
    """進め方ごとの採用と1件あたりの額、そこから求めた週`target`件の総額の見込み。

    見込みは、全役割の費用を全採用で割った額に件数を掛ける。マージ用の取り込みも、期間の実際の割合のまま含む。
    pyfltr: allow-comment(判断の理由)
    """
    merge = {wi["name"] for wi in processed if wi["merge"]}
    counts = collections.Counter("merge" if name in merge else "exec" for name in (adopted if has_wi_data else ()))

    def per(value: float, count: int) -> float | None:
        return value / count if count and not cost_gap else None

    rows = {}
    for method in METHODS:
        value, count = usd.get(method, 0.0), len(adopted) if method == "other" else counts[method]
        rows[method] = {
            "adopted": count if has_wi_data else None,
            "known_usd": value,
            "usd_per_adopted": per(value, count) if has_wi_data else None,
        }
    average = per(sum(usd.values()), len(adopted)) if has_wi_data else None
    return {
        "by_method": rows,
        "overhead_usd_per_adopted": rows["other"]["usd_per_adopted"],
        "weekly_forecast_usd": None if average is None else average * target,
    }


def method_table(methods: dict[str, Any], known: float, target: int) -> list[str]:
    def money(value: float | None) -> str:
        return "不明" if value is None else f"{value:.2f}"

    lines = ["| 進め方 | 採用 | ドル | 割合 | 1件あたりドル |", "| --- | ---: | ---: | ---: | ---: |"]
    for method, row in methods["by_method"].items():
        count = "不明" if row["adopted"] is None else f"全{row['adopted']}" if method == "other" else row["adopted"]
        share = f"{row['known_usd'] / known:.1%}" if known else "不明"
        lines.append(f"| {METHODS[method]} | {count} | {row['known_usd']:.2f} | {share} | {money(row['usd_per_adopted'])} |")
    return [
        *lines,
        "",
        f"週{target}件の総額の見込み: {money(methods['weekly_forecast_usd'])}ドル"
        f"（全役割の費用÷全採用×{target}件。マージ用の取り込みも期間の実際の割合で含む）",
    ]
