from __future__ import annotations

import json
import pathlib
import re
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, NamedTuple

from agent_toolkit._agents_server import peer_sessions
from agent_toolkit._atk import lane_report, managed_temp
from agent_toolkit._atk.loop import lane_report_owners
from agent_toolkit._common import session_launchers, task_documents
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
    "レビュー開始時点: ",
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
    runner = peer_sessions.launch_records(state_root)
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


def _return_evidence(session: str, body: str) -> tuple[str, str | None] | None:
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
    if (
        _field(lines, "状態") != "completed"
        or any(line.startswith(("続行できない区分:", "続行できない理由:")) for line in lines)
        or not _OID.fullmatch(_field(lines, "レビュー開始時点"))
        or not _field(lines, "再レビュー").startswith(("要", "不要"))
    ):
        return None
    review_head = _field(lines, "レビューHEAD")
    remaining = _field(lines, "未解決の指摘数")
    return (review_head, source or None) if _OID.fullmatch(review_head) and re.fullmatch(r"[0-9]{1,6}", remaining) else None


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


def _review_plans(value: str) -> frozenset[str]:
    if not value.startswith("["):
        return frozenset({value}) if value else frozenset()
    try:
        items = json.loads(value)
    except ValueError:
        return frozenset()
    return frozenset(items) if isinstance(items, list) and all(isinstance(path, str) for path in items) else frozenset()


def count(lane: str, reports: Sequence[lane_report.LaneReport], sessions: Sequence[tuple[str, dict[str, Any]]]) -> int | None:
    planned = [report for report in reports if report.phase == "plan_ready"]
    plans = {plan for report in planned for plan in report.plan_files}
    required = {plan for report in planned if report.merge for plan in report.plan_files}
    targets = {
        (report.review.head, report.review.record)
        for report in reports
        if report.phase == "integration_ready" and report.review is not None
    }
    if not sessions and not targets and planned and all(report.merge is False for report in planned):
        return 0
    if not plans:
        return None
    observed: dict[frozenset[str], set[int]] = defaultdict(set)
    results: set[tuple[str, int, str]] = set()
    heads: set[str] = set()
    originals: set[tuple[str, str]] = set()
    for session, raw in sessions:
        if raw.get("task_role") != _REVIEW_ROLE:
            continue
        inputs = task_documents.task_prompt_inputs(raw["prompt"])
        group = _review_plans(inputs.get("計画", ""))
        if not group or not group <= plans or inputs.get("レーン識別子", lane) != lane:
            continue
        rounds = _session_rounds(session, raw, inputs)
        if rounds is None:
            return None
        for round_number, (head, source) in rounds.items():
            observed[group].add(round_number)
            if source is None:
                heads.add(head)
                results.add((session, round_number, head))
            else:
                originals.add((head, source))
    if not required <= {plan for group in observed for plan in group} or any(
        sorted(rounds) != list(range(1, len(rounds) + 1)) for rounds in observed.values()
    ):
        return None
    if any(head not in heads and (head, source) not in originals for head, source in targets):
        return None
    return len(results) + len(originals) if results or originals else None
