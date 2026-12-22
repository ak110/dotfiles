"""反映後の観測の再開記録の値と、本文に出す表示。

判定はfrontmatterの`observation`の値だけを読む。本文の節は値から作った表示であり、見出しや項目名を直しても判定は変わらない。
値を書くのは`atk wi record-observation`だけとする。  pyfltr: allow-comment
"""

from __future__ import annotations

import dataclasses
import datetime
import functools
import json
import re
from collections.abc import Mapping
from typing import Any

import markdown_it

from agent_toolkit._atk.wi import entry_text, frontmatter
from agent_toolkit._atk.wi.constants import OBSERVATION_KEY, OBSERVATION_RESUME_HEADING
from agent_toolkit._common.markdown_headings import normalize_newlines

END = "<!-- atk:observation-record:end -->"
_MARKDOWN = markdown_it.MarkdownIt("gfm-like", {"html": True, "linkify": False})
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")

RESUME_OBSERVE = "observe"
RESUME_REIMPLEMENT = "reimplement"
RESUME_LABELS = {RESUME_OBSERVE: "反映後の観測だけが残る", RESUME_REIMPLEMENT: "再実装へ戻す"}
WAITING_NONE = "none"


@dataclasses.dataclass(frozen=True)
class Reflection:
    """観測先へ反映した事実。  pyfltr: allow-comment"""

    head: str
    confirmed_at: str
    result: str


@dataclasses.dataclass(frozen=True)
class Observation:
    resume: str
    commit: str | None = None
    remaining: str | None = None
    earliest: str | None = None
    """観測できる最も早い時刻。不明ならNone。  pyfltr: allow-comment"""
    deadline: str | None = None
    plan: str | None = None
    reflection: Reflection | None = None
    waiting: str | None = None
    recorded_at: str | None = None
    """記録した時刻。本文から変換した値では不明なのでNone。  pyfltr: allow-comment"""
    partials: int = 0
    """記録した時点で本文にあった途中成果の統合記録の数。後に増えていれば、途中成果の方が新しい。  pyfltr: allow-comment"""

    @property
    def observing(self) -> bool:
        return self.resume == RESUME_OBSERVE


_STRINGS = ("commit", "remaining", "earliest", "deadline", "plan", "waiting", "recorded_at")


def of(metadata: Mapping[str, Any]) -> Observation | None:
    """frontmatterから値を読む。区分を読めない値は記録なしとする。  pyfltr: allow-comment"""
    raw = metadata.get(OBSERVATION_KEY)
    if not isinstance(raw, Mapping) or raw.get("resume") not in RESUME_LABELS:
        return None
    reflected = raw.get("reflection")
    fields = [reflected.get(name) for name in ("head", "confirmed_at", "result")] if isinstance(reflected, Mapping) else []
    partials = raw.get("partials")
    return Observation(
        raw["resume"],
        **{name: value for name in _STRINGS if isinstance(value := raw.get(name), str)},
        reflection=Reflection(*fields) if fields and all(isinstance(value, str) for value in fields) else None,
        partials=int(partials) if isinstance(partials, str) and partials.isdecimal() else 0,
    )


def read(text: str) -> Observation | None:
    if f"\n{OBSERVATION_KEY}:" not in text:
        return None
    parsed = entry_text.parse_frontmatter(text)
    return of(parsed[0]) if parsed is not None else None


def to_metadata(value: Observation) -> dict[str, Any]:
    """未設定の項目を除いた保存値を返す。frontmatterは値を文字列で読むため、数も文字列で書く。  pyfltr: allow-comment"""
    return {key: item for key, item in dataclasses.asdict(value).items() if item is not None} | {
        "partials": str(value.partials)
    }


def render(value: Observation) -> str:
    """本文に出す表示を作る。  pyfltr: allow-comment"""
    lines = [f"## {OBSERVATION_RESUME_HEADING}", "", f"- 再開区分: {RESUME_LABELS[value.resume]}"]
    if value.commit:
        lines.append(f"- 実装commit: {value.commit}")
    if remaining := (value.remaining or "").strip():
        rows = remaining.split("\n")
        lines += (
            [f"- 残る条件: {remaining}"] if len(rows) == 1 else ["- 残る条件:", "", *(f"  {row}".rstrip() for row in rows), ""]
        )
    if value.observing:
        lines += [f"- 観測できる最も早い時刻: {value.earliest or '不明'}", f"- 確認期限: {value.deadline or '不明'}"]
    if value.plan:
        lines.append(f"- 計画: {value.plan}")
    if value.reflection is not None:
        evidence = {
            "公開HEAD": value.reflection.head,
            "反映確認時刻": value.reflection.confirmed_at,
            "結果": value.reflection.result,
        }
        lines.append(f"- 観測先への反映: {json.dumps(evidence, ensure_ascii=False)}")
    if value.waiting == WAITING_NONE:
        lines.append("- 観測待機: なし")
    return "\n".join([*lines, "", END, ""])


@dataclasses.dataclass(frozen=True)
class Section:
    heading: str
    start: int
    body_start: int
    stop: int
    boundaries: tuple[int, ...]


def sections(text: str) -> list[Section]:
    return list(_sections(text))


@functools.lru_cache(maxsize=1024)
def _sections(text: str) -> tuple[Section, ...]:
    """一覧1回が同じ本文を何度も調べるため、解析を本文ごとに1回にする。  pyfltr: allow-comment"""
    source = normalize_newlines(text)
    parsed = frontmatter.parse_frontmatter(source)
    body = parsed[1] if parsed else source.removeprefix("\ufeff")
    offset = source[: len(source) - len(body)].count("\n")
    tokens = _MARKDOWN.parse(body)
    heads = [
        (token.map[0] + offset, token.map[1] + offset, tokens[index + 1].content.strip())
        for index, token in enumerate(tokens[:-1])
        if token.type == "heading_open" and token.level == 0 and token.markup == "##" and token.map is not None
    ]
    markers = [
        token.map[0] + offset
        for token in tokens
        if token.type == "html_block" and token.level == 0 and token.map is not None and token.content == END + "\n"
    ]
    total = len(source.split("\n"))
    return tuple(
        Section(name, start, body_start, stop, tuple(i for i in markers if body_start <= i < stop))
        for (start, body_start, name), stop in zip(heads, [row[0] for row in heads[1:]] + [total], strict=False)
    )


def records(text: str) -> list[Section]:
    if OBSERVATION_RESUME_HEADING not in text:
        return []
    return [section for section in sections(text) if section.heading == OBSERVATION_RESUME_HEADING]


def line_segments(text: str) -> list[str]:
    return re.findall(r"[^\r\n]*(?:\r\n?|\n)|[^\r\n]+$", text)


def for_display(text: str) -> str:
    all_records = records(text)
    if not all_records or len(all_records[-1].boundaries) != 1:
        return text
    lines = line_segments(text)
    del lines[all_records[-1].boundaries[0]]
    return "".join(lines)


def reflection_problems(value: Reflection, now: float) -> list[str]:
    """反映の事実の誤りを返す。保存と進捗点検が共有する。  pyfltr: allow-comment

    公開HEADが実装commitを含むかの判定はリポジトリを読むため、読む側だけが行う。
    """
    problems = []
    if not _OID.fullmatch(value.head):
        problems.append("公開HEADが完全OID（40桁か64桁の小文字16進）ではない")
    try:
        parsed = datetime.datetime.fromisoformat(value.confirmed_at)
    except ValueError:
        parsed = None
    if parsed is None or parsed.tzinfo is None:
        problems.append("反映確認時刻が時差付きのISO 8601ではない")
    elif parsed.timestamp() > now:
        problems.append("反映確認時刻が未来の時刻である")
    if not value.result.strip():
        problems.append("結果が空である")
    return problems


def is_oid(value: str) -> bool:
    return _OID.fullmatch(value) is not None
