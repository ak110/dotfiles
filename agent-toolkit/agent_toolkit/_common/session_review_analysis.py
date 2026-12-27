from __future__ import annotations

import json
import pathlib
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from agent_toolkit._common import (
    atomic_file,
    display_time,
    markdown_headings,
    review_batch_observation,
    session_review,
    session_review_lines,
)

_INITIAL = "未着手"
UWI_THREADS_HEADING = "## UWIスレッド単位の振り返り"


def _analysis_ids(targets: list[session_review.PendingGeneration]) -> list[str]:
    counts = Counter(target.session_id for target in targets)
    return [f"{target.host}:{target.session_id}" if counts[target.session_id] > 1 else target.session_id for target in targets]


def _fence(text: str) -> str:
    longest = max((len(match.group(0)) for match in re.finditer(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def _uwi_thread_section(uwi_threads: Sequence[Mapping[str, Any]]) -> list[str]:
    if not uwi_threads:
        return []
    rows = [
        UWI_THREADS_HEADING,
        "",
        "対象期間にユーザー投稿か終了があったUWIのうち、複数セッションが関わったものまたは2往復以上のスレッドを一覧と全文で示す。",
        review_batch_observation.states_guide(review_batch_observation.TARGET_STATES),
        "",
        "| WIファイル | 状態 | 対象リポジトリ | 往復数 | 関与セッション | 結論 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for item in uwi_threads:
        sessions = "、".join(str(s) for s in (item.get("sessions") or ())) or "なし"
        cells = (
            str(item.get("wi_file") or ""),
            _INITIAL,
            str(item.get("target_repo") or "不明"),
            f"{item.get('rounds', 0)}往復",
            sessions,
            "なし",
        )
        rows.append("| " + " | ".join(cell.replace("|", "&#124;") for cell in cells) + " |")
    rows.append("")
    for item in uwi_threads:
        transcript = str(item.get("transcript") or "")
        fence = _fence(transcript)
        rows.extend(
            (
                f"### {item.get('wi_file')}: {item.get('title') or ''}".rstrip(": "),
                "",
                f"{fence}text",
                transcript,
                fence,
                "",
            )
        )
    return rows


def ensure(
    writer: session_review.BatchWriter,
    *,
    uwi_threads: Sequence[Mapping[str, Any]] = (),
) -> pathlib.Path:
    path = session_review.batch_analysis_path(writer.path)
    with session_review.locked():
        if path.exists():
            return path
        batch = writer.load()
        manifest_fields = batch.model_extra or {}
        prepared = {(item.get("host"), item.get("session_id")): item for item in batch.prepared}
        lines = [
            f"# 振り返り分析記録: {batch.run_id}",
            "",
            f"- 開始時刻: {display_time.format_display_iso(manifest_fields.get('started_at') or '')}",
            f"- 報告先: {manifest_fields.get('target_repo') or '不明'}",
            "",
            "## 対象ごとの分析",
            "",
            review_batch_observation.states_guide(review_batch_observation.TARGET_STATES),
            "",
            "| 対象ID | 状態 | conversation_path | candidates_path | stats_path | reference_document |"
            " partial_analysis | mandatory_candidates | 欠測・回復した範囲 | 結論 |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for target, analysis_id in zip(batch.targets, _analysis_ids(batch.targets), strict=True):
            item = prepared.get((target.host, target.session_id), {})
            fields = (
                analysis_id,
                _INITIAL,
                item.get("conversation_path"),
                item.get("candidates_path"),
                item.get("stats_path"),
                item.get("reference_document"),
                str(bool(item.get("partial_analysis"))).lower(),
                json.dumps(item.get("mandatory_candidates", []), ensure_ascii=False),
                json.dumps(
                    {key: item[key] for key in ("unconfirmed_scope", "recovered_record_lines") if item.get(key)},
                    ensure_ascii=False,
                )
                if item.get("partial_analysis")
                else None,
                None,
            )
            lines.append("| " + " | ".join(str(field or "なし").replace("|", "&#124;") for field in fields) + " |")
        lines.append("")
        lines.extend(_uwi_thread_section(uwi_threads))
        lines.extend(session_review_lines.table(session_review_lines.ids_of(manifest_fields)))
        lines.extend(
            (
                "## 横断の集計",
                "",
                review_batch_observation.states_guide(review_batch_observation.AGGREGATE_STATES),
                "",
                *(f"- {label}: {_INITIAL}" for label in review_batch_observation.AGGREGATE_ROWS),
                "",
            )
        )
        atomic_file.atomic_write(path, "\n".join(lines))
    return path


def unfinished(manifest: pathlib.Path, batch: session_review.ReviewBatch) -> tuple[str, ...]:
    path = session_review.batch_analysis_path(manifest)
    states: dict[str, list[tuple[str, str]]] = {}
    text = markdown_headings.without_literal_blocks(path.read_text(encoding="utf-8"))
    for line in text.partition("## 対象ごとの分析\n")[2].splitlines():
        if line.startswith("## "):
            break
        if line.startswith("|") and line.count("|") >= 3:
            _, session_id, state, rest = line.split("|", 3)
            conclusion = rest.rstrip().removesuffix("|").rpartition("|")[2]
            states.setdefault(session_id.strip(), []).append((state.strip(), conclusion))
    mandatory = {(item.get("host"), item.get("session_id")): item.get("mandatory_candidates") or [] for item in batch.prepared}
    missing = []
    for target, analysis_id in zip(batch.targets, _analysis_ids(batch.targets), strict=True):
        rows = states.get(analysis_id, [])
        if len(rows) != 1 or not review_batch_observation.TARGET_STATES.get(rows[0][0], (False, ""))[0]:
            missing.append(analysis_id)
        elif left := _unmentioned(rows[0][1], mandatory.get((target.host, target.session_id), [])):
            missing.append(f"{analysis_id}の結論に扱いの無い必須候補（{'、'.join(left)}）")
    missing.extend(session_review_lines.unfinished(path, session_review_lines.ids_of(batch.model_extra or {})))
    missing.extend(_unfinished_uwi_threads(text))
    return tuple(missing)


def _unfinished_uwi_threads(text: str) -> list[str]:
    section = text.partition(f"{UWI_THREADS_HEADING}\n")[2]
    if not section:
        return []
    unfinished_items: list[str] = []
    for line in section.splitlines():
        if line.startswith("## ") or line.startswith("### "):
            break
        if not (line.startswith("|") and line.count("|") >= 3):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 2 or cells[0] in ("WIファイル", "---") or cells[0].startswith("---"):
            continue
        wi_file, state = cells[0], cells[1]
        conclusion = cells[-1] if len(cells) >= 6 else ""
        if not review_batch_observation.TARGET_STATES.get(state, (False, ""))[0]:
            unfinished_items.append(f"{wi_file}（状態が未完了）")
        elif conclusion in ("", "なし"):
            unfinished_items.append(f"{wi_file}（結論が空か「なし」。問題と対策か「問題なし」を書く）")
    return unfinished_items


def _unmentioned(conclusion: str, candidates: list[str]) -> list[str]:
    """連続する候補は`c0012〜c0020`のようにまとめて書ける。 pyfltr: allow-comment(判断の理由)"""
    named = {int(number) for number in re.findall(r"c(\d+)", conclusion)}
    for first, last in re.findall(r"c(\d+)\s*[〜～~–-]\s*c?(\d+)", conclusion):
        named.update(range(int(first), int(last) + 1))
    return [candidate for candidate in candidates if int(candidate.removeprefix("c")) not in named]
