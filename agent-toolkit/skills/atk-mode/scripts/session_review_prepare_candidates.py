from __future__ import annotations

import collections
import json
import re
import unicodedata
from typing import Any

from agent_toolkit._atk.wi import layout as _wi_layout
from agent_toolkit._atk.wi import sections as _wi_sections
from agent_toolkit._atk.wi import uwi_scan as _uwi_scan
from agent_toolkit._common.quotation_heading import QUOTATION_HEADING
from session_review_prepare_text import _SUMMARY_TOP_COUNT, _clip_utf8, _one_line

MANDATORY_KINDS = frozenset(
    {
        "user-intervention",
        "confirmation-request",
        "wi-user-response",
        "definition-body-read",
        "definition-read-unresolved",
        "escalation",
    }
)
"""評価を必須とする候補種別。

`escalation`（`続行できない理由:`を含む返却）は担当の作業遂行不能を示すため、後続で回復しても個別に評価する。
必須でない候補として残すと、振り返り結果報告が既存の対策へ集約したかどうかを候補ごとに追跡できなかった。

ユーザー介入、ユーザー確認（選択肢どおりの回答と投入したUWI）、WIの記入欄の是正は、
前例の有無によらず評価を要し、除外区分は`agent-basics:bugfix`の
`agent-toolkit:interpret-user-input/SKILL.md`「ユーザー介入と確認の判定」で確かめる。探索の深さと再発防止策の要否は`agent-basics:bugfix/references/prevention-and-ci.md`「害と費用の比べ方」に従う。
参照資料を読み込まなくても必須だと分かるよう候補一覧と1行JSONへ示し、
振り返り結果報告は各候補の扱いを候補IDで示す（書式は`agent-toolkit:review-session/references/report-formats-retrospective.md`「振り返り結果報告のフォーマット」）。
`definition-body-read`と`definition-read-unresolved`は、準備が起動準備の疑いあり（`launch_check`の`status`が`suspected`）と
判定した発生位置を1件以上含む候補だけを必須とする。未確定の候補は読んだ手順書を特定できないため、
準備は役割名を照合せず、同じ記録の後続に担当の起動か起動未確定の呼び出しがあるかで判定する。
`launch_check`は確認した起動の位置と、役割を特定できない起動・起動未確定の位置を別の欄に持つ。判定の条件は`is_mandatory`が持つ。
pyfltr: allow-comment
"""


def is_mandatory(candidate: dict[str, Any]) -> bool:
    kind = candidate["candidate_kind"]
    if kind not in MANDATORY_KINDS:
        return False
    if kind not in {"definition-body-read", "definition-read-unresolved"}:
        return True
    return any(
        isinstance(call, dict)
        and isinstance(call.get("launch_check"), dict)
        and call["launch_check"].get("status") == "suspected"
        for call in candidate.get("calls", [])
    )


_SIMILAR_RECORD_KINDS = frozenset({"user-intervention", "wi-user-response"})
"""過去の同種記録を添える候補種別。ユーザーの発話を本文に持つ種別に限る。"""


_SIMILAR_SECTIONS = (QUOTATION_HEADING, "回答", "ユーザーコメント")
"""過去の同種記録を探すWIの節。ユーザーの発話を逐語で保持する節に限り、エージェントが書いた本文との一致を除く。"""


_SIMILAR_MIN_SENTENCE = 20


_SIMILAR_NGRAM = 5


_SIMILAR_RATIO = 0.8
"""過去の同種記録の一致条件。空白を除きNFKC正規化した20字以上の文の文字5-gramのうち8割以上を節の本文が含む場合に一致とする。

過去の振り返りの`user-intervention`候補207件とprivate-notesの全WIで比べ、12字以上・6割以上の条件では
スキル展開の定型文などの短い文が多数のWIへ一致した。20字以上・8割以上では、包含率9割5分未満の一致が
同じ是正の言い換えと同じ環境のログに限られ、無関係な一致は観測されなかった。
"""


_FAILURE_KINDS = frozenset({"command-failure", "tool-failure"})


_FAILURE_LEDGER_DAYS = 30


def _readable_entry_text(text: str) -> str:
    try:
        entry = json.loads(text)
    except json.JSONDecodeError:
        return text
    if not isinstance(entry, dict):
        return text
    parts: list[str] = []
    for container in (entry.get("message"), entry.get("payload")):
        if not isinstance(container, dict):
            continue
        for key in ("content", "output", "message"):
            parts.extend(_text_parts(container.get(key)))
    attachment = entry.get("attachment")
    if isinstance(attachment, dict):
        for key in ("prompt", "content"):
            parts.extend(_text_parts(attachment.get(key)))
    joined = "\n".join(part for part in parts if part.strip())
    return joined or text


def _text_parts(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                for key in ("text", "content"):
                    parts.extend(_text_parts(item.get(key)))
        return parts
    return []


def _candidate_bodies(candidate: dict[str, Any], evidence: dict[str, Any]) -> tuple[list[str], str]:
    bodies: list[str] = []
    for event in evidence.get("events", []):
        if event.get("kind") != "detail":
            continue
        for key in ("text", "input", "command", "stderr", "error"):
            value = event.get(key)
            if isinstance(value, str) and value.strip():
                bodies.append(_readable_entry_text(value) if key == "text" else value)
            elif value is not None and key in {"input", "command", "error"}:
                bodies.append(json.dumps(value, ensure_ascii=False))
    return bodies, bodies[0] if bodies else str(candidate.get("text", ""))


def _provenance_text(records: list[str], timeline: list[dict[str, Any]]) -> str:
    provenance = {
        str(event["record"]): event
        for event in timeline
        if event.get("kind") == "record-provenance" and isinstance(event.get("record"), str)
    }

    def describe(record: str) -> str:
        item = provenance.get(record)
        if item is None:
            return f"{record}=由来を取得できなかった"
        source = item.get("source_record")
        if not isinstance(source, str):
            return f"{record}={'メイン' if item.get('role') == 'main' else '起動元なし'}"
        parent = provenance.get(source)
        if parent is None:
            parent_text = "起動元の由来を取得できなかった"
        elif parent.get("role") == "main" and not parent.get("source_record"):
            parent_text = "メイン"
        else:
            parent_text = f"役割文書{parent.get('role_document') or 'なし'}"
        line = item.get("source_line")
        return (
            f"{record}=役割文書{item.get('role_document') or 'なし'}・mode {item.get('mode') or '不明'}・"
            f"起動元{source}{f':{line}' if line is not None else ''}（{parent_text}）"
        )

    return "由来: " + "; ".join(describe(record) for record in dict.fromkeys(records))


def _normalize_for_similarity(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split())


def _ngrams(text: str) -> set[str]:
    return {text[index : index + _SIMILAR_NGRAM] for index in range(len(text) - _SIMILAR_NGRAM + 1)}


def _sentences(text: str) -> list[set[str]]:
    pieces = re.split(r"[。！？!?\n]", text)
    return [_ngrams(piece) for piece in map(_normalize_for_similarity, pieces) if len(piece) >= _SIMILAR_MIN_SENTENCE]


class _PastIndex:
    """過去WIの節のn-gramの転置索引。候補ごとの照合は文のn-gramの出現先だけを数え、全節との総当たりをしない。

    pyfltr: allow-comment
    """

    def __init__(self, records: list[tuple[str, str, str, list[set[str]]]]) -> None:
        self.records = records
        self.postings: dict[str, list[tuple[int, int]]] = collections.defaultdict(list)
        for record_index, (_filename, _state, _title, sections) in enumerate(records):
            for section_index, grams in enumerate(sections):
                for gram in grams:
                    self.postings[gram].append((record_index, section_index))

    def matching_records(self, sentences: list[set[str]]) -> set[int]:
        matched: set[int] = set()
        for sentence in sentences:
            shared: collections.Counter[tuple[int, int]] = collections.Counter()
            for gram in sentence:
                shared.update(self.postings.get(gram, ()))
            threshold = _SIMILAR_RATIO * len(sentence)
            matched.update(record for (record, _section), count in shared.items() if count >= threshold)
        return matched


def _past_wi_sections() -> _PastIndex:
    root = _uwi_scan.private_notes_root()
    if root is None:
        return _PastIndex([])
    records: list[tuple[str, str, str, list[set[str]]]] = []
    for path in _wi_layout.iter_entry_paths(root):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError, UnicodeError:
            continue
        state = _wi_layout.entry_state_of(path, text)
        sections = _wi_sections.h2_sections(text)
        grams = [_ngrams(_normalize_for_similarity(sections[name])) for name in _SIMILAR_SECTIONS if sections.get(name)]
        if grams:
            records.append((path.name, state, _wi_sections.title(text), grams))
    return _PastIndex(records)


def _similar_records(text: str, past: _PastIndex, *, exclude: str | None) -> list[tuple[str, str, str]]:
    matched = past.matching_records([sentence for sentence in _sentences(text) if sentence])
    return sorted(
        (filename, state, title)
        for filename, state, title, _sections in (past.records[index] for index in matched)
        if filename != exclude
    )


def _candidates_document(
    candidates: list[dict[str, Any]],
    summary: dict[str, Any],
    timeline: list[dict[str, Any]],
    detail_command: str,
    single_failures: list[dict[str, Any]],
) -> str:
    counts = collections.Counter(str(item["candidate_kind"]) for item in candidates)
    mandatory = [item for item in candidates if is_mandatory(item)]
    lines = [
        "# 問題候補",
        "",
        f"- 候補: {len(candidates)}件（"
        + ("、".join(f"{kind} {count}件" for kind, count in sorted(counts.items())) or "なし")
        + "）",
        f"- 評価が必須: {len(mandatory)}件。全IDは保存索引のmandatory=trueで確認する。",
        "全候補ID・必須性・詳細への対応・過去の同種記録はbundle/review-index.jsonlに保持する。"
        "候補の全欄はbundle/candidates.jsonl、全文証拠の対応はbundle/candidate-evidence.jsonlを使う。",
        "各候補の表示は代表位置と概要であり、全発生位置・質問と選択肢・実回答・操作入力・由来は保存証拠で確認する。",
        f"原記録の全文は`{detail_command} --detail <記録位置>`で取得する。",
        "表示から省いた候補も全件対応付け、必須候補は全て評価する。"
        "探索の深さと対策の要否はbugfixの重大度判断に従う。"
        "definition-body-readは、準備が起動準備の疑いあり（calls[].launch_check.status=suspected）と判定した読取だけを分類し、判定済み（cleared）の読取は判定理由を確かめるだけでよい。"
        "launch_linesは同じ役割を確認した起動、role_unresolved_launch_linesは役割を特定できない起動であり、後者だけの位置を同じ役割の起動と扱わない。"
        "definition-read-unresolvedも、後続に担当の起動か起動未確定の呼び出しがある（launch_check.status=suspected）発生位置だけについて取得の有無・目的・結果の成否を別々に判定し、clearedの位置は判定理由を確かめるだけでよい。launch_linesは確認した起動、unresolved_launch_linesは起動を否定できない呼び出し（起動未確定）であり、後者を確認済みの起動と扱わない。内側CommandExecutionを結び付けた候補は、外側セルと内側実行の両方の位置を保存索引で確認する。分類と起動準備の違反への対策必須化は`agent-toolkit:review-session/SKILL.md`「定義本文の読込の判定」に従う。",
        "",
        "## 記録の由来",
        "",
    ]
    records = sorted({str(locator["record"]) for item in candidates for locator in item.get("locators", [])})
    aliases = {record: f"r{index}" for index, record in enumerate(records, 1)}
    for record in records[:_SUMMARY_TOP_COUNT]:
        lines.append(f"- {aliases[record]}: {_clip_utf8(_provenance_text([record], timeline), 350)}")
    if len(records) > _SUMMARY_TOP_COUNT:
        lines.append(f"他{len(records) - _SUMMARY_TOP_COUNT}記録の由来はbundle/timeline.jsonlのrecord-provenanceを参照する。")
    lines.extend(["", "## 候補索引", ""])

    per_candidate = min(400, max(70, 55_000 // max(1, len(candidates))))
    omitted: collections.Counter[str] = collections.Counter()
    budget = 58_000
    used = len("\n".join(lines).encode("utf-8"))
    for candidate in candidates:
        kind = str(candidate["candidate_kind"])
        first: dict[str, Any] = next(iter(candidate.get("locators", [])), {})
        record = str(first.get("record", ""))
        location = f"{aliases.get(record, record)}:{first.get('line', '?')}"
        readable = candidate.get("failure_summary", candidate.get("text", ""))
        contexts = candidate.get("assistant_context")
        if isinstance(contexts, list) and contexts and isinstance(contexts[0], dict):
            readable = contexts[0].get("question", readable)
        required = "、評価が必須" if is_mandatory(candidate) else ""
        sessions = f"、{candidate['failure_session_count']}セッション" if "failure_session_count" in candidate else ""
        prefix = (
            f"- {candidate['candidate_id']} {kind}（発生"
            f"{candidate.get('occurrence_count', candidate.get('count', 1))}件{sessions}{required}）: "
        )
        row = prefix + _clip_utf8(_one_line(str(readable)), max(0, per_candidate - len(prefix.encode("utf-8"))))
        row += f"（{location}）"
        size = len(row.encode("utf-8")) + 1
        if used + size > budget:
            omitted[kind] += 1
            continue
        lines.append(row)
        used += size
    if omitted:
        lines.extend(
            [
                "",
                "表示から省いた候補（全IDと詳細はbundle/review-index.jsonl）: "
                + "、".join(f"{kind} {count}件" for kind, count in sorted(omitted.items())),
            ]
        )
    if not candidates:
        lines.append("候補として残す問題は無かった。")
    excluded = "、".join(f"{name} {count}件" for name, count in sorted(summary.get("excluded", {}).items())) or "なし"
    lines.extend(
        [
            "",
            f"単発の失敗{len(single_failures)}件は同じ索引のsingle-failureとして保持する。",
            "候補から除いた件数: " + _clip_utf8(excluded, 1200),
        ]
    )
    return "\n".join(lines) + "\n"
