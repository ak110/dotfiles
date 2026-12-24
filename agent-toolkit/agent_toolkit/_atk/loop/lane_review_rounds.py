from __future__ import annotations

import datetime
import json
import pathlib
import re
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, NamedTuple

from agent_toolkit._atk import managed_temp, runner_records_port
from agent_toolkit._atk.loop import lane_report_owners
from agent_toolkit._common import display_time, session_launchers, task_documents
from agent_toolkit._common.session_registry_records import LaunchInfo
from agent_toolkit._common.session_registry_state import released_source

_LANE_ROLE = "exec.subagent.md"
_REVIEW_ROLE = "exec-review.subagent.md"
_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_ROUND = re.compile(r"[1-9][0-9]{0,5}")
_HISTORIC_REVIEW = re.compile(r"^(?:再レビュー（round ([0-9]+)）|round ([0-9]+)の再レビュー)を依頼します。")
_HISTORIC_HEAD = re.compile(r"対象HEAD[: ]+([0-9a-f]{7,64})\b")
_EVIDENCE_PREFIXES = (
    "状態: ",
    "続行できない区分:",
    "続行できない理由:",
    "再レビュー: ",
    "レビューHEAD: ",
    "未解決の指摘数: ",
)


class LaneSessions(NamedTuple):
    supervisor_lanes: set[str]
    reviews: dict[str, list[tuple[str, dict[str, Any]]]]


def _launch_records(state_root: pathlib.Path) -> Iterator[tuple[str, Any]]:
    """どちらの側で動いた担当も、会話のIDと起動の記録で返す。  pyfltr: allow-comment"""
    # 新しい側へ取り込んだ会話は登録簿にも残るため、新しい側の記録だけを使う。  # pyfltr: allow-comment
    runner = runner_records_port.launch_records(state_root)
    yield from runner.items()
    for path in session_launchers.registry_directory(state_root).glob("*.json"):
        if path.stem in runner:
            continue
        try:
            text = path.read_text(encoding="utf-8")
            if _LANE_ROLE in text or _REVIEW_ROLE in text:
                yield path.stem, json.loads(text)
        except OSError, UnicodeError, ValueError:
            continue


def collect_sessions(state_root: pathlib.Path, lanes: set[str], supervisor: str | None) -> LaneSessions:
    if not lanes:
        return LaneSessions(set(), {})
    supervisor_lanes: set[str] = set()
    owners: dict[str, str] = {}
    reviews: list[tuple[str, str, dict[str, Any]]] = []
    for session, payload in _launch_records(state_root):
        info = released_source(payload) if isinstance(payload, dict) else None
        if not isinstance(info, dict) or not isinstance(info.get("prompt"), str):
            continue
        if (identity := lane_report_owners.worker_identity(payload)) is not None:
            owner, lane = identity
            if lane in lanes:
                owners[session] = lane
                if supervisor and owner == supervisor:
                    supervisor_lanes.add(lane)
        if info.get("task_role") == _REVIEW_ROLE:
            parent = payload.get(session_launchers.LAUNCHER_KEY) or info.get(session_launchers.LAUNCHER_KEY)
            if isinstance(parent, str):
                reviews.append((parent, session, info))
    found: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
    for parent, session, info in reviews:
        if parent in owners:
            found[owners[parent]].append((session, info))
    return LaneSessions(supervisor_lanes, dict(found))


def _field(lines: Sequence[str], label: str) -> str:
    prefix = f"{label}: "
    found = [line.removeprefix(prefix).strip() for line in lines if line.startswith(prefix)]
    return found[0] if len(found) == 1 else ""


def _completed_return(session: str, body: str) -> tuple[list[str], str | None] | None:
    """終えたレビューの返却の行と、原本のパスを返す。  pyfltr: allow-comment

    2026-12-24までの役割文書は、返却を原本のパスだけで渡すことを認めていた。
    """
    lines = body.splitlines()
    if source := _field(lines, "正式原本"):
        if _field(lines, "状態") != "completed":
            return None
        root = managed_temp.find_session_temp(session)
        if root is None:
            return None
        try:
            path = pathlib.Path(source)
            if (
                not path.is_absolute()
                or not path.resolve().is_relative_to(root.resolve())
                or path.is_symlink()
                or not path.is_file()
            ):
                return None
            with path.open(encoding="utf-8") as stream:
                lines = [line for line in stream if line.startswith(_EVIDENCE_PREFIXES)]
        except OSError, UnicodeError, ValueError:
            return None
    if _field(lines, "状態") != "completed" or any(
        line.startswith(("続行できない区分:", "続行できない理由:")) for line in lines
    ):
        return None
    return lines, source or None


def _return_evidence(session: str, body: str) -> tuple[str, str | None] | None:
    if (returned := _completed_return(session, body)) is None:
        return None
    lines, source = returned
    if not _field(lines, "再レビュー").startswith(("要", "不要")):
        return None
    review_head = _field(lines, "レビューHEAD")
    remaining = _field(lines, "未解決の指摘数")
    return (review_head, source) if _OID.fullmatch(review_head) and re.fullmatch(r"[0-9]{1,6}", remaining) else None


def _last_head(session: str, info: dict[str, Any]) -> str | None:
    """最後の返却が示すレビューHEAD。頼んだ返却がまだなければ、前の返却で代えない。  pyfltr: allow-comment"""
    responses = LaunchInfo.from_record(info).final_responses
    if not responses or responses[-1][0] != info.get("turn_seq"):
        return None
    if (returned := _completed_return(session, responses[-1][1])) is None:
        return None
    head = _field(returned[0], "レビューHEAD")
    return head if _OID.fullmatch(head) else None


def _requested_rounds(head: str, initial: str, followups: Sequence[str]) -> list[tuple[str, str]]:
    requests = [(head, initial)]
    for followup in followups:
        lines = followup.partition("\n## 補足\n")[0].splitlines()
        if lines[:1] == ["再レビューせよ"]:
            requests.append((_field(lines[1:], "対象HEAD"), _field(lines[1:], "round")))
        elif lines and (match := _HISTORIC_REVIEW.match(lines[0])):
            matches = set(_HISTORIC_HEAD.findall("\n".join(lines)))
            if len(matches) == 1:
                requests.append((matches.pop(), match[1] or match[2]))
    return requests


def _session_rounds(session: str, raw: dict[str, Any], inputs: Mapping[str, str]) -> dict[int, tuple[str, str | None]] | None:
    found: dict[int, tuple[str, str | None]] = {}
    initial = inputs.get("round", "1")
    info = LaunchInfo.from_record(raw)
    turn_seq = raw.get("turn_seq")
    if not info.final_responses and raw.get("status") == "failed":
        return found
    if raw.get("status") == "failed":
        return None
    if not _ROUND.fullmatch(initial) or type(turn_seq) is not int or turn_seq < 1:
        return None
    if len(info.final_responses) != turn_seq or any(turn != index for index, (turn, _) in enumerate(info.final_responses, 1)):
        return None
    requests = _requested_rounds(inputs.get("対象HEAD", ""), initial, info.followup_prompts)
    if len(requests) != turn_seq:
        return None
    for (_turn, body), (expected_head, number) in zip(info.final_responses, requests, strict=True):
        if (evidence := _return_evidence(session, body)) is None:
            return None
        head, _source = evidence
        if not _ROUND.fullmatch(number) or (expected_head and not head.startswith(expected_head)):
            return None
        ordinal = int(number)
        if ordinal in found and found[ordinal][0] != head:
            return None
        found[ordinal] = evidence
    return found


def count(sessions: Sequence[tuple[str, dict[str, Any]]]) -> int | None:
    """レーンの実行レビューの回数。1件でも返却を読めなければ、少なく数えずにNoneとする。  pyfltr: allow-comment"""
    results: set[tuple[str, str]] = set()
    for session, raw in sessions:
        rounds = _session_rounds(session, raw, task_documents.task_prompt_inputs(raw["prompt"]))
        if rounds is None:
            return None
        results |= {(head, source or f"{session}:{number}") for number, (head, source) in rounds.items()}
    return len(results) or None


def reviewed_heads(state_root: pathlib.Path, lane: str, worktree: pathlib.Path, since: datetime.datetime | None) -> list[str]:
    """レーンの実行レビューごとの、最後の返却が示すレビューHEADを、新しく動いた順に返す。  pyfltr: allow-comment

    最後に動いたレビューが返却の途中か、読めない時は、前のレビューのHEADで代えずに空で返す。
    """
    lanes: set[str] = set()
    reviews: list[tuple[datetime.datetime, str, str | None, dict[str, Any]]] = []
    for session, payload in _launch_records(state_root):
        info = released_source(payload) if isinstance(payload, dict) else None
        if not isinstance(info, dict) or not isinstance(info.get("prompt"), str):
            continue
        created = display_time.parse_or_utc(info.get("created_at"))
        if created is None or (since is not None and created < since):
            continue
        identity = lane_report_owners.worker_identity(payload)
        if identity is not None and identity[1] == lane and _in_tree(payload, info, worktree):
            lanes.add(session)
        if info.get("task_role") == _REVIEW_ROLE:
            parent = payload.get(session_launchers.LAUNCHER_KEY) or info.get(session_launchers.LAUNCHER_KEY)
            active = display_time.parse_or_utc(info.get("last_model_response_at")) or created
            owner = parent if isinstance(parent, str) else None
            reviews.append((active, session, None if _in_tree(payload, info, worktree) else owner, info))
    mine = [(active, session, info) for active, session, owner, info in reviews if owner is None or owner in lanes]
    heads = [_last_head(session, info) for _active, session, info in sorted(mine, key=lambda item: item[:2], reverse=True)]
    return [head for head in heads if head is not None] if heads and heads[0] is not None else []


def _in_tree(payload: Mapping[str, Any], info: Mapping[str, Any], worktree: pathlib.Path) -> bool:
    cwd = payload.get("cwd") or info.get("cwd")
    return isinstance(cwd, str) and pathlib.Path(cwd).resolve().is_relative_to(worktree.resolve())
