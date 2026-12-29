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
import re
import socket
import statistics
import sys
from typing import Any

import draft_review_rounds
import wi_review_findings
from agent_toolkit._agents_server.shared_sweep import STALE_SHARED_STATE_SECONDS
from agent_toolkit._atk.loop_state import orchestrator_identity
from agent_toolkit._atk.wi import bundle_origins
from agent_toolkit._atk.wi import frontmatter as wi_frontmatter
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
from wi_stage_costs_daily import adoptions_by_day, compared_days, comparison, needed, saved_days, start_of, surplus_shares
from wi_stage_costs_index import load_records
from wi_stage_costs_lane import _bucket, _put_tokens, _role_key, _seconds, _with_total, lane_costs, review_reruns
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
    _STAGES,
    _TOKEN_KEYS,
    _WI_NAME,
    Adoptions,
    Settled,
    _add,
    _cached,
    _children,
    _created_key,
    _integration_key,
    _iso,
    _non_cache,
    _RecordSources,
    _Session,
    _total,
    _Turn,
    _Usage,
    lane_chain,
    lanes_of,
    load_registry,
)

_ORCHESTRATOR_STAGE = "オーケストレーター"
_LAUNCHER_OTHER = "オーケストレーター配下のその他"
_ELSEWHERE = "この場所に会話の記録がないレーン（別の場所など）"
_UNREAD = "この場所のレーンだが、渡した担当を特定できない（出力切れなど）"
_NAMED = "その他（レーンの記録はなく、この場所のレーンの会話に一覧の表示などで名前が出る）"
_NO_LANE = "その他（レーンの記録がない）"
_OUTSIDE_PERIOD = "期間の外に取り込んだレーン"
_MODES = {"supervisor": "llm-orchestrator", "scheduler": "scheduler", "root": "previous-orchestrator"}
_PROCESSED_AT = re.compile(r"^- 処理日時: (\S+)$", re.MULTILINE)
_ATTRIBUTION_BEFORE = datetime.timedelta(hours=3)
_ATTRIBUTION_AFTER = datetime.timedelta(minutes=10)


def _homes(args: argparse.Namespace, *, indexed: bool = False) -> _RecordSources:
    return _RecordSources(
        args.codex_home or host_homes.codex_home(),
        args.claude_home or host_homes.claude_config_dir(),
        args.state_dir,
        indexed=indexed,
    )


def _read_state(path: pathlib.Path, label: str, warnings: list[str], absent: str) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        warnings.append(f"{label}が無い: {path}。この方式のレーンとオーケストレーターを区別できない。次の操作: {absent}")
        return {}
    except (OSError, ValueError) as error:
        raise ValueError(f"{label}を読めない: {path}（{error}）") from error
    if not isinstance(raw, dict):
        raise ValueError(f"{label}がJSONのオブジェクトではない: {path}")
    return raw


def lane_instances(
    sessions: dict[str, _Session],
    homes: _RecordSources,
    cache: dict[str, _Usage],
    only: str | None = None,
    adoptions: Adoptions | None = None,
) -> list[dict[str, Any]]:
    """レーン担当を所有登録（なければ交代の列）ごとにまとめ、取り込みを区切りとしてレーンの1回分に分ける。

    同じレーン識別子は取り込みと削除の後に別の割当で作り直されるため、取り込みまでの担当を1回分とする。
    交代と担当の起動し直しは同じ所有登録を受け取るため、同じ1回分に入る。
    `only`を渡すと、その担当と同じまとまりの記録だけを読む。 pyfltr: allow-comment(判断の理由)
    """

    def group_key(item: _Session) -> str:
        head = sessions.get(lane_chain(sessions, item.session_id)[0], item)
        return head.registration or item.registration or head.session_id

    target = sessions.get(only) if only else None
    wanted = group_key(target) if target else None
    groups: dict[str, list[_Session]] = collections.defaultdict(list)
    for item in sessions.values():
        if item.role == _LANE_ROLE and (wanted is None or group_key(item) == wanted):
            groups[group_key(item)].append(item)
    settled: dict[str, list[str]] = collections.defaultdict(list)
    for name, record in (adoptions or {}).items():
        for lane in record.lanes:
            settled[lane].append(name)
    instances: list[dict[str, Any]] = []
    for key, items in sorted(groups.items()):
        current: list[str] = []
        items.sort(key=_created_key)
        for item in items:
            _cached(cache, item.session_id, homes).settle_handoffs(adoptions or {})
        lane = pathlib.PurePath(key).stem
        _recover_integrations(lane, items, {name: (adoptions or {})[name] for name in settled[lane]}, cache)
        for item in items:
            current.append(item.session_id)
            if events := cache[item.session_id].integrations:
                instances.append({"registration": key, "sessions": current, "integrations": events})
                current = []
        if current:
            instances.append({"registration": key, "sessions": current, "integrations": []})
    return instances


def _recover_integrations(lane: str, items: list[_Session], settled: Adoptions, cache: dict[str, _Usage]) -> None:
    """会話の`atk lane submit`の出力が切れていて読めない取り込みを、WIに残る記録から補う。

    取り込みは、処置の時より前に始まり、そのWIに触れた最後の担当に付ける。
    同じWIのレーンは別の場所でも作り直されるため、触れた担当がなければ付けない。 pyfltr: allow-comment(判断の理由)
    """
    known = {name for item in items for event in cache[item.session_id].integrations for name in event["wis"]}
    missing: dict[str, dict[str, Settled]] = collections.defaultdict(dict)
    for name, record in settled.items():
        if name not in known:
            handed = record.branch is not None and record.branch.startswith(f"handoff/{lane}-")
            missing[record.branch if handed and record.branch else name][name] = record
    for source, found in missing.items():
        at = max(record.at for record in found.values())
        for item in reversed(items):
            usage = cache[item.session_id]
            if _created_key(item)[0] <= at and not usage.mentions.isdisjoint(found):
                event = {"at": at, "lane": lane, "source": source, "wis": sorted(found)}
                usage.integrations.append(event if source in found else {**event, "handed": sorted(found)})
                usage.integrations.sort(key=_integration_key)
                break


def processed_wis(
    wi_dir: pathlib.Path,
    since: datetime.datetime,
    until: datetime.datetime,
    adoptions: Adoptions | None = None,
) -> list[dict[str, Any]]:
    """採用か不採用にした作業項目。束ねた代表は、費用を取り込みへ分けるために残し、`counted`で採用の件数から外す。

    `adoptions`には、期間によらず、渡したブランチを持つ採用と、レーンの識別子が残る処置を入れる。
    期間より前の取り込みも、同じ登録を使うレーンの1回分を分ける区切りになるためである。
    pyfltr: allow-comment(判断の理由)
    """
    found = []
    adopted: dict[str, dict[str, Any]] = {}
    for path in sorted(wi_dir.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError, UnicodeError:
            continue
        if re.search(r"^type: uwi$", text.partition("\n---\n")[0], re.MULTILINE):
            continue
        state = re.search(r"^state: (\S+)$", text, re.MULTILINE)
        stamps = _PROCESSED_AT.findall(text)
        at = display_time.parse_or_utc(stamps[-1]) if stamps else None
        if state is None or state[1] not in {"adopted", "rejected"} or at is None:
            continue
        lanes: frozenset[str] = frozenset()
        if adoptions is not None:
            header = wi_frontmatter.parse_frontmatter(text) if "\nmerge_branch:" in text and state[1] == "adopted" else None
            handed = header[0]["merge_branch"] if header and wi_frontmatter.has_merge_branch(header[0]) else None
            lanes = lanes_of(handed, text)
            if handed or lanes:
                adoptions[path.name] = Settled(handed, at, lanes)
        if since - _ATTRIBUTION_BEFORE <= at <= until + _ATTRIBUTION_BEFORE:
            repo = re.search(r"^target_repo: (\S+)$", text, re.MULTILINE)
            parsed = wi_frontmatter.parse_frontmatter(text)
            if parsed is not None and wi_frontmatter.is_observation(parsed[0]):
                continue
            branch = parsed[0]["merge_branch"] if parsed and wi_frontmatter.has_merge_branch(parsed[0]) else None
            if state[1] == "adopted":
                adopted[path.name] = parsed[0] if parsed is not None else {}
            found.append(
                {
                    "name": path.name,
                    "state": state[1],
                    "at": at,
                    "repo": repo[1] if repo else None,
                    "branch": branch,
                    "merge": branch is not None,
                    "lanes": lanes,
                }
            )
    counted = wi_frontmatter.counted_adoptions(adopted, bundle_origins.read(wi_dir, adopted))
    for wi in found:
        wi["counted"] = wi["name"] in counted
    return found


def _mentioned(instance: dict[str, Any], sessions: dict[str, _Session], cache: dict[str, _Usage]) -> set[str]:
    names: set[str] = set()
    for session_id in instance["sessions"]:
        item = sessions.get(session_id)
        for prompt in item.prompts if item else []:
            names.update(_WI_NAME.findall(prompt))
        names.update(cache[session_id].mentions)
    return names


def unassigned_reasons(
    left: list[dict[str, Any]],
    instances: list[dict[str, Any]],
    sessions: dict[str, _Session],
    cache: dict[str, _Usage],
) -> dict[str, str]:
    """どのレーンにも付かないWIの理由。`instances`には、期間によらず、この場所の全てのレーンを渡す。
    pyfltr: allow-comment(判断の理由)
    """
    here = {pathlib.PurePath(instance["registration"]).stem for instance in instances}
    mentioned = {name for instance in instances for name in _mentioned(instance, sessions, cache)}
    return {
        wi["name"]: _ELSEWHERE
        if wi["lanes"] and wi["lanes"].isdisjoint(here)
        else _UNREAD
        if wi["lanes"]
        else _NAMED
        if wi["name"] in mentioned
        else _NO_LANE
        for wi in left
    }


def assign_wis(
    instances: list[dict[str, Any]],
    wis: list[dict[str, Any]],
    sessions: dict[str, _Session],
    cache: dict[str, _Usage],
) -> list[dict[str, Any]]:
    """処理したWIを、1件につき1つのレーンの1回分へ割り当てる。

    取り込みの出力の`processed_wis`にあるWIは、そのレーンへ付ける（複数のレーンにあれば最後に取り込んだレーン）。
    残りは、会話か登録でそのWIに触れ、処理日時から取り込みまでの差が最も小さいレーンへ付ける。
    WIに処理したレーンの記録があれば、その中から選ぶ。
    ブランチで渡したレーンは渡したWIが確かなので、触れただけのWIを付けない。
    割り当てられないWIは返り値に残す。 pyfltr: allow-comment(判断の理由)
    """
    owner: dict[str, tuple[datetime.datetime, int]] = {}
    for index, instance in enumerate(instances):
        for event in instance["integrations"]:
            at = event["at"] or datetime.datetime.min.replace(tzinfo=datetime.UTC)
            for name in event["wis"]:
                if name not in owner or owner[name][0] < at:
                    owner[name] = (at, index)
    mentioned = [_mentioned(instance, sessions, cache) for instance in instances]
    left = []
    for wi in wis:
        if wi["name"] in owner:
            continue
        candidates = [
            (event["at"] - wi["at"], index)
            for index, instance in enumerate(instances)
            if wi["name"] in mentioned[index]
            and (not wi["lanes"] or pathlib.PurePath(instance["registration"]).stem in wi["lanes"])
            for event in instance["integrations"]
            if "handed" not in event
            and event["at"] is not None
            and -_ATTRIBUTION_AFTER <= event["at"] - wi["at"] <= _ATTRIBUTION_BEFORE
        ]
        if candidates:
            owner[wi["name"]] = (wi["at"], min(candidates)[1])
        else:
            left.append(wi)
    for instance in instances:
        instance["assigned_wis"] = set()
    for name, (_, index) in owner.items():
        instances[index]["assigned_wis"].add(name)
    return left


def _mode(launcher: str | None, supervisor_id: str | None, scheduler_id: str | None) -> str:
    if supervisor_id and launcher == supervisor_id:
        return _MODES["supervisor"]
    if scheduler_id and launcher == scheduler_id:
        return _MODES["scheduler"]
    return _MODES["root"]


def launcher_costs(
    launcher: str,
    sessions: dict[str, _Session],
    excluded: set[str],
    period: tuple[datetime.datetime, datetime.datetime],
    homes: _RecordSources,
    cache: dict[str, _Usage],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, Any]]:
    """レーンを起動した主体が直接起動した、レーン担当以外の担当（公開、WIの登録、回復・検収など）の期間内の消費。

    子孫は直下の担当の工程へ含める。母集団に入らなかったレーン担当（取り込みに至らないか期間外に取り込み）は、工程へ含めず別に返す。
    pyfltr: allow-comment(判断の理由)
    """
    children = _children(sessions)
    stages: dict[str, dict[str, Any]] = collections.defaultdict(_bucket)
    roles: dict[str, dict[str, Any]] = collections.defaultdict(_bucket)
    outside = _bucket()
    for child in children.get(launcher, []):
        if child.session_id in excluded:
            continue
        lane = child.role == _LANE_ROLE
        bucket = outside if lane else stages[_STAGES.get(child.role or "", _LAUNCHER_OTHER)]
        pending = [child]
        while pending:
            item = pending.pop()
            usage = _cached(cache, item.session_id, homes)
            tokens = usage.tokens(*period)
            if _total(tokens):
                turns = _period_turns(usage, period)
                for target in (bucket,) if lane else (bucket, roles[_role_key(item)]):
                    _put_tokens(target, item.session_id, tokens, _seconds(turns))
                    target["turns"] += len(turns)
            pending.extend(children.get(item.session_id, []))
    return stages, roles, outside


def _period_turns(usage: _Usage, period: tuple[datetime.datetime, datetime.datetime]) -> list[_Turn]:
    since, until = period
    return [turn for turn in usage.turns if _total(turn.tokens) and turn.started_at and since <= turn.started_at <= until]


def orchestrator_costs(
    entries: list[tuple[str, dict[str, Any]]],
    period: tuple[datetime.datetime, datetime.datetime],
    homes: _RecordSources,
    cache: dict[str, _Usage],
) -> dict[str, Any]:
    """オーケストレーターの期間内のトークン、起こされた回数（ターン）と、交代後の最初のターンの消費を集計する。

    最初のターンのうち交代で生じた分は、同じオーケストレーターの後のターンの中央値を引いた値を下限、最初のターン全体を上限とする。
    pyfltr: allow-comment(判断の理由)
    """
    since, until = period
    rows = []
    total = dict.fromkeys(_TOKEN_KEYS, 0)
    reasons: collections.Counter[str] = collections.Counter()
    first_upper = first_lower = wakes = 0
    seconds = 0.0
    for session_id, entry in entries:
        usage = _cached(cache, session_id, homes)
        tokens = usage.tokens(since, until)
        if not _total(tokens):
            continue
        _add(total, tokens)
        reasons[str(entry.get("reason"))] += 1
        turns = _period_turns(usage, period)
        wakes += len(turns)
        seconds += _seconds(turns)
        first = _non_cache(turns[0].tokens) if turns else 0
        later = [_non_cache(turn.tokens) for turn in turns[1:]]
        typical = int(statistics.median(later)) if later else 0
        first_upper += first
        first_lower += max(first - typical, 0)
        rows.append(
            {
                "generation": entry.get("generation"),
                "session_id": session_id,
                "reason": entry.get("reason"),
                "turns": len(turns),
                "total_tokens": _total(tokens),
                "non_cache_tokens": _non_cache(tokens),
                "first_turn_non_cache_tokens": first,
                "later_turn_median_non_cache_tokens": typical,
                "first_turn_seconds": _seconds(turns[:1]),
            }
        )
    return {
        "generations": rows,
        "rotation_reasons": dict(reasons),
        "wakes": wakes,
        "seconds": round(seconds, 1),
        "tokens": total,
        "total_tokens": _total(total),
        "non_cache_tokens": _non_cache(total),
        "first_turn_non_cache_upper": first_upper,
        "first_turn_non_cache_lower": first_lower,
    }


def _merge_stage(target: dict[str, Any], value: dict[str, Any]) -> None:
    _add(target["tokens"], value["tokens"])
    target["seconds"] = round(target["seconds"] + value["seconds"], 1)
    target["turns"] += value["turns"]
    target["sessions"].extend(value["sessions"])
    for key in ("count", "utf8_bytes"):
        target["rereads"][key] += value.get("rereads", {}).get(key, 0)


def _view(bucket: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in _with_total(bucket).items() if key != "sessions"}


def _summarize(
    lanes: list[dict[str, Any]],
    extra: dict[str, dict[str, Any]],
    extra_roles: dict[str, dict[str, Any]],
    orchestrators: dict[str, Any] | None,
) -> dict[str, Any]:
    stages: dict[str, dict[str, Any]] = collections.defaultdict(_bucket)
    rounds: dict[str, dict[str, dict[str, Any]]] = collections.defaultdict(lambda: collections.defaultdict(_bucket))
    roles: dict[str, dict[str, Any]] = collections.defaultdict(_bucket)
    prompts: collections.Counter[str] = collections.Counter()
    reviews: list[dict[str, Any]] = []
    max_rounds: collections.Counter[int] = collections.Counter()
    for lane in lanes:
        for name, value in lane["stages"].items():
            _merge_stage(stages[name], value)
        for name, items in lane["rounds"].items():
            for number, value in items.items():
                _merge_stage(rounds[name][number], value)
        for name, value in lane["roles"].items():
            _merge_stage(roles[name], value)
        prompts.update(lane["review_prompts"])
        reviews.extend(dict(review, lane=lane["lane_sessions"][0]) for review in lane["reviews"])
        max_rounds[max((int(number) for number in lane["rounds"].get("実行レビュー", {})), default=0)] += 1
    for name, value in extra.items():
        _merge_stage(stages[name], value)
    for name, value in extra_roles.items():
        _merge_stage(roles[name], value)
    if orchestrators is not None:
        for bucket in (stages[_ORCHESTRATOR_STAGE], roles[_ORCHESTRATOR_STAGE]):
            _add(bucket["tokens"], orchestrators["tokens"])
            bucket["turns"] += orchestrators["wakes"]
            bucket["seconds"] = round(bucket["seconds"] + orchestrators["seconds"], 1)
            bucket["sessions"].extend(row["session_id"] for row in orchestrators["generations"])
    wis = len({name for lane in lanes for name in lane["wis"]})
    totals = {name: _view(value) for name, value in stages.items()}
    return {
        "lanes": len(lanes),
        "wis": wis,
        "lanes_without_wis": sum(1 for lane in lanes if not lane["wis"]),
        "delegated_sessions": sum(lane["delegated_sessions"] for lane in lanes),
        "stages": totals,
        "per_wi": {
            name: {
                "total_tokens": round(value["total_tokens"] / wis),
                "non_cache_tokens": round(value["non_cache_tokens"] / wis),
            }
            for name, value in totals.items()
        }
        if wis
        else None,
        "rounds": {
            name: {number: _view(value) for number, value in sorted(items.items(), key=lambda pair: int(pair[0]))}
            for name, items in rounds.items()
        },
        "roles": {name: _view(value) for name, value in sorted(roles.items(), key=lambda pair: -_total(pair[1]["tokens"]))},
        "max_exec_review_round_per_lane": dict(sorted(max_rounds.items())),
        "review_prompts": dict(prompts),
        "review_reruns": review_reruns(reviews),
    }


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
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND", help="`lane`か`period`。")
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
    """日ごとの費用の記録と、比べる日（最後に終わった日）。 pyfltr: allow-comment(判断の理由)"""

    def price(day: datetime.date) -> dict[str, Any]:
        since, until = start_of(day), start_of(day + datetime.timedelta(days=1))
        one = {**vars(args), "since": since, "until": until, "table": True, "summary": False, "private_notes": None}
        one["index_prefix"] = "daily-"
        return period_costs(argparse.Namespace(**one))["api_cost"]

    return saved_days(args.state_dir, args.until, price), args.until.astimezone().date() - datetime.timedelta(days=1)


def _comparison(args: argparse.Namespace, places: list[dict[str, Any]], days: dict[str, Any], last: datetime.date) -> str:
    if args.wi_dir is None:
        return ""
    oldest = compared_days(last)[1][-1]
    processed = processed_wis(args.wi_dir, start_of(oldest), start_of(last + datetime.timedelta(days=1)))
    by_place = {args.host: days, **{place["host"]: place.get("daily", {}) for place in places if place["host"] != args.host}}
    costs = comparison(by_place, adoptions_by_day(processed, args.wi_dir), last)
    return "\n".join(["", "", *costs, *quality_table(args.wi_dir, processed, last)])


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
    if args.command == "period" and args.wi_dir is None:
        args.wi_dir = args.private_notes or (private_notes.default_private_notes() if args.state_dir is None else None)
    args.state_dir = args.state_dir or _state_paths.state_dir()
    days: dict[str, Any] = {}
    last = datetime.date.max
    try:
        if args.command == "lane":
            result: dict[str, Any] = {"kind": "wi-stage-costs-lane", "lanes": _requested_lanes(args)}
        else:
            args.supervisor_dir = args.supervisor_dir or args.state_dir / "process-loop" / "supervisor"
            args.scheduler_state = args.scheduler_state or args.state_dir / "process-loop" / "state.json"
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
        print(table + _comparison(args, places, days, last))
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
