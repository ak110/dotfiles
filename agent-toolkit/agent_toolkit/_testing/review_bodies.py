from pathlib import Path

from agent_toolkit._review import similar_review


def issue_body(summary: str, classification: str | None = None) -> str:
    lines = [summary, "類似見直し完了件数: 3", "検収: 修正後の版で該当箇所の契約を確かめる"]
    if classification is not None:
        lines.append(f"区分: {classification}")
    return "\n".join(lines)


def response_body(summary: str, *, acceptance: str | None = None, similar: int = 0, axes: str | None = None) -> str:
    body = (
        f"違反を確認した規定: 指摘が示した規定\n類似見直し完了件数: {similar}\n"
        f"採用する修正範囲: {summary}\n採用しない修正方針: なし"
    )
    body = body if acceptance is None else f"{body}\n検収結果: {acceptance}"
    return body if axes is None else f"{body}\n同じ原因の軸: {axes}"


def reason_body(summary: str) -> str:
    return f"根拠の所在: {summary}\n判断主体: メイン"


def similar_review_record(table: Path, *row_ids: int) -> Path:
    record = similar_review.record_path(table)
    record.write_text(
        "".join(
            f"{similar_review.section_heading(row_id)}\n\n"
            "- 検索: `rg 同じ原因` を全体\n- module.py:20: 同じ原因あり・修正済み\n\n"
            for row_id in row_ids
        ),
        encoding="utf-8",
    )
    return record
