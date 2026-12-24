"""`lane-run`の記録の読取と、応答の費用を進め方（`exec`の担当、`lane-run`、マージ用の取り込み）へ分ける処理。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import collections
import dataclasses
import datetime
import json
import pathlib
from typing import Any

from agent_toolkit._common import display_time
from wi_stage_costs_records import _LANE_ROLE, _LANE_RUN_ROLE, _Session

METHODS = {
    "exec": "execの担当",
    "lane-run": "lane-run",
    "merge": "マージ用の取り込み",
    "other": "作業項目に付かない役割",
}
"""進め方の識別子と表の見出し。 pyfltr: allow-comment(判断の理由)"""


@dataclasses.dataclass(frozen=True)
class _Step:
    role: str
    session_id: str
    started_at: datetime.datetime
    ended_at: datetime.datetime | None
    cost_usd: float | None


@dataclasses.dataclass(frozen=True)
class LaneRun:
    """`lane-run`の1回分の記録。`steps`は会話を持つ工程だけを開始の順に並べる。 pyfltr: allow-comment(判断の理由)"""

    wis: tuple[str, ...]
    lane: str
    model: str | None
    phase: str | None
    merge_record: str | None
    """マージ用AWIを取り込んだ時だけ、起動で渡した所有登録のパスを持つ。 pyfltr: allow-comment(判断の理由)"""
    steps: tuple[_Step, ...]
    record: str | None = None
    """起動で渡した所有登録のパス。起動した会話を、`--record`を渡した`shell`の担当から引くために使う。
    pyfltr: allow-comment(判断の理由)
    """


def _lane_run(raw: dict[str, Any]) -> LaneRun:
    steps = []
    for step in raw["steps"]:
        if step["session_id"] is None:
            continue
        started = display_time.parse_or_utc(step["started_at"])
        if started is None:
            raise ValueError(f"工程の開始時刻を読めない: {step['started_at']}")
        steps.append(
            _Step(step["role"], step["session_id"], started, display_time.parse_or_utc(step["ended_at"]), step["cost_usd"])
        )
    steps.sort(key=lambda step: step.started_at)
    phase = raw["outcome"]["phase"] if raw["outcome"] else None
    if (merge := raw.get("merge")) is None:
        return LaneRun((raw["wi"],), raw["lane"], raw["model"], phase, None, tuple(steps), raw.get("record"))
    wis = tuple(item["wi"] for item in merge["included"])
    return LaneRun(wis, raw["lane"], raw["model"], phase, raw["record"], tuple(steps), raw["record"])


def load_lane_runs(state_dir: pathlib.Path, warnings: list[str]) -> list[LaneRun]:
    runs = []
    for path in sorted((state_dir / "lane-runs").glob("*/record.json")):
        try:
            runs.append(_lane_run(json.loads(path.read_text(encoding="utf-8"))))
        except (OSError, ValueError, KeyError, TypeError) as error:
            warnings.append(f"lane-runの記録を読めない: {path}（{error!r}）。この記録の費用は集計に含まれない")
    return runs


def integrated_wis(runs: list[LaneRun]) -> set[str]:
    """`lane-run`が取り込みまで終えた作業項目。止まって`exec`の担当が引き継いだ分は`exec`の採用に数える。
    pyfltr: allow-comment(判断の理由)
    """
    return {wi for run in runs if run.phase == "integrated" for wi in run.wis}


class RunCosts:
    """`lane-run`の会話の応答を、時刻で工程の役割へ対応付けて足す。

    直しは実装の会話、直しの確認はレビューの会話の続きで、1つの会話に複数の工程が入る。
    pyfltr: allow-comment(判断の理由)
    """

    def __init__(self, runs: list[LaneRun], since: datetime.datetime, until: datetime.datetime) -> None:
        self._period = (since, until)
        self._runs = runs
        self._of_session = {step.session_id: index for index, run in enumerate(runs) for step in run.steps}
        self._roles: list[dict[str, float]] = [collections.defaultdict(float) for _ in runs]

    def __contains__(self, session_id: str) -> bool:
        return session_id in self._of_session

    def takes_in(self, prompts: list[str]) -> bool:
        """`shell`の担当への指示が、マージ用AWIを取り込んだ記録の所有登録を渡しているか。
        pyfltr: allow-comment(判断の理由)
        """
        return any(run.merge_record and run.merge_record in text for run in self._runs for text in prompts)

    def _steps(self, session_id: str) -> list[_Step]:
        return [step for step in self._runs[self._of_session[session_id]].steps if step.session_id == session_id]

    def sessions(self) -> list[str]:
        """期間より前に終わった会話を除く。 pyfltr: allow-comment(判断の理由)"""
        since = self._period[0]
        return [sid for sid in self._of_session if any(s.ended_at is None or s.ended_at >= since for s in self._steps(sid))]

    def record_of(self, session_id: str) -> str | None:
        return self._runs[self._of_session[session_id]].record

    def started_at(self, session_id: str) -> datetime.datetime:
        return self._steps(session_id)[0].started_at

    def role_at(self, session_id: str, at: datetime.datetime) -> str:
        steps = self._steps(session_id)
        return next((step.role for step in reversed(steps) if step.started_at <= at), steps[0].role)

    def add(self, session_id: str, role: str, usd: float) -> None:
        self._roles[self._of_session[session_id]][role] += usd

    def report(self) -> list[dict[str, Any]]:
        """期間内に費用のある記録。`recorded_usd`は期間内に始めた工程の`cost_usd`の合計。
        pyfltr: allow-comment(判断の理由)
        """
        since, until = self._period
        rows = []
        for run, roles in zip(self._runs, self._roles, strict=True):
            if not roles:
                continue
            recorded = [step.cost_usd for step in run.steps if since <= step.started_at < until]
            rows.append(
                {
                    "wis": list(run.wis),
                    "lane": run.lane,
                    "model": run.model,
                    "outcome": run.phase,
                    "known_usd": sum(roles.values()),
                    "recorded_usd": None if None in recorded else sum(cost for cost in recorded if cost is not None),
                    "known_usd_by_role": dict(roles),
                }
            )
        return rows


def merge_shares(instances: list[dict[str, Any]], processed: list[dict[str, Any]]) -> dict[str, float]:
    """レーン担当ごとに、割り当てた作業項目のうちマージ用の割合を返す。 pyfltr: allow-comment(判断の理由)"""
    merge = {wi["name"]: wi["merge"] for wi in processed}
    shares = {}
    for instance in instances:
        known = [merge[name] for name in instance["assigned_wis"] if name in merge]
        if known:
            shares.update(dict.fromkeys(instance["sessions"], sum(known) / len(known)))
    return shares


def method_shares(session_id: str, sessions: dict[str, _Session], merge: dict[str, float], runs: RunCosts) -> dict[str, float]:
    """会話の費用を進め方へ分ける割合。配下の担当は、最も上のレーンの進め方に入れる。
    pyfltr: allow-comment(判断の理由)
    """
    if session_id in runs:
        return {"lane-run": 1.0}
    top: _Session | None = None
    seen: set[str] = set()
    item = sessions.get(session_id)
    while item is not None and item.session_id not in seen:
        seen.add(item.session_id)
        if item.role in (_LANE_ROLE, _LANE_RUN_ROLE):
            top = item
        item = sessions.get(item.launcher) if item.launcher else None
    if top is None:
        return {"other": 1.0}
    if top.role == _LANE_RUN_ROLE:
        return {"merge" if runs.takes_in(top.prompts) else "lane-run": 1.0}
    share = merge.get(top.session_id, 0.0)
    return {"exec": 1.0 - share, "merge": share}


def method_costs(
    usd: dict[str, float], processed: list[dict[str, Any]], adopted: set[str], run_wis: set[str], has_wi_data: bool, target: int
) -> dict[str, Any]:
    """進め方ごとの採用と1件あたりの額、そこから求めた週`target`件の総額の見込み。

    見込みは、全役割の費用を全採用で割った額に件数を掛ける。マージ用の取り込みも、期間の実際の割合のまま含む。
    pyfltr: allow-comment(判断の理由)
    """
    merge = {wi["name"] for wi in processed if wi["merge"]}
    counts = collections.Counter(
        "merge" if name in merge else "lane-run" if name in run_wis else "exec" for name in (adopted if has_wi_data else ())
    )

    def per(value: float, count: int) -> float | None:
        return value / count if count else None

    rows = {}
    for method in METHODS:
        value, count = usd.get(method, 0.0), len(adopted) if method == "other" else counts[method]
        rows[method] = {
            "adopted": count if has_wi_data else None,
            "known_usd": value,
            "usd_per_adopted": per(value, count) if has_wi_data else None,
        }
    regular = per(usd.get("exec", 0.0) + usd.get("lane-run", 0.0), counts["exec"] + counts["lane-run"])
    average = per(sum(usd.values()), len(adopted)) if has_wi_data else None
    return {
        "by_method": rows,
        "regular_usd_per_adopted": regular,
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
        f"普通の項目の額（マージ用の取り込みを除く1件あたり）: {money(methods['regular_usd_per_adopted'])}ドル",
        f"週{target}件の総額の見込み: {money(methods['weekly_forecast_usd'])}ドル"
        f"（全役割の費用÷全採用×{target}件。マージ用の取り込みも期間の実際の割合で含む）",
    ]
