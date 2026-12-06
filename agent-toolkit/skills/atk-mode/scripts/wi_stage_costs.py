"""process-wiのレーンと統括の利用量を、工程・役割・round別に集計する。

`lane`はレーン担当のIDから、`period`は期間に統合を終えたレーンの全てと統括から集計する。
担当の木と役割は`agents_server`の登録記録（`launcher_session_id`・`task_role`・`label`・`handoff_successor`）、
トークンは各担当のセッション記録（Claude Codeのtranscript、Codexのrollout）から取る。
pyfltr: allow-comment
"""

from __future__ import annotations

import argparse
import collections
import dataclasses
import datetime
import json
import pathlib
import re
import sys
from typing import Any

from agent_toolkit._common import host_homes, session_record_paths
from agent_toolkit._common import state_paths as _state_paths
from agent_toolkit._common.session_record_data import _load_records, _Record, _record_timestamp
from session_evidence_stats import _codex_normalized_tokens, _codex_token_usages, _latest_claude_usages

_TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
_LANE_ROLE = "exec"
_REVIEW_ROLES = ("exec-review", "usability-review")
_STAGES = {
    "exec": "レーン担当",
    "plan-review": "計画",
    "reader-fit-review": "セルフレビュー",
    "similar-review": "セルフレビュー",
    "bulk-replace-review": "セルフレビュー",
    "exec-review": "実行レビュー",
    "usability-review": "ユーザビリティレビュー",
    "lane-integration": "統合",
    "publication": "公開とCI修正",
    "add-wi": "WIの登録",
    "wi-draft-review": "WIの登録",
}
"""レーン担当の直下の担当の役割から工程を決める。孫以下の担当は直下の担当の工程とroundへ含める。

レーン担当の本体は計画・実装・セルフレビューの手順と統合のコマンドを同じ会話で行うため、`レーン担当`として1つに数える。
pyfltr: allow-comment
"""
_KNOWN_ROLES = tuple(sorted(_STAGES, key=len, reverse=True))
_LANE_PREFIX = re.compile(r"^(?:[a-z0-9]+-)*lane-[0-9a-z-]*?-(?=[a-z])")
_INPUT_LINE = re.compile(r"^(?P<key>[^:\s][^:]{0,40}):[ \t]*(?P<value>.*)$")
_PREMISE_KEYS = ("検証結果の返却原本", "review_contract", "受理済みの完成条件証拠", "CI記録", "rewrite_map", "計画", "WI記録")
_INHERITED_KEYS = ("対象HEAD", "レビュー基準", "レビュー種別", *_PREMISE_KEYS)
_REVIEW_INPUT_KEYS = frozenset({*_INHERITED_KEYS, "round", "レーン識別子", "対象HEAD引継ぎ"})


@dataclasses.dataclass
class _Session:
    session_id: str
    engine: str | None
    role: str | None
    label: str
    created_at: datetime.datetime | None
    launcher: str | None
    prompts: list[str]
    successor: str | None
    registration: str | None = None


@dataclasses.dataclass
class _Turn:
    started_at: datetime.datetime | None
    tokens: dict[str, int] = dataclasses.field(default_factory=lambda: dict.fromkeys(_TOKEN_KEYS, 0))
    first_at: datetime.datetime | None = None
    last_at: datetime.datetime | None = None


@dataclasses.dataclass
class _Usage:
    runtime: str | None
    turns: list[_Turn]
    records: list[list[_Record]]

    def tokens(self, since: datetime.datetime | None = None, until: datetime.datetime | None = None) -> dict[str, int]:
        total = dict.fromkeys(_TOKEN_KEYS, 0)
        for turn in self.turns:
            _add(total, turn.tokens)
        if since is None and until is None:
            return total
        return _window_tokens(self, since, until)


def _add(target: dict[str, int], source: dict[str, int]) -> None:
    for key in _TOKEN_KEYS:
        target[key] = target.get(key, 0) + int(source.get(key, 0))


def _total(tokens: dict[str, int]) -> int:
    return sum(int(tokens.get(key, 0)) for key in _TOKEN_KEYS)


def _parse_time(value: object) -> datetime.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=datetime.UTC)


def _iso(value: datetime.datetime | None) -> str | None:
    return None if value is None else value.astimezone(datetime.UTC).isoformat()


def role_of(role: object, label: str) -> str | None:
    if isinstance(role, str) and role:
        return role.removesuffix(".subagent.md")
    rest = _LANE_PREFIX.sub("", label)
    return next((known for known in _KNOWN_ROLES if rest == known or rest.startswith(f"{known}-")), None)


def load_registry(state_dir: pathlib.Path) -> dict[str, _Session]:
    sessions: dict[str, _Session] = {}
    for path in sorted((state_dir / "agents-server" / "sessions").glob("*.json")):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            continue
        if not isinstance(raw, dict) or not isinstance(raw.get("session_id"), str):
            continue
        info = raw.get("handoff_info") if isinstance(raw.get("handoff_info"), dict) else raw
        label = info.get("label") if isinstance(info.get("label"), str) else ""
        prompts = [info["prompt"]] if isinstance(info.get("prompt"), str) else []
        prompts += [text for text in info.get("followup_prompts") or [] if isinstance(text, str)]
        launcher = raw.get("launcher_session_id") or info.get("launcher_session_id")
        successor = raw.get("handoff_successor") or info.get("handoff_successor")
        sessions[raw["session_id"]] = _Session(
            session_id=raw["session_id"],
            engine=info.get("engine") if isinstance(info.get("engine"), str) else None,
            role=role_of(info.get("task_role"), label),
            label=label,
            created_at=_parse_time(info.get("created_at")),
            launcher=launcher if isinstance(launcher, str) else None,
            prompts=prompts,
            successor=successor if isinstance(successor, str) else None,
            registration=_turn_inputs(prompts[:1])[0].get("所有登録") if prompts else None,
        )
    return sessions


def lane_chain(sessions: dict[str, _Session], session_id: str) -> list[str]:
    predecessors = {item.successor: key for key, item in sessions.items() if item.successor}
    first = session_id
    visited = {first}
    while first in predecessors and predecessors[first] not in visited:
        first = predecessors[first]
        visited.add(first)
    chain: list[str] = []
    current: str | None = first
    while current is not None and current not in chain:
        chain.append(current)
        current = sessions[current].successor if current in sessions else None
    return chain


def _created_key(item: _Session) -> tuple[datetime.datetime, str]:
    return (item.created_at or datetime.datetime.min.replace(tzinfo=datetime.UTC), item.session_id)


def _children(sessions: dict[str, _Session]) -> dict[str, list[_Session]]:
    children: dict[str, list[_Session]] = collections.defaultdict(list)
    for item in sessions.values():
        if item.launcher is not None:
            children[item.launcher].append(item)
    for items in children.values():
        items.sort(key=_created_key)
    return children


def _turn_inputs(prompts: list[str]) -> list[dict[str, str]]:
    turns: list[dict[str, str]] = []
    previous: dict[str, str] = {}
    for prompt in prompts:
        values: dict[str, str] = {}
        for line in prompt.split("## 手順・参照資料", 1)[0].splitlines():
            match = _INPUT_LINE.match(line.strip())
            if match is not None and match["key"] not in values:
                values[match["key"].strip()] = match["value"].strip()
        merged = {key: previous[key] for key in _INHERITED_KEYS if key in previous}
        merged.update(values)
        if turns and "対象HEAD" not in values:
            merged["対象HEAD引継ぎ"] = "1"
        turns.append(merged)
        previous = merged
    return turns


def _text_of(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            _text_of(item.get("text", item.get("content")) if isinstance(item, dict) else item) for item in content
        )
    return ""


def _tool_outputs(records: list[_Record], runtime: str | None) -> list[tuple[datetime.datetime | None, str]]:
    outputs: list[tuple[datetime.datetime | None, str]] = []
    for record in records:
        entry = record.entry
        if runtime == "codex":
            payload = entry.get("payload")
            if isinstance(payload, dict) and payload.get("type") in {"function_call_output", "custom_tool_call_output"}:
                outputs.append((_record_timestamp(record), _text_of(payload.get("output"))))
            continue
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if entry.get("type") == "user" and isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    outputs.append((_record_timestamp(record), _text_of(block.get("content"))))
    return outputs


def _json_objects(text: str) -> list[dict[str, Any]]:
    decoder = json.JSONDecoder()
    found: list[dict[str, Any]] = []
    end = 0
    for match in re.finditer(r"\{", text):
        if match.start() < end:
            continue
        try:
            value, end = decoder.raw_decode(text, match.start())
        except ValueError:
            continue
        if isinstance(value, dict) and "phase" in value:
            found.append(value)
        elif isinstance(value, dict):
            found.extend(_json_objects(value["output"]) if isinstance(value.get("output"), str) else [])
    return found


def integrations(usage: _Usage) -> list[dict[str, Any]]:
    """レーンの統合を、`atk lane integrate`の`phase: finalized`の出力か`atk lane report`の`integrated`の出力から返す。

    統合のコマンドは出力をファイルへ移すか背景で実行されることが多く、その後の`integrated`の報告の出力の方が会話に残る。
    WIは`atk lane integrate`の出力が会話に残った時だけ、その`processed_wis`から得る。
    pyfltr: allow-comment
    """
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for records in usage.records:
        for at, text in _tool_outputs(records, usage.runtime):
            if "integrated" not in text and "finalized" not in text:
                continue
            for value in _json_objects(text):
                if value.get("phase") == "finalized" and isinstance(value.get("record_path"), str):
                    manifest = (value.get("input") or {}).get("manifest") or {}
                    processed = manifest.get("processed_wis")
                    wis = processed if isinstance(processed, list) else []
                    lane = pathlib.PurePath(value["record_path"]).stem
                    key = (lane, str(value.get("new_head") or value.get("old_head")))
                elif value.get("phase") == "integrated" and isinstance(value.get("report"), str):
                    wis, lane = [], str(value.get("lane_id"))
                    key = (lane, value["report"])
                else:
                    continue
                previous = found.get(key)
                if previous is None or (at is not None and (previous["at"] is None or at < previous["at"])):
                    found[key] = {"at": at, "lane": lane, "source": key[1], "wis": sorted(str(name) for name in wis if name)}
    return sorted(found.values(), key=lambda item: (item["at"] is None, item["at"] or 0, item["lane"]))


def _record_files(
    session_id: str, homes: dict[str, pathlib.Path | None]
) -> tuple[str | None, list[pathlib.Path], list[pathlib.Path]]:
    found = session_record_paths.find_session_record(
        session_id, codex_home=homes["codex"], claude_home=homes["claude"], state_root=homes["state"]
    )
    if found is None:
        return None, [], []
    paths = list(found.paths)
    subagents = (
        [sub for path in paths for sub in sorted((path.parent / session_id / "subagents").glob("*.jsonl"))]
        if found.engine == "claude"
        else []
    )
    return found.engine, paths, subagents


def read_usage(session_id: str, homes: dict[str, pathlib.Path | None]) -> _Usage:
    """セッション記録のトークンをturnごとに分ける。

    Codexは`task_started`、Claude Codeは`promptId`の変わり目をturnの開始とする。

    Claude Codeの内部のサブエージェントの記録は、記録の時刻が属するturnへ含める。
    Antigravityなどトークンを読めない実行系と、記録が見つからない担当はturnを持たず、未計測として扱う。
    pyfltr: allow-comment
    """
    runtime, paths, subagent_paths = _record_files(session_id, homes)
    loaded = [records for path in paths if (records := _load_records(str(path)))]
    subagents = [records for path in subagent_paths if (records := _load_records(str(path)))]
    turns: list[_Turn] = []

    def current(record: _Record) -> _Turn:
        if not turns:
            turns.append(_Turn(started_at=_record_timestamp(record)))
        return turns[-1]

    if runtime == "codex":
        for records in loaded:
            usages = {record.line: usage for record, usage in _codex_token_usages(records)}
            for record in records:
                payload = record.entry.get("payload")
                if isinstance(payload, dict) and payload.get("type") == "task_started":
                    turns.append(_Turn(started_at=_record_timestamp(record)))
                if record.line in usages:
                    _count(current(record), _codex_normalized_tokens(usages[record.line]), _record_timestamp(record))
    elif runtime == "claude":
        for records in loaded:
            usages = {record.line: usage for record, usage in _latest_claude_usages(records)}
            prompt_id: object = None
            for record in records:
                marker = record.entry.get("promptId")
                if record.entry.get("type") == "user" and marker and marker != prompt_id:
                    prompt_id = marker
                    turns.append(_Turn(started_at=_record_timestamp(record)))
                if record.line in usages:
                    _count(current(record), usages[record.line], _record_timestamp(record))
        for records in subagents:
            for record, usage in _latest_claude_usages(records):
                at = _record_timestamp(record)
                index = max(
                    (number for number, turn in enumerate(turns) if turn.started_at and at and turn.started_at <= at), default=0
                )
                _count(turns[index] if turns else current(record), usage, at)
    else:
        loaded = []
    return _Usage(runtime=runtime, turns=turns, records=[*loaded, *subagents] if runtime == "claude" else loaded)


def _cached(cache: dict[str, _Usage], session_id: str, homes: dict[str, pathlib.Path | None]) -> _Usage:
    if session_id not in cache:
        cache[session_id] = read_usage(session_id, homes)
    return cache[session_id]


def _count(turn: _Turn, tokens: dict[str, int], at: datetime.datetime | None) -> None:
    _add(turn.tokens, tokens)
    if at is not None:
        turn.first_at = at if turn.first_at is None or at < turn.first_at else turn.first_at
        turn.last_at = at if turn.last_at is None or at > turn.last_at else turn.last_at


def _window_tokens(usage: _Usage, since: datetime.datetime | None, until: datetime.datetime | None) -> dict[str, int]:
    total = dict.fromkeys(_TOKEN_KEYS, 0)
    for records in usage.records:
        pairs: list[tuple[_Record, dict[str, int]]] = (
            [(record, _codex_normalized_tokens(tokens)) for record, tokens in _codex_token_usages(records)]
            if usage.runtime == "codex"
            else _latest_claude_usages(records)
        )
        for record, tokens in pairs:
            at = _record_timestamp(record)
            if at is not None and (since is None or at >= since) and (until is None or at <= until):
                _add(total, tokens)
    return total


def _seconds(turns: list[_Turn]) -> float:
    spans = [(turn.last_at - turn.first_at).total_seconds() for turn in turns if turn.first_at and turn.last_at]
    return round(sum(spans), 1)


def _bucket() -> dict[str, Any]:
    return {"tokens": dict.fromkeys(_TOKEN_KEYS, 0), "seconds": 0.0, "sessions": [], "turns": 0}


def _put(bucket: dict[str, Any], session_id: str, turns: list[_Turn]) -> None:
    for turn in turns:
        _add(bucket["tokens"], turn.tokens)
    bucket["seconds"] = round(bucket["seconds"] + _seconds(turns), 1)
    bucket["turns"] += len(turns)
    if session_id not in bucket["sessions"]:
        bucket["sessions"].append(session_id)


def _role_key(item: _Session) -> str:
    return item.role or f"label:{_LANE_PREFIX.sub('', item.label) or '不明'}"


def _round_of(turn_input: dict[str, str], fallback: int) -> int:
    value = turn_input.get("round", "")
    return int(value) if value.isdigit() else fallback


def lane_costs(
    sessions: dict[str, _Session],
    chain: list[str],
    homes: dict[str, pathlib.Path | None],
    usage_cache: dict[str, _Usage],
) -> dict[str, Any]:

    def usage(session_id: str) -> _Usage:
        return _cached(usage_cache, session_id, homes)

    children = _children(sessions)
    stages: dict[str, dict[str, Any]] = collections.defaultdict(_bucket)
    rounds: dict[str, dict[int, dict[str, Any]]] = collections.defaultdict(lambda: collections.defaultdict(_bucket))
    roles: dict[str, dict[str, Any]] = collections.defaultdict(_bucket)
    unmeasured: list[dict[str, str | None]] = []
    reviews: list[dict[str, Any]] = []
    delegated = 0

    def visit(item: _Session, stage: str, owner_turns: list[tuple[datetime.datetime | None, int]] | None) -> None:
        nonlocal delegated
        measured = usage(item.session_id)
        if not measured.turns:
            unmeasured.append({"session_id": item.session_id, "role": item.role, "engine": item.engine})
        _put(stages[stage], item.session_id, measured.turns)
        _put(roles[_role_key(item)], item.session_id, measured.turns)
        if owner_turns is not None:
            created = item.created_at
            number = max(
                (value for start, value in owner_turns if start and created and start <= created), default=owner_turns[0][1]
            )
            _put(rounds[stage][number], item.session_id, measured.turns)
        for child in children.get(item.session_id, []):
            delegated += 1
            visit(child, stage, owner_turns)

    for lane_session in chain:
        item = sessions.get(lane_session)
        if item is None:
            unmeasured.append({"session_id": lane_session, "role": _LANE_ROLE, "engine": None})
            continue
        measured = usage(lane_session)
        if not measured.turns:
            unmeasured.append({"session_id": lane_session, "role": _LANE_ROLE, "engine": item.engine})
        _put(stages[_STAGES[_LANE_ROLE]], lane_session, measured.turns)
        _put(roles[_LANE_ROLE], lane_session, measured.turns)
        for child in children.get(lane_session, []):
            delegated += 1
            stage = _STAGES.get(child.role or "", "その他")
            if child.role in _REVIEW_ROLES:
                child_usage = usage(child.session_id)
                inputs = _turn_inputs(child.prompts)
                numbers = [_round_of(value, index + 1) for index, value in enumerate(inputs)]
                turns = [turn for turn in child_usage.turns if _total(turn.tokens)]
                for index, number in enumerate(numbers):
                    turn = turns[index] if index < len(turns) else _Turn(started_at=None)
                    _put(rounds[stage][number], child.session_id, [turn])
                    reviews.append(
                        {
                            "lane_session": lane_session,
                            "session_id": child.session_id,
                            "turn": index + 1,
                            "role": child.role,
                            "round": number,
                            "inputs": {key: value for key, value in inputs[index].items() if key in _REVIEW_INPUT_KEYS},
                            "tokens": dict(turn.tokens),
                            "measured": index < len(turns),
                        }
                    )
                _put(stages[stage], child.session_id, turns)
                _put(roles[_role_key(child)], child.session_id, turns)
                owner = [
                    (turn.started_at, numbers[index] if index < len(numbers) else index + 1) for index, turn in enumerate(turns)
                ]
                for grandchild in children.get(child.session_id, []):
                    delegated += 1
                    visit(grandchild, stage, owner or [(None, numbers[0] if numbers else 1)])
            else:
                visit(child, stage, None)
    integrated = [entry for lane_session in chain for entry in integrations(usage(lane_session))]
    return {
        "lane_sessions": chain,
        "label": sessions[chain[0]].label if chain and chain[0] in sessions else None,
        "launcher": sessions[chain[0]].launcher if chain and chain[0] in sessions else None,
        "integrations": [dict(entry, at=_iso(entry["at"])) for entry in integrated],
        "launched_at": _iso(sessions[chain[0]].created_at) if chain and chain[0] in sessions else None,
        "wis": sorted({name for entry in integrated for name in entry["wis"]}),
        "delegated_sessions": delegated,
        "stages": {name: _with_total(value) for name, value in stages.items()},
        "rounds": {
            name: {str(key): _with_total(value) for key, value in sorted(items.items())} for name, items in rounds.items()
        },
        "roles": {name: _with_total(value) for name, value in roles.items()},
        "reviews": reviews,
        "unmeasured_sessions": unmeasured,
    }


def _with_total(bucket: dict[str, Any]) -> dict[str, Any]:
    return dict(bucket, total_tokens=_total(bucket["tokens"]), session_count=len(bucket["sessions"]))


def review_reruns(reviews: list[dict[str, Any]]) -> dict[str, Any]:
    """レビューの起動（起動と継続のturn）を評価対象と評価前提で照合し、同じ対象へのやり直しを数える。

    同じレーン・役割・種類と系統・`対象HEAD`・評価前提の2回目以降を、やり直しとする。
    交代後の担当か別の会話からの起動は`交代・再起動`、同じ会話の継続は`同じ担当`に分ける。
    `対象HEAD`が無いか継続で省かれた起動は対応付けられないため、未測定として別に数える。
    pyfltr: allow-comment
    """
    seen: dict[tuple[Any, ...], dict[str, Any]] = {}
    heads: set[tuple[str, str, str]] = set()
    result: dict[str, Any] = {
        "starts": len(reviews),
        "unmeasured_tokens": [],
        "unmatched": {"count": 0, "tokens": dict.fromkeys(_TOKEN_KEYS, 0), "samples": []},
        "repeated_same_owner": {"count": 0, "tokens": dict.fromkeys(_TOKEN_KEYS, 0), "samples": []},
        "repeated_after_rotation": {"count": 0, "tokens": dict.fromkeys(_TOKEN_KEYS, 0), "samples": []},
        "required_same_head": {"count": 0, "tokens": dict.fromkeys(_TOKEN_KEYS, 0), "samples": []},
    }
    for review in reviews:
        if not review["measured"]:
            result["unmeasured_tokens"].append(f"{review['session_id']}#{review['turn']}")
        inputs = review["inputs"]
        head = inputs.get("対象HEAD", "")
        if not re.fullmatch(r"[0-9a-f]{7,64}", head) or inputs.get("対象HEAD引継ぎ"):
            bucket = result["unmatched"]
        else:
            track = (inputs.get("レビュー種別", ""), inputs.get("レビュー基準", ""))
            premise = tuple(inputs.get(key, "") for key in _PREMISE_KEYS)
            key = (review["lane"], review["role"], track, head, premise)
            head_key = (review["lane"], review["role"] or "", head)
            first = seen.get(key)
            if first is not None:
                bucket = result[
                    "repeated_same_owner" if first["session_id"] == review["session_id"] else "repeated_after_rotation"
                ]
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
    for name in ("unmatched", "repeated_same_owner", "repeated_after_rotation", "required_same_head"):
        result[name]["total_tokens"] = _total(result[name]["tokens"])
    return result


def _homes(args: argparse.Namespace) -> dict[str, pathlib.Path | None]:
    return {
        "codex": args.codex_home or host_homes.codex_home(),
        "claude": args.claude_home or host_homes.claude_config_dir(),
        "state": args.state_dir,
    }


def _supervisor(path: pathlib.Path) -> dict[str, Any]:
    try:
        raw = json.loads((path / "state.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"supervisor_id": None, "orchestrators": []}
    return raw if isinstance(raw, dict) else {"supervisor_id": None, "orchestrators": []}


def lane_instances(
    sessions: dict[str, _Session], homes: dict[str, pathlib.Path | None], cache: dict[str, _Usage]
) -> list[dict[str, Any]]:
    """レーン担当を所有登録（無ければ交代の列）ごとにまとめ、統合を区切りとしてレーンの1回分に分ける。

    同じレーン識別子は統合と削除の後に別の割当で作り直されるため、統合までの担当を1回分とする。
    交代と担当の起動し直しは同じ所有登録を受け取るため、同じ1回分に入る。
    pyfltr: allow-comment
    """
    groups: dict[str, list[_Session]] = collections.defaultdict(list)
    for item in sessions.values():
        if item.role != _LANE_ROLE:
            continue
        head = sessions.get(lane_chain(sessions, item.session_id)[0], item)
        groups[head.registration or item.registration or head.session_id].append(item)
    instances: list[dict[str, Any]] = []
    for key, items in sorted(groups.items()):
        current: list[str] = []
        for item in sorted(items, key=_created_key):
            current.append(item.session_id)
            events = integrations(_cached(cache, item.session_id, homes))
            if events:
                instances.append({"registration": key, "sessions": current, "integrations": events})
                current = []
        if current:
            instances.append({"registration": key, "sessions": current, "integrations": []})
    return instances


_WI_NAME = re.compile(r"\b(\d{8}-\d{6}-\d{3}\.md)\b")
_PROCESSED_AT = re.compile(r"^- 処理日時: (\S+)$", re.MULTILINE)
_ATTRIBUTION_BEFORE = datetime.timedelta(hours=3)
_ATTRIBUTION_AFTER = datetime.timedelta(minutes=10)


def processed_wis(wi_dir: pathlib.Path, since: datetime.datetime, until: datetime.datetime) -> list[dict[str, Any]]:
    """WIの保存先から、期間内に最後の処理結果が書かれた採用・却下のWIを返す。  pyfltr: allow-comment"""
    found = []
    margin = _ATTRIBUTION_BEFORE
    for path in sorted(wi_dir.glob("[0-9][0-9][0-9][0-9]/[0-9][0-9]/*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError, UnicodeError:
            continue
        state = re.search(r"^state: (\S+)$", text, re.MULTILINE)
        stamps = _PROCESSED_AT.findall(text)
        at = _parse_time(stamps[-1]) if stamps else None
        if state is None or state[1] not in {"adopted", "rejected"} or at is None:
            continue
        if since - margin <= at <= until + margin:
            repo = re.search(r"^target_repo: (\S+)$", text, re.MULTILINE)
            found.append({"name": path.name, "state": state[1], "at": at, "repo": repo[1] if repo else None})
    return found


def _mentioned(instance: dict[str, Any], sessions: dict[str, _Session], cache: dict[str, _Usage]) -> set[str]:
    names: set[str] = set()
    for session_id in instance["sessions"]:
        item = sessions.get(session_id)
        for prompt in item.prompts if item else []:
            names.update(_WI_NAME.findall(prompt))
        for records in cache[session_id].records:
            for record in records:
                if ".md" in record.text:
                    names.update(_WI_NAME.findall(record.text))
    return names


def attribute_wis(
    instances: list[dict[str, Any]], wis: list[dict[str, Any]], sessions: dict[str, _Session], cache: dict[str, _Usage]
) -> list[dict[str, Any]]:
    """処理したWIを、会話でそのWIに触れ、処理の直後に統合したレーンの1回分へ割り当てる。

    統合のコマンドがWIの採否を書き、その後に統合の報告が出るため、処理日時から統合までの差が最も小さいレーンを選ぶ。
    割り当てられないWIは返り値に残す。
    pyfltr: allow-comment
    """
    mentioned = [_mentioned(instance, sessions, cache) for instance in instances]
    left = []
    for wi in wis:
        candidates = [
            (event["at"] - wi["at"], index)
            for index, instance in enumerate(instances)
            if wi["name"] in mentioned[index]
            for event in instance["integrations"]
            if event["at"] is not None and -_ATTRIBUTION_AFTER <= event["at"] - wi["at"] <= _ATTRIBUTION_BEFORE
        ]
        if candidates:
            instances[min(candidates)[1]].setdefault("attributed_wis", set()).add(wi["name"])
        else:
            left.append(wi)
    return left


def _mode(lane: dict[str, Any], supervisor_id: str | None) -> str:
    return "llm-orchestrator" if supervisor_id and lane["launcher"] == supervisor_id else "other"


def _lane_view(lane: dict[str, Any]) -> dict[str, Any]:
    keys = ("mode", "label", "lane_sessions", "integrations", "wis", "delegated_sessions", "unmeasured_sessions")
    return {key: lane[key] for key in keys} | {
        "stages": {name: value["total_tokens"] for name, value in lane["stages"].items()},
        "rounds": {
            name: {number: value["total_tokens"] for number, value in items.items()} for name, items in lane["rounds"].items()
        },
    }


def _mode_summary(lanes: list[dict[str, Any]]) -> dict[str, Any]:
    stages: dict[str, dict[str, Any]] = collections.defaultdict(_bucket)
    roles: dict[str, int] = collections.Counter()
    reviews: list[dict[str, Any]] = []
    wis = 0
    for lane in lanes:
        wis += len(lane["wis"])
        for stage, value in lane["stages"].items():
            bucket = stages[stage]
            _add(bucket["tokens"], value["tokens"])
            bucket["seconds"] = round(bucket["seconds"] + value["seconds"], 1)
            bucket["turns"] += value["turns"]
            bucket["sessions"].extend(value["sessions"])
        for role, value in lane["roles"].items():
            roles[role] += value["total_tokens"]
        reviews.extend(dict(review, lane=lane["lane_sessions"][0]) for review in lane["reviews"])
    totals = {name: _with_total(value) for name, value in stages.items()}
    return {
        "lanes": len(lanes),
        "wis": wis,
        "lanes_without_wis": sum(1 for lane in lanes if not lane["wis"]),
        "delegated_sessions": sum(lane["delegated_sessions"] for lane in lanes),
        "stages": {name: {k: v for k, v in value.items() if k != "sessions"} for name, value in totals.items()},
        "roles_total_tokens": dict(roles.most_common()),
        "per_wi_total_tokens": {name: round(value["total_tokens"] / wis) for name, value in totals.items()} if wis else None,
        "review_reruns": review_reruns(reviews),
    }


def period_costs(args: argparse.Namespace) -> dict[str, Any]:
    since, until = args.since, args.until
    sessions = load_registry(args.state_dir)
    homes = _homes(args)
    cache: dict[str, _Usage] = {}
    supervisor = _supervisor(args.supervisor_dir)
    instances = lane_instances(sessions, homes, cache)
    population = [
        instance
        for instance in instances
        if any(event["at"] is not None and since <= event["at"] <= until for event in instance["integrations"])
    ]
    unattributed = []
    if args.wi_dir is not None:
        unattributed = attribute_wis(population, processed_wis(args.wi_dir, since, until), sessions, cache)
    lanes = []
    for instance in population:
        lane = lane_costs(sessions, instance["sessions"], homes, cache)
        lane["wis"] = sorted(set(lane["wis"]) | instance.get("attributed_wis", set()))
        lane["mode"] = _mode(lane, supervisor.get("supervisor_id"))
        lanes.append(lane)
    summary = {
        mode: _mode_summary([lane for lane in lanes if lane["mode"] == mode])
        for mode in sorted({lane["mode"] for lane in lanes})
    }
    orchestrators = orchestrator_costs(supervisor, since, until, homes, cache)
    llm_wis = summary.get("llm-orchestrator", {}).get("wis", 0)
    orchestrators["integrated_wis"] = llm_wis
    orchestrators["per_wi_total_tokens"] = round(orchestrators["total_tokens"] / llm_wis) if llm_wis else None
    if llm_wis:
        summary["llm-orchestrator"]["per_wi_total_tokens"]["統括"] = orchestrators["per_wi_total_tokens"]
    return {
        "kind": "wi-stage-costs-period",
        "since": _iso(since),
        "until": _iso(until),
        "registry_sessions": len(sessions),
        "lane_instances": len(instances),
        "lanes_without_integration_in_period": len(instances) - len(population),
        "processed_wis_unattributed": [
            {"name": wi["name"], "state": wi["state"], "at": _iso(wi["at"]), "repo": wi["repo"]}
            for wi in unattributed
            if since <= wi["at"] <= until
        ],
        "modes": summary,
        "orchestrators": orchestrators,
        "lanes": [_lane_view(lane) for lane in lanes],
    }


def orchestrator_costs(
    supervisor: dict[str, Any],
    since: datetime.datetime,
    until: datetime.datetime,
    homes: dict[str, pathlib.Path | None],
    cache: dict[str, _Usage],
) -> dict[str, Any]:
    rows = []
    total = dict.fromkeys(_TOKEN_KEYS, 0)
    reasons: collections.Counter[str] = collections.Counter()
    for entry in supervisor.get("orchestrators") or []:
        session_id = str(entry.get("session_id"))
        usage = _cached(cache, session_id, homes)
        tokens = usage.tokens(since, until)
        _add(total, tokens)
        reasons[str(entry.get("reason"))] += 1
        rows.append(
            {
                "generation": entry.get("generation"),
                "session_id": session_id,
                "reason": entry.get("reason"),
                "measured": bool(usage.turns),
                "turns": len(usage.turns),
                "total_tokens": _total(tokens),
            }
        )
    return {
        "supervisor_id": supervisor.get("supervisor_id"),
        "generations": rows,
        "rotation_reasons": dict(reasons),
        "tokens": total,
        "total_tokens": _total(total),
    }


def _time(value: str) -> datetime.datetime:
    parsed = _parse_time(value)
    if parsed is None:
        raise argparse.ArgumentTypeError(f"ISO 8601の日時ではない: {value}")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="process-wiのレーンと統括の利用量を、工程・役割・round別に集計する。")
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
        "--claude-home", type=pathlib.Path, default=None, metavar="DIR", help="Claude Codeの設定root（`projects/`の親）。"
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND", help="`lane`か`period`。")
    lane = sub.add_parser("lane", parents=[common], help="レーン担当のIDから、工程・役割・round別に集計する。")
    lane.add_argument(
        "--agents-session-id", action="append", required=True, metavar="ID", help="レーン担当のID。交代の前後も含める。"
    )
    period = sub.add_parser("period", parents=[common], help="期間に統合を終えたレーンと統括を方式ごとに集計する。")
    period.add_argument("--since", type=_time, required=True, metavar="DATETIME", help="期間の開始（ISO 8601）。")
    period.add_argument("--until", type=_time, required=True, metavar="DATETIME", help="期間の終了（ISO 8601）。")
    period.add_argument(
        "--wi-dir",
        type=pathlib.Path,
        default=None,
        metavar="DIR",
        help="処理したWIをレーンへ割り当てるWIの保存先（private-notes）。省略時は統合の出力に残ったWIだけを数える。",
    )
    period.add_argument(
        "--supervisor-dir",
        type=pathlib.Path,
        default=None,
        metavar="DIR",
        help="監督の記録の場所。既定は`<state_dir>/process-loop/supervisor`。",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    args.state_dir = args.state_dir or _state_paths.state_dir()
    try:
        if args.command == "lane":
            sessions = load_registry(args.state_dir)
            homes = _homes(args)
            cache: dict[str, _Usage] = {}
            instances = lane_instances(sessions, homes, cache)
            lanes = []
            done: set[str] = set()
            for session_id in args.agents_session_id:
                if session_id in done:
                    continue
                chain = next((item["sessions"] for item in instances if session_id in item["sessions"]), [session_id])
                done.update(chain)
                lane = lane_costs(sessions, chain, homes, cache)
                lane["review_reruns"] = review_reruns([dict(review, lane=chain[0]) for review in lane["reviews"]])
                lanes.append(lane)
            result: dict[str, Any] = {"kind": "wi-stage-costs-lane", "lanes": lanes}
        else:
            args.supervisor_dir = args.supervisor_dir or args.state_dir / "process-loop" / "supervisor"
            result = period_costs(args)
    except OSError as error:
        print(f"工程別の消費を集計できない: {error}", file=sys.stderr)
        print("次の操作: --state-dir・--codex-home・--claude-homeの読取を確認して再実行する", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
