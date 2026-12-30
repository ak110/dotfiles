"""wi-stage-costsの、レーンの1回分を工程・役割・ラウンド別に分ける集計と、レビューのやり直しの突き合わせ。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import collections
import datetime
import re
from typing import Any

from agent_toolkit._common import renamed_fields
from wi_stage_costs_records import (
    _LANE_PREFIX,
    _LANE_ROLE,
    _PREMISE_KEYS,
    _REVIEW_INPUT_KEYS,
    _REVIEW_ROLES,
    _STAGES,
    _TOKEN_KEYS,
    _add,
    _cached,
    _children,
    _iso,
    _non_cache,
    _RecordSources,
    _Session,
    _total,
    _Turn,
    _turn_inputs,
    _Usage,
    read_usage,
)

_LANE_UNKNOWN = "レーン担当（区切り不明）"
_LANE_REVIEW_SPAN = "最初から最後のレビューまでの作業（指摘の修正、別のWIの実装、CI待ちなど）"
_LANE_OTHER = "その他の委譲"
_GAP_LIMIT_SECONDS = 600.0
_RE_REVIEW = re.compile(
    r"再レビュー|レビューを(?:依頼|お願い)|レビュー\s*第\s*[0-9]+\s*(?:回|ラウンド)|第\s*[0-9]+\s*(?:回|ラウンド)の(?:再|実行|ユーザビリティ|UI/UX)?レビュー"
    r"|実行レビュー(?:の依頼|して(?:ください|ほしい))|(?:(?<![A-Za-z0-9_])round|ラウンド)\s*[0-9]+\s*(?:として|の依頼)|^\s*(?:round|ラウンド)\s*[0-9]+\s*[（(:：]"
)
_ROUND_NUMBER = re.compile(r"第\s*([0-9]+)\s*(?:回|ラウンド)|(?:(?<![A-Za-z0-9_])round|ラウンド)\s*([0-9]+)")
_CORRECTION = re.compile(r"訂正|誤り|追記")
_ROUND_HEAD = re.compile(r"第\s*[0-9]+\s*(?:回|ラウンド)の(?:固定|対象)HEAD")
_MATCH_CHARS = 120


def _seconds(turns: list[_Turn]) -> float:
    spans = [(turn.last_at - turn.first_at).total_seconds() for turn in turns if turn.first_at and turn.last_at]
    return round(sum(spans), 1)


def _bucket() -> dict[str, Any]:
    return {
        "tokens": dict.fromkeys(_TOKEN_KEYS, 0),
        "seconds": 0.0,
        "sessions": [],
        "turns": 0,
        "rereads": {"count": 0, "utf8_bytes": 0},
    }


def _put(bucket: dict[str, Any], session_id: str, turns: list[_Turn], usage: _Usage | None = None) -> None:
    for turn in turns:
        _add(bucket["tokens"], turn.tokens)
    bucket["seconds"] = round(bucket["seconds"] + _seconds(turns), 1)
    bucket["turns"] += len(turns)
    if session_id not in bucket["sessions"]:
        bucket["sessions"].append(session_id)
        if usage is not None:
            _put_rereads(bucket, usage.rereads)


def _put_rereads(bucket: dict[str, Any], rereads: list[tuple[datetime.datetime | None, int]]) -> None:
    bucket["rereads"]["count"] += len(rereads)
    bucket["rereads"]["utf8_bytes"] += sum(size for _, size in rereads)


def _put_tokens(bucket: dict[str, Any], session_id: str, tokens: dict[str, int], seconds: float) -> None:
    _add(bucket["tokens"], tokens)
    bucket["seconds"] = round(bucket["seconds"] + seconds, 1)
    if session_id not in bucket["sessions"]:
        bucket["sessions"].append(session_id)


def _role_key(item: _Session) -> str:
    return item.role or f"label:{_LANE_PREFIX.sub('', item.label) or '不明'}"


def _match_turns(prompts: list[str], turns: list[_Turn]) -> tuple[dict[int, int], list[int], list[int]]:
    """指示を、その本文を`user`の発言に含むターンへ順に対応付ける。

    ターンで最初に見つかった指示はそのターンを始めた指示、同じターンで後に見つかった指示は実行中のターンへの追送とする。
    最初の指示が見つからなければ、消費のある最初のターンを始めた指示とする。
    返り値は、ターンの番号から始めた指示の番号への対応、追送の指示の番号、見つからない指示の番号。
    pyfltr: allow-comment(判断の理由)
    """
    started: dict[int, int] = {}
    steered: list[int] = []
    missing: list[int] = []
    used: set[tuple[int, int]] = set()
    position = 0
    for index, prompt in enumerate(prompts):
        needle = " ".join(prompt.split())[:_MATCH_CHARS]
        hit = next(
            (
                (number, offset)
                for number in range(position, len(turns))
                for offset, text in enumerate(turns[number].texts)
                if needle and needle in text and (number, offset) not in used
            ),
            None,
        )
        if hit is None:
            if index == 0 and (first := next((n for n, turn in enumerate(turns) if _total(turn.tokens)), None)) is not None:
                started[first] = 0
                position = first
            else:
                missing.append(index)
            continue
        number, _ = hit
        used.add(hit)
        if number not in started:
            started[number] = index
        else:
            steered.append(index)
        position = number
    return started, steered, missing


_ReviewSpan = tuple[datetime.datetime, datetime.datetime] | None


def _requested_round(prompt: str, inputs: dict[str, str], previous: dict[str, str]) -> int | None:
    """`round:`の行を持たずターンを始めた継続の指示が再レビューの依頼なら、本文の回数（読めなければ0）を返す。

    依頼の語（再レビュー、レビューの依頼、レビュー第N回、ラウンドNとして・ラウンドNの依頼など）を持つ指示を依頼とする。
    訂正・追記の語を持たずに新しい`対象HEAD`（`対象HEAD:`の行、または「第N回の固定HEAD」）を渡した指示も依頼とする。
    どちらでもない指示（訂正・回答・追記）はNoneを返す。 pyfltr: allow-comment(判断の理由)
    """
    if "round" in inputs:
        return None
    correction = _CORRECTION.search(prompt) is not None
    new_head = (
        "対象HEAD" in inputs and "対象HEAD引継ぎ" not in inputs and inputs["対象HEAD"] != previous.get("対象HEAD")
    ) or _ROUND_HEAD.search(prompt) is not None
    if not _RE_REVIEW.search(prompt) and (correction or not new_head):
        return None
    found = _ROUND_NUMBER.search(prompt)
    return int(found[1] or found[2]) if found else 0


def _lane_phase(at: datetime.datetime | None, markers: list[tuple[datetime.datetime, str]], reviews: _ReviewSpan) -> str:
    plans = [stamp for stamp, phase in markers if phase == "plan_ready"]
    readies = [stamp for stamp, phase in markers if phase == "integration_ready"]
    if at is None or (not readies and reviews is None):
        return _LANE_UNKNOWN
    end = readies[-1] if readies else reviews[1] if reviews else None
    if end is not None and at > end:
        return "取り込み"
    if reviews is not None and at >= reviews[0]:
        return _LANE_REVIEW_SPAN
    if not plans:
        return "計画・実装・セルフレビュー"
    return "計画" if at <= plans[0] else "実装・セルフレビュー"


def _split_lane(
    session_id: str,
    usage: _Usage,
    markers: list[tuple[datetime.datetime, str]],
    reviews: _ReviewSpan,
    stages: dict[str, dict[str, Any]],
) -> None:
    previous: datetime.datetime | None = None
    for at, tokens in usage.points:
        gap = (at - previous).total_seconds() if at and previous else 0.0
        seconds = gap if 0 <= gap <= _GAP_LIMIT_SECONDS else 0.0
        _put_tokens(stages[_lane_phase(at, markers, reviews)], session_id, tokens, seconds)
        previous = at or previous
    for turn in usage.turns:
        stages[_lane_phase(turn.first_at or turn.started_at, markers, reviews)]["turns"] += 1
    for at, size in usage.rereads:
        _put_rereads(stages[_lane_phase(at, markers, reviews)], [(at, size)])


def lane_costs(
    sessions: dict[str, _Session],
    chain: list[str],
    homes: _RecordSources,
    usage_cache: dict[str, _Usage],
) -> dict[str, Any]:
    def usage(session_id: str) -> _Usage:
        current = _cached(usage_cache, session_id, homes)
        if current.historical:
            # 期間中に取り込んだレーンでは、期間前に交代した担当とその子も全工程を数える。 pyfltr: allow-comment(判断の理由)
            complete = read_usage(session_id, homes)
            usage_cache[session_id] = complete
            complete.integrations = current.integrations
            return complete
        return current

    children = _children(sessions)
    stages: dict[str, dict[str, Any]] = collections.defaultdict(_bucket)
    rounds: dict[str, dict[int, dict[str, Any]]] = collections.defaultdict(lambda: collections.defaultdict(_bucket))
    roles: dict[str, dict[str, Any]] = collections.defaultdict(_bucket)
    unmeasured: list[dict[str, str | None]] = []
    reviews: list[dict[str, Any]] = []
    prompts = {
        "starts": 0,
        "rounds_from_text": 0,
        "rounds_inferred": 0,
        "followup_turns": 0,
        "steered": 0,
        "unmatched": 0,
        "turns_without_prompt": 0,
    }
    delegated = 0
    markers = sorted(marker for session_id in chain for marker in usage(session_id).markers)
    review_children = [
        child for lane_session in chain for child in children.get(lane_session, []) if child.role in _REVIEW_ROLES
    ]
    starts = [child.created_at for child in review_children if child.created_at]
    ends = [turn.last_at for child in review_children for turn in usage(child.session_id).turns if turn.last_at]
    review_span: _ReviewSpan = (min(starts), max([*ends, *starts])) if starts else None

    def visit(item: _Session, stage: str, owner: list[tuple[datetime.datetime | None, int]] | None) -> None:
        nonlocal delegated
        measured = usage(item.session_id)
        if not measured.turns:
            unmeasured.append({"session_id": item.session_id, "role": item.role, "engine": item.engine})
        _put(stages[stage], item.session_id, measured.turns, measured)
        _put(roles[_role_key(item)], item.session_id, measured.turns, measured)
        if owner:
            created = item.created_at
            number = max((value for start, value in owner if start and created and start <= created), default=owner[0][1])
            _put(rounds[stage][number], item.session_id, measured.turns)
        for child in children.get(item.session_id, []):
            delegated += 1
            visit(child, stage, owner)

    def visit_review(child: _Session, stage: str, lane_session: str) -> None:
        nonlocal delegated
        child_usage = usage(child.session_id)
        inputs = _turn_inputs(child.prompts)
        started, steered, missing = _match_turns(child.prompts, child_usage.turns)
        prompts["steered"] += len(steered)
        prompts["unmatched"] += len(missing)
        current_round = 1
        owner: list[tuple[datetime.datetime | None, int]] = []
        review: dict[str, Any] | None = None
        for number, turn in enumerate(child_usage.turns):
            index = started.get(number)
            requested = _requested_round(child.prompts[index], inputs[index], inputs[index - 1]) if index else None
            if index is not None and inputs[index].get("round", "").isdigit():
                current_round = int(inputs[index]["round"])
            elif requested is not None:
                current_round = requested or current_round + 1
                prompts["rounds_from_text" if requested else "rounds_inferred"] += 1
            if index is not None and (index == 0 or "round" in inputs[index] or requested is not None):
                prompts["starts"] += 1
                review = {
                    "lane_session": lane_session,
                    "session_id": child.session_id,
                    "turn": number + 1,
                    "prompt": index + 1,
                    "role": child.role,
                    "round": current_round,
                    "inputs": {key: value for key, value in inputs[index].items() if key in _REVIEW_INPUT_KEYS},
                    "tokens": dict.fromkeys(_TOKEN_KEYS, 0),
                }
                reviews.append(review)
            elif index is not None:
                prompts["followup_turns"] += 1
            elif _total(turn.tokens) and review is not None:
                prompts["turns_without_prompt"] += 1
            if review is not None:
                _add(review["tokens"], turn.tokens)
            owner.append((turn.started_at, current_round))
            _put(rounds[stage][current_round], child.session_id, [turn])
        _put(stages[stage], child.session_id, child_usage.turns, child_usage)
        _put(roles[_role_key(child)], child.session_id, child_usage.turns, child_usage)
        if not child_usage.turns:
            unmeasured.append({"session_id": child.session_id, "role": child.role, "engine": child.engine})
        for grandchild in children.get(child.session_id, []):
            delegated += 1
            visit(grandchild, stage, owner or [(None, 1)])

    for lane_session in chain:
        item = sessions.get(lane_session)
        measured = usage(lane_session)
        if item is None or not measured.turns:
            unmeasured.append({"session_id": lane_session, "role": _LANE_ROLE, "engine": item.engine if item else None})
        _split_lane(lane_session, measured, markers, review_span, stages)
        _put(roles[_LANE_ROLE], lane_session, measured.turns, measured)
        for child in children.get(lane_session, []):
            delegated += 1
            stage = _STAGES.get(child.role or "", _LANE_OTHER)
            if child.role in _REVIEW_ROLES:
                visit_review(child, stage, lane_session)
            else:
                visit(child, stage, None)
    integrated = [entry for lane_session in chain for entry in usage(lane_session).integrations]
    head = sessions.get(chain[0]) if chain else None
    return {
        "lane_sessions": chain,
        "label": head.label if head else None,
        "launcher": head.launcher if head else None,
        "launched_at": _iso(head.created_at) if head else None,
        "integrations": [dict(entry, at=_iso(entry["at"])) for entry in integrated],
        "wis": sorted({name for entry in integrated for name in entry["wis"]}),
        "delegated_sessions": delegated,
        "stages": {name: _with_total(value) for name, value in stages.items()},
        "rounds": {
            name: {str(key): _with_total(value) for key, value in sorted(items.items())} for name, items in rounds.items()
        },
        "roles": {name: _with_total(value) for name, value in roles.items()},
        "review_prompts": prompts,
        "reviews": reviews,
        "unmeasured_sessions": unmeasured,
    }


def _with_total(bucket: dict[str, Any]) -> dict[str, Any]:
    return dict(
        bucket,
        total_tokens=_total(bucket["tokens"]),
        non_cache_tokens=_non_cache(bucket["tokens"]),
        session_count=len(bucket["sessions"]),
    )


def review_reruns(reviews: list[dict[str, Any]]) -> dict[str, Any]:
    """レビューの起動（最初の指示と再レビューの指示が始めたターン）を評価対象と評価前提で突き合わせ、やり直しを数える。

    同じレーン・役割・種類と系統・`対象HEAD`・評価前提の2回目以降を、やり直しとする。
    同じ会話の継続は`repeated_same_owner`、別の会話からの起動は`repeated_after_rotation`に分ける。
    `対象HEAD`がないか継続で省かれた起動は対応付けられないため、未測定として別に数える。
    各起動の消費は、その起動から次の起動までの同じ担当のターンの合計である。 pyfltr: allow-comment(判断の理由)
    """
    seen: dict[tuple[Any, ...], dict[str, Any]] = {}
    heads: set[tuple[str, str, str]] = set()
    result: dict[str, Any] = {"starts": len(reviews)}
    names = ("unmatched", "repeated_same_owner", "repeated_after_rotation", "required_same_head")
    for name in names:
        result[name] = {"count": 0, "tokens": dict.fromkeys(_TOKEN_KEYS, 0), "samples": []}
    for review in reviews:
        inputs = review["inputs"]
        head = inputs.get("対象HEAD", "")
        if not re.fullmatch(r"[0-9a-f]{7,64}", head) or inputs.get("対象HEAD引継ぎ"):
            bucket = result["unmatched"]
        else:
            track = (inputs.get("レビュー種別", ""), inputs.get("レビュー基準", ""))
            premise = tuple(renamed_fields.value(inputs, key) or "" for key in _PREMISE_KEYS)
            key = (review["lane"], review["role"], track, head, premise)
            head_key = (review["lane"], review["role"] or "", head)
            first = seen.get(key)
            if first is not None:
                same = first["session_id"] == review["session_id"]
                bucket = result["repeated_same_owner" if same else "repeated_after_rotation"]
            elif head_key in heads:
                seen[key] = review
                bucket = result["required_same_head"]
            else:
                seen[key] = review
                heads.add(head_key)
                continue
        counted: dict[str, Any] = bucket
        counted["count"] += 1
        _add(counted["tokens"], review["tokens"])
        if len(counted["samples"]) < 20:
            counted["samples"].append(f"{review['session_id']}#{review['turn']}")
    for name in names:
        result[name]["total_tokens"] = _total(result[name]["tokens"])
    return result
