"""process-wiのレーンとオーケストレーターの利用量を、工程・役割・ラウンド別に集計する。

`lane`はレーン担当のIDから、`period`は期間に取り込みを終えたレーンのすべてと、レーンを起動した主体（オーケストレーター）から集計する。
担当の木と役割は`agents_server`の登録記録（`launcher_session_id`・`task_role`・`label`・`handoff_successor`）、
トークンは各担当のセッション記録（Claude Codeのトランスクリプト、Codexのrollout）から取る。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import argparse
import collections
import datetime
import json
import pathlib
import socket
import sys
from typing import Any

import draft_review_rounds
import wi_review_findings
from agent_toolkit._agents_server.shared_sweep import STALE_SHARED_STATE_SECONDS
from agent_toolkit._atk.loop_state import orchestrator_identity
from agent_toolkit._common import (
    agents_db,
    background_priority,
    display_time,
    host_homes,
    json_file,
    private_notes,
    session_record_paths,
)
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common.next_action import for_error, report
from wi_stage_costs_assignment import (
    _MODES,
    _OUTSIDE_PERIOD,
    _merge_stage,
    _mode,
    _read_state,
    _summarize,
    _view,
    assign_wis,
    lane_instances,
    launcher_costs,
    orchestrator_costs,
    processed_wis,
    unassigned_reasons,
)
from wi_stage_costs_daily import adoptions_by_day, compared_days, comparison, needed, saved_days, start_of, surplus_shares
from wi_stage_costs_index import load_records
from wi_stage_costs_lane import _bucket, lane_costs, review_reruns
from wi_stage_costs_methods import merge_shares
from wi_stage_costs_period import (
    PLACE_KIND,
    cost_table,
    period_price,
    place_summary,
    quota_efficiency,
    weekly_quota_percent_by_account,
    weekly_quota_percent_used,
)
from wi_stage_costs_quality import quality_table
from wi_stage_costs_records import (
    _LANE_ROLE,
    Adoptions,
    _cached,
    _children,
    _iso,
    _RecordSources,
    _Usage,
    lane_chain,
    load_registry,
)
from wi_stage_costs_weeks import WEEKS_KIND, totals_by_day, weekly_tables, weeks_until


def _homes(args: argparse.Namespace, *, indexed: bool = False) -> _RecordSources:
    return _RecordSources(
        args.codex_home or host_homes.codex_home(),
        args.claude_home or host_homes.claude_config_dir(),
        args.state_dir,
        indexed=indexed,
    )


def period_costs(args: argparse.Namespace) -> dict[str, Any]:
    if not args.self_reviews:
        for _ in range(2):
            homes = _homes(args, indexed=True)
            homes.index_prefix = getattr(args, "index_prefix", "")
            layout = homes.record_layout()
            if layout is None:
                break
            result = _period_costs(args, homes)
            current = homes.record_layout()
            if current is None:
                break
            if homes.same_records(layout, current):
                return result
    return _period_costs(args, _homes(args))


def _period_costs(args: argparse.Namespace, homes: _RecordSources) -> dict[str, Any]:
    period = (args.since, args.until)
    warnings: list[str] = []
    supervisor = _read_state(
        args.supervisor_dir / "state.json",
        "スーパーバイザーの記録（LLMのオーケストレーター）",
        warnings,
        "process-loopを動かしていない環境なら無視し、動かしていれば--state-dirか--supervisor-dirを確かめる",
    )
    scheduler_warnings: list[str] = []
    scheduler = _read_state(
        args.scheduler_state,
        "撤去済みの常駐スケジューラーの記録",
        scheduler_warnings,
        "常駐スケジューラーを使ったことがない環境なら無視する",
    )
    if not supervisor:
        warnings += scheduler_warnings
    pruned_until = supervisor.get("orchestrators_pruned_until")
    pruned = (
        isinstance(pruned_until, (int, float)) and not isinstance(pruned_until, bool) and period[0].timestamp() < pruned_until
    )
    if pruned:
        warnings.append(
            f"スーパーバイザーの記録は{display_time.format_display_time(pruned_until, seconds=True)}より前に替わった"
            "オーケストレーターの世代を保持期間（7日）で消している。期間のその前の部分のオーケストレーターの消費は集計に含まれない。"
            "次の操作: 期間を保持期間の内に狭めるか、欠けた部分を除いて読む"
        )
    sessions = load_registry(args.state_dir)
    sweep = json_file.read_object(args.state_dir / "sweeps" / "session-end.json") or {}
    started = sweep.get("started")
    registration_gap = (
        isinstance(started, (int, float)) and args.since.timestamp() < started - STALE_SHARED_STATE_SECONDS
    ) or (agents_db.exists(args.state_dir) and args.since < datetime.datetime.now(datetime.UTC) - agents_db.RETENTION)
    if registration_gap:
        warnings.append("担当の登録が回収対象の期間を含む。欠けた件数と金額は不明。週の比較には当時のmeta報告を使う")
    cache: dict[str, _Usage] = {}
    orchestrator_rows = [
        (conversation, entry)
        for entry, names in orchestrator_identity.generations(supervisor, args.state_dir)
        for conversation in names
    ]
    if (args.table or args.summary) and not args.self_reviews and args.private_notes is None:
        homes.table_since = args.since
        homes.lanes = {sid for sid, item in sessions.items() if item.role == _LANE_ROLE}
        homes.orchestrators = {sid for sid, _ in orchestrator_rows}
    load_records(homes, cache, {sid for sid, item in sessions.items() if item.role == _LANE_ROLE}, name="lanes")
    adoptions: Adoptions = {}
    processed = processed_wis(args.wi_dir, *period, adoptions) if args.wi_dir else []
    instances = lane_instances(sessions, homes, cache, adoptions=adoptions)
    if args.wi_dir is None and any(usage.handoffs for usage in cache.values()):
        warnings.append(
            "ブランチで渡した変更が統合先に入ったかを確かめられないため、渡したレーンを取り込みの集計から外した。"
            "次の操作: --wi-dirにWIの保存先（private-notes）を指定する"
        )
    handed = {name for instance in instances for event in instance["integrations"] for name in event.get("handed", ())}
    for wi in processed:
        # `merge_branch`は、レーンが自分で実装して渡したWIにも付く。 pyfltr: allow-comment(判断の理由)
        wi["merge"] = wi["merge"] and wi["name"] not in handed
    population = [
        instance
        for instance in instances
        if any(event["at"] is not None and period[0] <= event["at"] <= period[1] for event in instance["integrations"])
    ]
    price_instances = [instance.copy() for instance in instances]
    price_unassigned = assign_wis(price_instances, processed, sessions, cache)
    reasons = unassigned_reasons(price_unassigned, price_instances, sessions, cache)
    api_cost_result = period_price(
        sessions,
        homes,
        cache,
        period,
        {sid for sid, _ in orchestrator_rows},
        {sid for sid in (supervisor.get("supervisor_id"), scheduler.get("scheduler_id")) if sid},
        processed,
        reasons,
        merge_shares(price_instances, processed),
        pruned,
        args.wi_dir is not None and args.wi_dir.is_dir(),
        surplus_shares(price_instances, cache, args.wi_dir),
        registration_gap=registration_gap,
    )
    if homes.table_since is not None:
        return {
            "api_cost": api_cost_result,
            "quota_efficiency": {"weekly_quota_percent_used": weekly_quota_percent_used(args.state_dir, *period, warnings)},
            "warnings": warnings,
        }
    unassigned = assign_wis(population, processed, sessions, cache)
    states = {wi["name"]: wi["state"] for wi in processed}
    lanes = []
    for instance in population:
        lane = lane_costs(sessions, instance["sessions"], homes, cache)
        lane["wis"] = sorted(instance["assigned_wis"])
        lane["mode"] = _mode(lane["launcher"], supervisor.get("supervisor_id"), scheduler.get("scheduler_id"))
        lanes.append(lane)
    tables = None
    if args.private_notes is not None:
        mentions = [
            {name for session_id in instance["sessions"] for name in _cached(cache, session_id, homes).tables}
            for instance in population
        ]
        tables = wi_review_findings.exec_review_findings(args.private_notes, lanes, mentions, period)
    receipts = _self_review_receipts(args, homes) if args.self_reviews else None
    children = _children(sessions)
    excluded = {session_id for lane in lanes for session_id in lane["lane_sessions"]}
    excluded |= {session_id for session_id, _ in orchestrator_rows}
    summary: dict[str, Any] = {}
    for mode in _MODES.values():
        members = [lane for lane in lanes if lane["mode"] == mode]
        if not members:
            continue
        launchers = sorted({lane["launcher"] for lane in members if lane["launcher"]})
        extra: dict[str, dict[str, Any]] = collections.defaultdict(_bucket)
        extra_roles: dict[str, dict[str, Any]] = collections.defaultdict(_bucket)
        outside = _bucket()
        for launcher in launchers:
            stages, roles, left = launcher_costs(launcher, sessions, excluded, period, homes, cache)
            for name, value in stages.items():
                _merge_stage(extra[name], value)
            for name, value in roles.items():
                _merge_stage(extra_roles[name], value)
            _merge_stage(outside, left)
        orchestrators = None
        if mode == _MODES["supervisor"]:
            orchestrators = orchestrator_costs(orchestrator_rows, period, homes, cache)
        elif mode == _MODES["root"]:
            roots = [(launcher, {"reason": "旧オーケストレーター"}) for launcher in launchers]
            orchestrators = orchestrator_costs(roots, period, homes, cache)
        summary[mode] = _summarize(members, extra, extra_roles, orchestrators)
        summary[mode]["launchers"] = launchers
        summary[mode]["lanes_launched_but_not_in_population"] = _view(outside)
        summary[mode]["wis_rejected"] = sum(1 for lane in members for name in lane["wis"] if states.get(name) == "rejected")
        if orchestrators is not None:
            summary[mode]["orchestrators"] = orchestrators
        if tables is not None:
            summary[mode]["exec_review_findings"] = wi_review_findings.summarize_findings(members)
        if receipts is not None:
            items = [
                item
                for lane in members
                for item in wi_review_findings.self_review_sessions(sessions, children, lane["lane_sessions"])
            ]
            summary[mode]["self_reviews"] = wi_review_findings.self_review_costs(
                items, receipts, lambda session_id: _cached(cache, session_id, homes)
            )
    return {
        "kind": "wi-stage-costs-period",
        "api_cost": api_cost_result,
        "quota_efficiency": quota_efficiency(args.state_dir, period[0], period[1], api_cost_result, warnings),
        "since": _iso(period[0]),
        "until": _iso(period[1]),
        "warnings": warnings,
        "wi_denominator": "期間内に取り込んだレーンが処理したWI（採用と却下）を、1件につき1レーンで数える",
        "registry_sessions": len(sessions),
        "lane_instances": len(instances),
        "lanes_without_integration_in_period": len(instances) - len(population),
        "processed_wis_unassigned": [
            {
                "name": wi["name"],
                "state": wi["state"],
                "at": _iso(wi["at"]),
                "repo": wi["repo"],
                "reason": reasons.get(wi["name"], _OUTSIDE_PERIOD),
            }
            for wi in unassigned
            if period[0] <= wi["at"] <= period[1]
        ],
        **({"exec_review_tables": tables} if tables is not None else {}),
        "modes": summary,
        "lanes": [
            {
                "mode": lane["mode"],
                "label": lane["label"],
                "lane_sessions": lane["lane_sessions"],
                "integrations": [{key: event[key] for key in ("at", "lane")} for event in lane["integrations"]],
                "wis": lane["wis"],
                "wi_count": len(lane["wis"]),
                "delegated_sessions": lane["delegated_sessions"],
                "unmeasured_sessions": lane["unmeasured_sessions"],
                "total_tokens": sum(value["total_tokens"] for value in lane["stages"].values()),
                "stages": {name: value["total_tokens"] for name, value in lane["stages"].items()},
                "rounds": {
                    name: {number: value["total_tokens"] for number, value in items.items()}
                    for name, items in lane["rounds"].items()
                },
                "exec_review_rounds": len(lane["rounds"].get("実行レビュー", {})),
                **(
                    {
                        "exec_review_tables": lane["exec_review_findings"]["tables"],
                        "exec_review_findings_by_round": lane["exec_review_findings"]["findings_by_round"],
                    }
                    if "exec_review_findings" in lane
                    else {}
                ),
            }
            for lane in lanes
        ],
    }


def _self_review_receipts(args: argparse.Namespace, homes: _RecordSources) -> dict[str, list[draft_review_rounds._Receipt]]:
    roots = args.record_root or [homes.claude / "projects", *session_record_paths.codex_record_roots(homes.codex)]
    index = args.state_dir / "session-review" / "draft-review-index" / draft_review_rounds.index_path(roots).name
    return wi_review_findings.collect_receipts(roots, index)


def _time(value: str) -> datetime.datetime:
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"ISO 8601の日時を指定する: {value}") from None
    if parsed.utcoffset() is None:
        raise argparse.ArgumentTypeError(f"時刻の末尾にタイムゾーンのオフセット（+09:00など）かZを付ける: {value}")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="atk run-script wi-stage-costs",
        description="process-wiのレーンとオーケストレーターの利用量を、工程・役割・ラウンド別に集計する。",
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--state-dir",
        type=pathlib.Path,
        default=None,
        metavar="DIR",
        help="agent-toolkitの状態ディレクトリ。既定は`atk config get state_dir`。",
    )
    common.add_argument("--codex-home", type=pathlib.Path, default=None, metavar="DIR", help="Codexの記録の保存先。")
    common.add_argument(
        "--claude-home", type=pathlib.Path, default=None, metavar="DIR", help="Claude Codeの設定ルート（`projects/`の親）。"
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND", help="`lane`か`period`か`weeks`。")
    lane = sub.add_parser("lane", parents=[common], help="レーン担当のIDから、工程・役割・ラウンド別に集計する。")
    lane.add_argument(
        "--agents-session-id", action="append", required=True, metavar="ID", help="レーン担当のID。交代の前後も含める。"
    )
    period = sub.add_parser(
        "period",
        parents=[common],
        help="期間に取り込んだレーンとオーケストレーターの費用、採用単価を集計する。",
        description=(
            "取り込み分の工程別集計に加え、未取り込みも含む期間中の応答をAPI単価で換算する。"
            "採用1件あたりの費用（api_cost.usd_per_adopted）は採用ゼロや費用・帰属が不明の場合はnullになる。"
        ),
    )
    period.add_argument(
        "--since",
        type=_time,
        required=True,
        metavar="DATETIME",
        help="期間の開始（ISO 8601。+09:00などのオフセットかZが必須）。",
    )
    period.add_argument(
        "--until",
        type=_time,
        required=True,
        metavar="DATETIME",
        help="期間の終了（ISO 8601。+09:00などのオフセットかZが必須）。",
    )
    period.add_argument(
        "--wi-dir",
        type=pathlib.Path,
        default=None,
        metavar="DIR",
        help="処理したWIをレーンへ割り当てるWIの保存先（private-notes）。既定は--private-notesか設定先。--state-dirだけを指定した時は取り込みの出力だけを数える。",
    )
    period.add_argument(
        "--supervisor-dir",
        type=pathlib.Path,
        default=None,
        metavar="DIR",
        help="スーパーバイザーの記録の場所。既定は`<state_dir>/process-loop/supervisor`。",
    )
    period.add_argument(
        "--scheduler-state",
        type=pathlib.Path,
        default=None,
        metavar="PATH",
        help="常駐スケジューラーの記録。既定は`<state_dir>/process-loop/state.json`。",
    )
    period.add_argument(
        "--private-notes",
        type=pathlib.Path,
        default=None,
        metavar="DIR",
        help="実行レビューのレビュー指摘管理表を保存したprivate-notesの作業ツリー。指定すると、指摘の区分とラウンドの消費を結ぶ集計を足す。",
    )
    output = period.add_mutually_exclusive_group()
    output.add_argument(
        "--table",
        action="store_true",
        help="JSONの代わりに、週枠別の1件あたりの上限と実績、進め方別の採用1件あたりの費用と週の総額の見込み、役割別の費用、使い道別・エンジン別の費用、オーケストレーターを起こした契機別の費用、最後に終わった日の費用・採用の種別・採用の後の不備と過去の比較の表だけを出す。",
    )
    output.add_argument(
        "--summary",
        action="store_true",
        help="別の場所の--remoteへ渡す、この場所の費用・週枠の消費（アカウント別）・採用の作業項目・比較に使う日ごとの費用だけをJSONで出す。",
    )
    period.add_argument("--host", default=socket.gethostname(), help="この場所の識別名。既定はホスト名。")
    period.add_argument(
        "--remote",
        action="append",
        default=[],
        metavar="JSON",
        help="別の場所で同じ期間を--summaryで集計したJSON。反復可。--tableの週枠別の表を全部の場所の合計にし、場所ごとの行を足す。",
    )
    period.add_argument(
        "--exclude",
        nargs=2,
        action="append",
        default=[],
        metavar=("HOST", "REASON"),
        help="process-loopが動いているのに集計を受け取れない場所と理由。その場所のドルを不明とし、採用1件あたりと倍率を不明にする。",
    )
    period.add_argument(
        "--self-reviews",
        action="store_true",
        help="セルフレビューの担当ごとに、返却の指摘数と消費・入力トークンを並べる集計を足す。",
    )
    period.add_argument(
        "--record-root",
        type=pathlib.Path,
        action="append",
        default=None,
        metavar="DIR",
        help="--self-reviewsの返却を読むセッション記録のルート。反復可。既定はClaude Codeの`projects/`とCodexの記録。",
    )
    weeks = sub.add_parser(
        "weeks",
        parents=[common],
        help="月曜から始まる週ごとの、採用1件の費用と、採用の種別・後から見つかった不備を並べる。",
    )
    weeks.add_argument(
        "--until",
        type=_time,
        required=True,
        metavar="DATETIME",
        help="この日時より前に終わった日までを集計する（時差が必須）。",
    )
    weeks.add_argument("--count", type=int, default=5, metavar="N", help="並べる週の数。既定は5。")
    weeks.add_argument("--wi-dir", type=pathlib.Path, default=None, metavar="DIR", help="WIの保存先（private-notes）。")
    weeks.add_argument("--summary", action="store_true", help="別の場所の--remoteへ渡す、この場所の費用だけをJSONで出す。")
    weeks.add_argument("--host", default=socket.gethostname(), help="この場所の識別名。既定はホスト名。")
    weeks.add_argument(
        "--remote",
        action="append",
        default=[],
        metavar="JSON",
        help="別の場所で同じ--untilと--countを--summaryで集計したJSON。反復可。",
    )
    weeks.add_argument(
        "--exclude",
        nargs=2,
        action="append",
        default=[],
        metavar=("HOST", "REASON"),
        help="process-loopが動いているのに集計を受け取れない場所と理由。1件あたりの費用を不明にする。",
    )
    weeks.set_defaults(supervisor_dir=None, scheduler_state=None, private_notes=None, self_reviews=False, record_root=None)
    return parser


def _places(
    args: argparse.Namespace, api_cost: dict[str, Any], warnings: list[str]
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """この場所と、`--remote`で受け取った場所の集計。期間が違うか読めない場所は、理由を付けて受け取れない場所へ回す。
    pyfltr: allow-comment(判断の理由)
    """
    by_account = weekly_quota_percent_by_account(args.state_dir, args.since, args.until, warnings)
    local = place_summary(api_cost, by_account, args.host, args.since, args.until)
    places = [local]
    excluded = {host: reason for host, reason in args.exclude}
    for raw in args.remote:
        try:
            value = json.loads(raw)
        except ValueError as error:
            raise ValueError(f"--remoteには別の場所でperiod --summaryが出したJSONを指定する: {error}") from None
        if not isinstance(value, dict) or value.get("kind") != PLACE_KIND or not isinstance(value.get("host"), str):
            raise ValueError("--remoteには別の場所でperiod --summaryが出したJSONを指定する")
        host = value["host"]
        if host in excluded or any(place["host"] == host for place in places):
            raise ValueError(f"場所が重複している: {host}")
        if (value.get("since"), value.get("until")) != (local["since"], local["until"]):
            excluded[host] = "集計期間が異なる"
            continue
        places.append(value)
    return places, excluded


def _daily(args: argparse.Namespace) -> tuple[dict[str, Any], datetime.date]:
    """日ごとの費用の記録と、比べる日（最後に終わった日）。
    まだ終わっていない日を残すと、集計し直さないため、途中の費用で固定される。 pyfltr: allow-comment(判断の理由)
    """
    until = min(args.until, datetime.datetime.now(datetime.UTC)).astimezone()

    def price(day: datetime.date) -> dict[str, Any]:
        since, until = start_of(day), start_of(day + datetime.timedelta(days=1))
        one = {**vars(args), "since": since, "until": until, "table": True, "summary": False, "private_notes": None}
        one["index_prefix"] = "daily-"
        return period_costs(argparse.Namespace(**one))["api_cost"]

    return saved_days(args.state_dir, until, price), until.date() - datetime.timedelta(days=1)


def _comparison(
    args: argparse.Namespace,
    places: list[dict[str, Any]],
    days: dict[str, Any],
    last: datetime.date,
    excluded: dict[str, str] | None = None,
) -> str:
    if args.wi_dir is None:
        return ""
    oldest = compared_days(last)[1][-1]
    processed = processed_wis(args.wi_dir, start_of(oldest), start_of(last + datetime.timedelta(days=1)))
    by_place = {args.host: days, **{place["host"]: place.get("daily", {}) for place in places if place["host"] != args.host}}
    costs = comparison(by_place, adoptions_by_day(processed, args.wi_dir), last, excluded or {})
    return "\n".join(["", "", *costs, *quality_table(args.wi_dir, processed, last)])


def _weeks(args: argparse.Namespace) -> str:
    days, last = _daily(args)
    weeks = weeks_until(last, args.count)
    period = [weeks[0][1][0].isoformat(), last.isoformat()]
    totals = totals_by_day(days, weeks)
    if args.summary:
        return json.dumps({"kind": WEEKS_KIND, "host": args.host, "period": period, "daily": totals}, ensure_ascii=False)
    places = {args.host: totals}
    excluded = {host: reason for host, reason in args.exclude}
    for raw in args.remote:
        value = json.loads(raw)
        if not isinstance(value, dict) or value.get("kind") != WEEKS_KIND:
            raise ValueError("--remoteには別の場所でweeks --summaryが出したJSONを指定する")
        host = value["host"]
        if host in places or host in excluded:
            raise ValueError(f"場所が重複している: {host}")
        if value["period"] == period:
            places[host] = value["daily"]
        else:
            excluded[host] = "集計期間が異なる"
    processed = processed_wis(args.wi_dir, start_of(weeks[0][1][0]), start_of(last + datetime.timedelta(days=1)))
    return "\n".join(weekly_tables(places, processed, args.wi_dir, weeks, excluded))


def _conversations(session_id: str, state_dir: pathlib.Path) -> list[str]:
    return [
        value for value in sorted(agents_db.with_conversations([session_id], state_dir)) if not agents_db.is_agent_id(value)
    ]


def _requested_lanes(args: argparse.Namespace) -> list[dict[str, Any]]:
    sessions = load_registry(args.state_dir)
    homes = _homes(args)
    cache: dict[str, _Usage] = {}
    lanes = []
    done: set[str] = set()
    missing = []
    for requested in args.agents_session_id:
        conversations = _conversations(requested, args.state_dir)
        measured = bool(done.intersection(conversations))
        for session_id in conversations:
            if session_id in done:
                continue
            instances = lane_instances(sessions, homes, cache, only=session_id) if session_id in sessions else []
            chain = next(
                (item["sessions"] for item in instances if session_id in item["sessions"]), lane_chain(sessions, session_id)
            )
            if not any(_cached(cache, member, homes).turns for member in chain):
                continue
            measured = True
            done.update(chain)
            lane = lane_costs(sessions, chain, homes, cache)
            lane["review_reruns"] = review_reruns([dict(review, lane=chain[0]) for review in lane["reviews"]])
            lanes.append(lane)
        if not measured:
            missing.append(requested)
    if missing:
        raise ValueError(f"担当のセッション記録が見つからない: {', '.join(missing)}")
    return lanes


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "period" and args.since >= args.until:
        parser.error("--sinceには--untilより前の日時を指定する")
    if args.command == "period" and (args.remote or args.exclude) and not args.table:
        print("--remoteと--excludeは--tableと一緒に指定する", file=sys.stderr)
        return 2
    if args.command == "weeks" and args.count < 1:
        parser.error("--countには1以上を指定する")
    if args.command != "lane" and args.wi_dir is None:
        args.wi_dir = args.private_notes or (
            private_notes.default_private_notes() if args.state_dir is None or args.command == "weeks" else None
        )
    args.state_dir = args.state_dir or _state_paths.state_dir()
    days: dict[str, Any] = {}
    last = datetime.date.max
    try:
        if args.command == "lane":
            result: dict[str, Any] = {"kind": "wi-stage-costs-lane", "lanes": _requested_lanes(args)}
        else:
            args.supervisor_dir = args.supervisor_dir or args.state_dir / "process-loop" / "supervisor"
            args.scheduler_state = args.scheduler_state or args.state_dir / "process-loop" / "state.json"
            if args.command == "weeks":
                print(_weeks(args))
                return 0
            result = period_costs(args)
            for warning in result["warnings"]:
                print(f"警告: {warning}", file=sys.stderr)
            if args.wi_dir and (args.table or args.summary):
                days, last = _daily(args)
    except (OSError, ValueError) as error:
        report(
            f"工程別の消費を集計できない: {error}",
            next_action=for_error(
                error,
                hint="--state-dir・--supervisor-dir・--scheduler-state・--codex-home・--claude-homeの指定も確かめる",
            ),
        )
        return 2
    if args.command == "period" and (args.summary or args.remote or args.exclude):
        warnings = []
        try:
            places, excluded = _places(args, result["api_cost"], warnings)
        except ValueError as error:
            print(f"別の場所の集計を合わせられない: {error}", file=sys.stderr)
            return 2
        for warning in warnings:
            print(f"警告: {warning}", file=sys.stderr)
        if args.summary:
            print(json.dumps({**places[0], "daily": needed(days, last)}, ensure_ascii=False))
            return 0
        weekly = result["quota_efficiency"]["weekly_quota_percent_used"]
        table = cost_table(result["api_cost"], weekly, args.since, args.until, places=places, excluded=excluded)
        print(table + _comparison(args, places, days, last, excluded))
        return 0
    if args.command == "period" and args.table:
        weekly = result["quota_efficiency"]["weekly_quota_percent_used"]
        print(cost_table(result["api_cost"], weekly, args.since, args.until) + _comparison(args, [], days, last))
        return 0
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    background_priority.lower_for_direct_run(__file__)
    raise SystemExit(main())
