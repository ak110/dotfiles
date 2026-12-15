"""hook通知の判定で共有する区分・記録の出来事・判定結果と、会話の流れの読込。  pyfltr: allow-comment

`classify.py`と判定器のモジュール（`notice_audit_detectors.py`、`notice_audit_same_target.py`）から使う。
"""

from __future__ import annotations

import bisect
import collections
import dataclasses
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import NotRequired, TypedDict

ON_TIME = "期限内に実行"
LATE = "遅れて実行"
SURFACE = "表面上の応答のみ・未実行"
UNKNOWN = "判定不能"
NO_ACTION = "行動要求なし"
CATEGORIES = (ON_TIME, LATE, SURFACE, UNKNOWN, NO_ACTION)

SKILL_PATTERNS = {
    name: rf"{prefix}:{name}\b|[/{{,]{name}[}},][^\s]*SKILL\.md|[/\"']{name}/SKILL\.md"
    for prefix, name in (
        ("agent-basics", "search"),
        ("agent-basics", "check-execution"),
        ("agent-basics", "writing-standards"),
        ("agent-basics", "bugfix"),
        ("agent-toolkit", "atk-mode"),
    )
}
for _name in list(SKILL_PATTERNS):
    SKILL_PATTERNS[_name] += rf"|for \w+ in [^;\n]*\b{_name}\b[^;\n]*;[\s\S]*SKILL\.md"
SKILL_PATTERNS["atk-mode"] += r"|skills/atk-mode['\"]?\s[\s\S]*\$\{?\w+\}?/SKILL\.md"
SEND_TOOLS = ("send_to_user",)
FILE_TOKEN = re.compile(r"[\w.-]+(?:/[\w.-]+)*\.(?:md|py|js|ts|json|jsonl|toml|yaml|yml|txt|log|sh|css|html|tsv|patch)\b")
NOISE_TOOLS = {"exec", "wait", "Poll", "describeTool", "searchTools"}


@dataclasses.dataclass
class Event:
    record: str
    line: int
    kind: str
    tool: str
    text: str
    role: str | None
    delivery: str | None


@dataclasses.dataclass
class Verdict:
    category: str
    action_line: int | None
    note: str


class Stream:
    def __init__(self, events: list[Event]) -> None:
        self.events = sorted(events, key=lambda e: e.line)
        self.lines = [e.line for e in self.events]
        self.turn_starts = [e.line for e in self.events if self._is_turn_start(e)]

    @staticmethod
    def _is_turn_start(event: Event) -> bool:
        return (event.kind == "utterance" and event.role == "user") or event.kind == "delegation-request"

    def after(self, line: int) -> list[Event]:
        return self.events[bisect.bisect_right(self.lines, line) :]

    def calls_after(self, line: int) -> list[Event]:
        return [e for e in self.after(line) if e.kind == "tool-call" and e.tool not in NOISE_TOOLS]

    def turn_end(self, line: int) -> int:
        index = bisect.bisect_right(self.turn_starts, line)
        return self.turn_starts[index] if index < len(self.turn_starts) else 10**12

    def sends_after(self, line: int) -> list[Event]:
        return [
            e
            for e in self.after(line)
            if (e.kind == "tool-call" and any(t in e.tool for t in SEND_TOOLS))
            or (e.kind == "tool-call" and e.tool == "REPL" and "send_to_user" in e.text)
            or (e.kind == "utterance" and e.role == "assistant")
        ]


def first_match(events: list[Event], pattern: str) -> Event | None:
    regex = re.compile(pattern)
    return next((e for e in events if regex.search(e.text)), None)


def by_deadline(action: Event | None, deadline: int, note: str) -> Verdict:
    if action is None:
        return Verdict(SURFACE, None, note + "。記録の終わりまで該当操作なし")
    if action.line < deadline:
        return Verdict(ON_TIME, action.line, note)
    return Verdict(LATE, action.line, note)


class Notice(TypedDict):
    """hook通知1件。`per_notice.py`が書く項目に、`classify.py`が判定の途中と結果の項目を足す。  pyfltr: allow-comment"""

    record: str
    line: int
    timestamp: str | None
    occurrence: str
    hook: str
    hook_name: str | None
    tag: str
    kind_text: str
    body: str
    _rule: NotRequired[tuple[re.Pattern[str], str, str, Detector]]
    _next_same: NotRequired[int]
    _from: NotRequired[int]
    _underlying: NotRequired[list[Notice]]
    category: NotRequired[str]
    action_line: NotRequired[int | None]
    note: NotRequired[str]
    family: NotRequired[str]
    action: NotRequired[str]
    cause: NotRequired[str]
    judgment: NotRequired[str]


Detector = Callable[[Notice, Stream], Verdict]


def load_streams(path: Path) -> dict[str, Stream]:
    events: dict[str, list[Event]] = collections.defaultdict(list)
    with path.open(encoding="utf-8") as handle:
        for raw in handle:
            d = json.loads(raw)
            if "record" not in d or d["kind"] not in {"tool-call", "utterance", "tool-failure", "delegation-request"}:
                continue
            events[d["record"]].append(
                Event(
                    d["record"],
                    d["line"],
                    d["kind"],
                    d.get("tool") or "",
                    d.get("text") or "",
                    d.get("role"),
                    d.get("delivery"),
                )
            )
    return {record: Stream(items) for record, items in events.items()}
