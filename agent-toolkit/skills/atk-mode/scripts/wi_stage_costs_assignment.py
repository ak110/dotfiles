"""取り込みと作業項目をレーンへ割り当て、レーンを起動した主体の利用量を工程別に分ける。 pyfltr: allow-comment(判断の理由)"""

from __future__ import annotations

import collections
import datetime
import json
import pathlib
import re
import statistics
from typing import Any

from agent_toolkit._atk.wi import bundle_origins
from agent_toolkit._atk.wi import frontmatter as wi_frontmatter
from agent_toolkit._common import display_time
from wi_stage_costs_lane import _bucket, _put_tokens, _role_key, _seconds, _with_total, review_reruns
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
    _non_cache,
    _RecordSources,
    _Session,
    _total,
    _Turn,
    _Usage,
    lane_chain,
    lanes_of,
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
