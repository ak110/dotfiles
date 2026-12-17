"""スーパーバイザーがオーケストレーターへ送る伝言と契約の行の文面。  pyfltr: allow-comment"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from agent_toolkit._atk.loop import periodic
from agent_toolkit._atk.loop.periodic_notices import periodic_notice
from agent_toolkit._atk.loop.supervisor_records import AUDIT_LINE_FINDINGS, AUDIT_LINE_QUIET, KEPT_HEADING
from agent_toolkit._common import display_time

NOTE_HEADING = "送り手の注記・依頼（ユーザーの指示ではない。依頼の採否はオーケストレーターが決める）"
RECEIPT_LINE = (
    "\n  - 受領時の操作: 指摘の原文と対応済みの範囲を確かめる。是正なら判断を更新する前にagent-basics:bugfixを起動し、"
    "このIDの正式対応の結果か、残る工程・担当・再開条件を残してから処理済みにする（agent-toolkit:process-loop「制約」）。"
)


def periodic_line(job: periodic.Job, done: float | None) -> str:
    title, action = periodic_notice(job.key)
    previous = clock(done) if done is not None else "記録なし"
    line = f"- 定期: {title}の期日（前回 {previous}）。{action}。"
    return line if job.key == "report" else line + f"済んだらatk wi process-loop periodic-done {job.key}で記録する。"


def integration_line(repo: str, branch: str, lanes: list[str]) -> str:
    return (
        f"- 集約の候補: 取り込み先 {repo}（{branch}）で統合を待つレーンが{len(lanes)}本ある"
        f"（統合準備の報告順: {'、'.join(lanes)}）。1本ずつ統合させず、"
        "agent-toolkit:process-wi/SKILL.md「統合の許可（オーケストレーター）」で代表レーンへまとめて渡す組を決める。"
    )


def item_line(item: Mapping[str, Any]) -> str:
    head = f"- [{item['id']}]"
    if "lost" in item:
        return (
            f"{head} 待機記録が古い行を畳んだため、"
            f"スーパーバイザー宛ての担当のturn終了を含みうる行{item['lost']}件を読めなかった。"
            "atk agents list --include-terminatedで担当の状態を確かめる。"
        )
    if "uwi_answered" in item:
        return (
            f"{head} ユーザーがUWI {item['uwi_answered']}（{item.get('target_repo')}）に回答した。"
            f"atk wi show {item['uwi_answered']}で回答を読み、その回答を待っていた作業へ反映する。"
        )
    if "release" in item and "note" in item:
        return (
            f"{head} 送り手が伝言[{item['release']}]を取り消した。理由（送り手の注記）: {item['note']}"
            "\n  - ユーザーが指示を撤回したと理由にあるときだけ、その伝言に基づいて担当へ伝えた指示も取り消す。"
            "それ以外では、その指示に基づく規範・手順と担当への指示を保つ。"
        )
    if "release" in item:
        return f"{head} ユーザーが伝言[{item['release']}]を取り消した。その伝言に基づいて担当へ伝えた指示も取り消す。"
    if "text" in item:
        said = f"、{clock(float(item['said_at']))}の発話" if isinstance(item.get("said_at"), (int, float)) else ""
        line = f"{head} ユーザーの指示（/intervene経由{said}）: {item['text']}"
        if item.get("replaces"):
            line += f"\n  - [{item['id']}]は[{item['replaces']}]を置き換える。前の伝言に基づいて担当へ伝えた指示も直す。"
        if item.get("keep"):
            line += f"\n  - 続けて守る指示。契約の「{KEPT_HEADING[3:]}」に残り、取り消しまで交代の後も有効である。"
            if item.get("until"):
                line += f"外す条件: {item['until']}"
        if item.get("note"):
            line += f"\n  - {NOTE_HEADING}: {item['note']}"
        return line + RECEIPT_LINE
    if "note" in item:
        return f"{head} {NOTE_HEADING}: {item['note']}" + RECEIPT_LINE
    if "audit" in item:
        return f"{head} {AUDIT_LINE_QUIET if item.get('quiet') else AUDIT_LINE_FINDINGS}\n{item['audit']}"
    if "notice" in item:
        return (
            f"{head} 担当 {item.get('session')} がturnの途中で通知を送った。本文 {item.get('body') or '（保存できなかった）'}"
            "\n  本文の事項へ対処する。担当のturnは続いており、終了は別の項目で届く。"
            + _improvement_note(item)
            + _predecessor_note(item)
        )
    body = item.get("body") or "（本文なし）"
    line = f"{head} 担当 {item.get('session')} のturnが終わった。状態 {item.get('status')}。本文 {body}"
    if notices := item.get("notices"):
        line += (
            f"\n  同じ回収で届いた通知（返却の本文とは別）: {notices}"
            "\n  通知のファイルも読み、返却に無い事項（後から失敗したCIのjobなど）にも対処する。"
        )
    if diagnostic := item.get("diagnostic"):
        line += "\n  失敗の診断（同じ追送を再送してよいかの判断に使う）: " + json.dumps(diagnostic, ensure_ascii=False)
    if action := item.get("next_action"):
        line += "\n  次の操作（atk agents waitの案内）: " + str(action).replace("\n", "\n  ")
    return line + _improvement_note(item) + _predecessor_note(item)


def _predecessor_note(item: Mapping[str, Any]) -> str:
    if not (predecessor := item.get("unconfirmed_predecessor")):
        return ""
    return (
        f"\n  前任（{predecessor}）へ送ったが受理を確かめられなかった。atk agents showなどで処置済みかを確かめてから着手する。"
    )


def _improvement_note(item: Mapping[str, Any]) -> str:
    """本文の改善点を受付へ残し、最終応答へ並べない扱い。改善点のない項目では空。  pyfltr: allow-comment"""
    if not (count := item.get("improvements")):
        return ""
    return (
        f"\n  改善点{count}件: 受付（atk run-script improvement-intake）へcaptureし、decideで処置と根拠を残す。"
        "最終応答にはこの改善点の一覧も処置も書かない（他の用件の報告は従来どおり書く）。"
    )


def kept_line(row: Mapping[str, Any]) -> str:
    said = f"、{clock(float(row['said_at']))}の発話" if isinstance(row.get("said_at"), (int, float)) else ""
    text = str(row["text"]).replace("\n", "\n  ")
    until = f"\n  外す条件: {row['until']}" if row.get("until") else ""
    return f"- [{row['id']}]（{clock(float(row['at']))}に受付{said}）{text}{until}"


def clock(at: float) -> str:
    return display_time.format_display_time(at)
