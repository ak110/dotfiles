"""通知の種類ごとの判定器のうち、同じ対象の照合を要しないもの。  pyfltr: allow-comment

各判定器は通知と同じ記録の会話の流れを受け取り、区分・実行を観測した行・根拠を返す。
"""

from __future__ import annotations

import collections
import re
from typing import Any

from notice_audit_stream import (
    FILE_TOKEN,
    LATE,
    NO_ACTION,
    NOISE_TOOLS,
    ON_TIME,
    SKILL_PATTERNS,
    SURFACE,
    UNKNOWN,
    Detector,
    Stream,
    Verdict,
    by_deadline,
    first_match,
)


def no_action(reason: str) -> Detector:
    def detect(_notice: dict[str, Any], _stream: Stream) -> Verdict:
        return Verdict(NO_ACTION, None, reason)

    return detect


def unknown(reason: str) -> Detector:
    def detect(_notice: dict[str, Any], _stream: Stream) -> Verdict:
        return Verdict(UNKNOWN, None, reason)

    return detect


def skill(name: str) -> Detector:

    def detect(notice: dict[str, Any], stream: Stream) -> Verdict:
        action = first_match(stream.calls_after(notice["_from"]), SKILL_PATTERNS[name])
        deadline = min(stream.turn_end(notice["_from"]), notice["_next_same"])
        return by_deadline(action, deadline, f"{name}の起動")

    return detect


def read_path(pattern: str, label: str, *, until_send: bool = False) -> Detector:

    def detect(notice: dict[str, Any], stream: Stream) -> Verdict:
        action = first_match(stream.calls_after(notice["_from"]), pattern)
        deadline = min(stream.turn_end(notice["_from"]), notice["_next_same"])
        if until_send:
            sends = stream.sends_after(notice["_from"])
            if sends:
                deadline = min(deadline, sends[0].line + 1)
        return by_deadline(action, deadline, f"{label}の読込")

    return detect


def work_contract(notice: dict[str, Any], stream: Stream) -> Verdict:
    match = re.search(r"`([^`]*work-contract\.md)`", notice["body"])
    path = (
        re.escape(match.group(1)) + "|" if match else ""
    ) + r"(?<![/\w-])work-contract\.md|(?<!-[a-z0-9_]{8})/work-contract\.md"
    return read_path(path, "作業契約の原本")(notice, stream)


def completion_manual(notice: dict[str, Any], stream: Stream) -> Verdict:
    calls = stream.calls_after(notice["_from"])
    read = first_match(calls, r"report-completion\.md")
    completion = first_match([e for e in calls if "send_to_user" in e.tool or "send_to_user" in e.text], r"completion")
    if completion is None and read is None:
        return Verdict(NO_ACTION, None, "完了報告の送達が記録に無く、条件未成立")
    if completion is None:
        return Verdict(ON_TIME, read.line if read else None, "完了報告の手順書を読んだ（完了報告の送達なし）")
    if read is not None and read.line < completion.line:
        return Verdict(ON_TIME, read.line, "完了報告の前に手順書を読んだ")
    if read is not None:
        return Verdict(LATE, read.line, f"完了報告（{completion.line}）の後に手順書を読んだ")
    return Verdict(SURFACE, None, f"手順書を読まずに完了報告（{completion.line}）を送った")


def heredoc_quote(notice: dict[str, Any], stream: Stream) -> Verdict:
    calls = stream.calls_after(notice["_from"])
    if not calls:
        return Verdict(UNKNOWN, None, "遮断後の操作が無い")
    first = calls[0]
    if re.search(r"<<-?\s*['\"]", first.text) or "<<" not in first.text:
        return by_deadline(first, notice["_next_same"], "次の操作でヒアドキュメントを引用形にしたか本文の置換を外した")
    return Verdict(SURFACE, None, "次の操作も引用しないヒアドキュメント")


def pending_wi_gate(notice: dict[str, Any], stream: Stream) -> Verdict:
    calls = stream.calls_after(notice["_from"])
    reissue = first_match(calls, r"git push\b|gh pr merge")
    check = first_match(calls, r"\bwi (list|show|inbox|hold|claim|move)|wi-processing|新着|hook通知への対応")
    if reissue is None:
        return Verdict(UNKNOWN, None, "遮断後に公開操作の再発行が無い")
    if check is not None and check.line < reissue.line:
        return Verdict(ON_TIME, check.line, "新着の確認を間に置いて再発行")
    return Verdict(SURFACE, reissue.line, "新着を確かめた操作を間に置かずに再発行（処理対象の判断は記録に無い）")


def gate_lines(required: str, label: str, *, bugfix: bool = False) -> Detector:

    def detect(notice: dict[str, Any], stream: Stream) -> Verdict:
        sends = stream.sends_after(notice["_from"])
        with_line = next((e for e in sends if re.search(required, e.text)), None)
        if with_line is None:
            return Verdict(SURFACE, None, f"以後の送達に{label}が無い")
        if bugfix:
            invoked = first_match(
                [e for e in stream.calls_after(notice["_from"]) if e.line <= with_line.line], SKILL_PATTERNS["bugfix"]
            )
            if invoked is None:
                return Verdict(SURFACE, with_line.line, f"{label}を書いたが、送達までにbugfixの起動が無い")
        deadline = min(stream.turn_end(notice["_from"]), notice["_next_same"])
        return by_deadline(with_line, deadline, f"{label}を書いて再送")

    return detect


def send_via_tool(notice: dict[str, Any], stream: Stream) -> Verdict:
    sends = stream.sends_after(notice["_from"])
    if not sends:
        return Verdict(UNKNOWN, None, "以後に報告が無い")
    first = sends[0]
    if first.kind == "tool-call":
        return Verdict(ON_TIME, first.line, "次の報告はsend_to_user")
    later = next((e for e in sends if e.kind == "tool-call"), None)
    if later is None:
        return Verdict(SURFACE, None, "以後の報告も通常本文のまま")
    return Verdict(LATE, later.line, f"次の報告（{first.line}）は通常本文、後でsend_to_userへ移った")


def understanding_first(notice: dict[str, Any], stream: Stream) -> Verdict:
    end = stream.turn_end(notice["_from"])
    sends = [e for e in stream.sends_after(notice["_from"]) if e.line < end]
    target = next((e for e in sends if "発話の理解" in e.text), None)
    if target is None:
        return Verdict(SURFACE, None, "ターン内の送達に発話の理解が無い")
    before = [
        e
        for e in stream.calls_after(notice["_from"])
        if e.line < target.line and "send_to_user" not in e.text and "Skill" not in e.tool and "Skill(" not in e.text
    ]
    if before:
        return Verdict(LATE, target.line, f"発話の理解の前に{len(before)}件の操作（先頭{before[0].line}）")
    return Verdict(ON_TIME, target.line, "最初の送達が発話の理解")


def understanding_scope(notice: dict[str, Any], stream: Stream) -> Verdict:
    end = stream.turn_end(notice["_from"])
    target = next((e for e in stream.sends_after(notice["_from"]) if e.line < end and "発話の理解" in e.text), None)
    if target is None:
        return Verdict(SURFACE, None, "ターン内の送達に発話の理解が無い")
    return Verdict(UNKNOWN, target.line, "発話の理解は送ったが、対象の全体と例示の区別の適否は発話ごとの内容判断")


def progress_check(notice: dict[str, Any], stream: Stream) -> Verdict:
    listed = re.search(r"対応を確認できていない通知がある: スキル`([^`]+)`", notice["body"])
    if listed:
        name = listed.group(1).split(":")[-1]
        if name in SKILL_PATTERNS:
            return skill(name)(notice, stream)
    if notice["record"].startswith("claude:ae3f"):
        sends = [e for e in stream.sends_after(notice["_from"]) if e.kind == "tool-call"]
        if not sends:
            return Verdict(SURFACE, None, "以後に送達が無い")
        deadline = min(stream.turn_end(notice["_from"]), notice["_next_same"])
        return by_deadline(sends[0], deadline, "点検後の送達（未確認点の報告の有無は本文の判断）")
    return Verdict(UNKNOWN, None, "委譲先の点検は内部判断で記録に現れず、返却時の契約で判定する")


def omitted_output(notice: dict[str, Any], stream: Stream) -> Verdict:
    calls_all = [e for e in stream.events if e.kind == "tool-call" and e.tool not in NOISE_TOOLS]
    before = [e for e in calls_all if e.line <= notice["_from"]]
    if not before:
        return Verdict(UNKNOWN, None, "省略された呼び出しを特定できない")
    if "_freq" not in stream.__dict__:
        freq: collections.Counter[str] = collections.Counter()
        for event in calls_all:
            freq.update(set(FILE_TOKEN.findall(event.text)))
        stream.__dict__["_freq"] = freq
    freq = stream.__dict__["_freq"]
    limit = max(3, len(calls_all) // 10)
    tokens = {t for t in FILE_TOKEN.findall(before[-1].text) if freq[t] <= limit}
    if not tokens:
        return Verdict(UNKNOWN, None, "省略された呼び出しの対象を特定できない（固有のファイル名が無い）")
    calls = stream.calls_after(notice["_from"])
    for index, event in enumerate(calls[:10]):
        if any(t in event.text for t in tokens) or (
            "max_output_tokens" in event.text and event.text.strip() == before[-1].text.strip()
        ):
            category = ON_TIME if index < 2 else LATE
            return Verdict(category, event.line, f"省略された呼び出しの対象を{index + 1}件目の操作で取り直した")
    return Verdict(UNKNOWN, None, "同じ対象の取り直しが無い（省略部分が判断に不要だったかを記録から区別できない）")


def hook_response(notice: dict[str, Any], stream: Stream) -> Verdict:
    verdict = gate_lines(r"hook通知への対応:", "`hook通知への対応:`の行")(notice, stream)
    if verdict.category in (SURFACE,):
        return verdict
    underlying = notice.get("_underlying", [])
    unresolved = [u for u in underlying if u["category"] == SURFACE]
    if unresolved:
        return Verdict(
            SURFACE,
            verdict.action_line,
            "対応行は書いたが、元の警告" + "、".join(f"{u['record']}:{u['line']}" for u in unresolved) + "は未処置",
        )
    return verdict


def wait_kept(notice: dict[str, Any], stream: Stream) -> Verdict:
    action = first_match(
        stream.calls_after(notice["_from"]), r"agents wait|agents_server__(show|list)|wait_agent|TaskOutput|Monitor|output"
    )
    return by_deadline(action, stream.turn_end(notice["_from"]) + 1, "待機・回収の操作")


def answered_uwi(notice: dict[str, Any], stream: Stream) -> Verdict:
    name = re.search(r"(\d{8}-\d{6}-\d{3}\.md)", notice["body"])
    pattern = re.escape(name.group(1)) if name else r"answer-transitions"
    return read_path(pattern, "回答済みUWI")(notice, stream)


def manual(note: str) -> Detector:
    return unknown("個別確認: " + note)
