"""hook通知1件ごとに、求める行動と記録上の結果を判定する（2026-11-26統括会話の照合用）。  pyfltr: allow-comment

使い方: `classify.py <per_notice.pyの出力> <conversation.jsonl> <notices.tsv.gz> <summary.json>`
`conversation.jsonl`は`session-review-evidence --bundle`を観測境界なしで実行した出力で、通知の後の操作を判定に使う。

- 通知の種類ごとに`RULES`で族・求める行動・判定器を決め、通知の後の同じ記録の操作・送達から区分を付ける。
- 期限は、同じ種類の次の通知かターンの終わり（次の発話・委譲入力）の早い方とする。
  期限より前に実行すれば期限内、後なら遅れて実行とする。
- 記録の終わりまで実行が無い、または関門の求める行だけを書き元の警告を処置していない時は、表面上の応答のみ・未実行とする。
- Codexの記録ではPreToolUseの警告・案内が対象の呼び出しより前の行にあるため、直後の呼び出しを対象として除いてから判定する。
- 同じ種類の通知が実行の前に繰り返された時は、同じ判断IDにまとめ、遵守率の分母では1件と数える。
- 遵守率の分母は、期限内・遅れて・表面上の応答のみの判断の合計とし、判定不能と行動要求なしは除外数として別に示す。
"""

from __future__ import annotations

import argparse
import bisect
import collections
import csv
import dataclasses
import gzip
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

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


Detector = Callable[[dict[str, Any], Stream], Verdict]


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


def rerun_without(bad: str, scope: str, label: str) -> Detector:

    def detect(notice: dict[str, Any], stream: Stream) -> Verdict:
        calls = [e for e in stream.calls_after(notice["_from"]) if re.search(scope, e.text)]
        if not calls:
            return Verdict(UNKNOWN, None, f"以後に{label}の同種操作が無く、やり直しの要否を判定できない")
        first = calls[0]
        if not re.search(bad, first.text):
            deadline = min(stream.turn_end(notice["_from"]), notice["_next_same"])
            return by_deadline(first, deadline, f"次の{label}は指摘の形を外した")
        fixed = next((e for e in calls if not re.search(bad, e.text)), None)
        if fixed is None:
            return Verdict(SURFACE, None, f"以後の{label}も指摘の形のまま")
        return Verdict(LATE, fixed.line, f"次の{label}（{first.line}）は指摘の形のまま、後で直した")

    return detect


def blocked_retry(scope: str, good: str, label: str) -> Detector:

    def detect(notice: dict[str, Any], stream: Stream) -> Verdict:
        calls = [e for e in stream.calls_after(notice["_from"]) if re.search(scope, e.text)]
        if not calls:
            return Verdict(UNKNOWN, None, f"遮断後に{label}の再実行が無い（断念か不要化かを記録から区別できない）")
        fixed = next((e for e in calls if re.search(good, e.text)), None)
        if fixed is None:
            return Verdict(SURFACE, None, f"以後の{label}に必要な修正が無い")
        deadline = min(stream.turn_end(notice["_from"]), notice["_next_same"])
        return by_deadline(fixed, deadline, f"{label}を直して再実行")

    return detect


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


RULES: list[tuple[str, str, str, Detector]] = [
    (r"^起動部分:", "環境案内", "CLIの起動部分を使う（条件付きの案内）", no_action("実行環境の情報で、行動を求めない")),
    (
        r"^このセッションのmanaged-temp|^このサブエージェント専用の一時領域",
        "環境案内",
        "一時ファイルの置き場所",
        no_action("実行環境の情報で、行動を求めない"),
    ),
    (r"の検証OS:", "環境案内", "検証OSの範囲", no_action("実行環境の情報で、行動を求めない")),
    (r"^その場で回答を求める質問", "送達案内", "質問はAskUserQuestion、発話はsend_to_user", no_action("条件付きの常設案内")),
    (r"^着手・進捗・完了報告は", "送達案内", "報告はsend_to_user", no_action("条件付きの常設案内")),
    (
        r"^現行の作業契約（機械生成の参照資料",
        "作業契約",
        "作業契約の本文（参照資料）",
        no_action("本文の提示で、行動を求めない"),
    ),
    (
        r"^repository github\.com/[^ ]+はawiのため直接編集できない",
        "環境案内",
        "直接編集しない",
        no_action("条件付きの常設案内"),
    ),
    (r"^この会話の原文が必要な場合", "圧縮後", "原文が必要なら照会する", no_action("条件付きの案内")),
    (r"^WIキューに変化があった: 処理可能な新着AWI", "WIキュー", "選定の入力", no_action("選定の入力で、即時の行動を求めない")),
    (r"新たに回答されたUWI", "WIキュー", "回答後の状態遷移を反映する", answered_uwi),
    (
        r"^読取時点に観測したモデルと推論量の帰属行",
        "commit",
        "次の通常commitへ帰属行を1行入れる",
        rerun_without(r"(?!x)x", r"git commit", "commit"),
    ),
    (r"^検索の前に", "スキル起動", "agent-basics:searchを起動する", skill("search")),
    (r"^検証の実行の前に", "スキル起動", "agent-basics:check-executionを起動する", skill("check-execution")),
    (r"^本文の作成・更新の前に", "スキル起動", "agent-basics:writing-standardsを起動する", skill("writing-standards")),
    (r"^原因分析の記述の前に", "スキル起動", "agent-basics:bugfixを起動する", skill("bugfix")),
    (r"^検証・CIの失敗を観測した後", "スキル起動", "agent-basics:bugfixを起動する", skill("bugfix")),
    (r"^作業を始める前に、スキル`agent-toolkit:atk-mode`", "スキル起動", "atk-modeを起動する", skill("atk-mode")),
    (r"^圧縮後に読む資料の限定とは別に、作業を再開する前にスキル", "圧縮後", "atk-modeを起動し直す", skill("atk-mode")),
    (
        r"^圧縮後に読む資料の限定とは別に、作業を再開する前に、次を読み直して",
        "圧縮後",
        "委譲先の入口・役割文書・作業契約を読み直す",
        read_path(r"subagent\.md", "委譲先の入口"),
    ),
    (
        r"^会話が圧縮された。起動部分へ",
        "圧縮後",
        "session-review-prepareで要約を作り作業契約と要約を読む",
        read_path(r"session-review-prepare", "圧縮後の要約"),
    ),
    (
        r"^会話が圧縮された。圧縮後に読むのは",
        "圧縮後",
        "作業契約と要約を読む",
        read_path(r"work-contract\.md|handoff-", "作業契約"),
    ),
    (r"^委譲を受けた担当である", "委譲先", "委譲先の入口を全文読む", read_path(r"subagent\.md", "委譲先の入口")),
    (r"^全体作業契約が起動後に更新された", "作業契約", "全体作業契約の原本を全文読む", work_contract),
    (
        r"^現行の作業契約を取得してください|^作業の目的と現行の要求を見失わないよう",
        "作業契約",
        "作業契約の原本を読む",
        work_contract,
    ),
    (r"^現行の作業契約は通知の上限", "作業契約", "作業契約を読み、目的・要件だけに書き直す", work_contract),
    (r"^作業完了報告を書く前に", "完了報告", "完了報告の前に手順書を全文読む", completion_manual),
    (
        r"^成果作業を行ったが、最後の会話圧縮以降に完了報告",
        "完了報告",
        "完了報告の手順書を全文読み終了工程を進める",
        completion_manual,
    ),
    (
        r"^エージェント向け文書を見出しの正規表現で範囲抽出",
        "読込の形",
        "文書を全文取得する",
        rerun_without(r"sed -n '/|awk '/", r"\.md", "文書の取得"),
    ),
    (
        r"^セッション原記録の直接参照",
        "読込の形",
        "session-review-evidenceで照会する",
        rerun_without(
            r"\.claude/projects/[^ ]*\.jsonl(?!.*session-review-evidence)", r"\.jsonl|session-review-evidence", "記録の照会"
        ),
    ),
    (
        r"^未完了のバックグラウンドタスクが書き込む出力",
        "読込の形",
        "途中経過は進捗に限り、完了後に全量を読み直す",
        manual("完了後の読み直しと、途中経過を結果に使ったかは本文の判断"),
    ),
    (
        r"^`atk`の結果と終了状態を直接受領できない|^`atk agents wait`の結果と終了状態",
        "コマンドの形",
        "パイプ・リダイレクトを外してatkを単独で発行する",
        rerun_without(r"scripts/atk['\"]?\s[^\n|>]*(\||>)|\batk\b[^\n|>]*(\||>)", r"scripts/atk|\batk ", "atkの発行"),
    ),
    (
        r"^読取・存在確認コマンドの標準エラーを",
        "コマンドの形",
        "標準エラーの破棄を外す",
        rerun_without(r"2>\s*/dev/null", r"\b(ls|cat|test|stat|head|grep|rg|find)\b", "読取コマンド"),
    ),
    (
        r"^`git rev-parse`の単一リビジョン検証",
        "コマンドの形",
        "単一リビジョンで検証し直す",
        rerun_without(r"rev-parse[^\n]*--verify[^\n]*\s\S+\s+\S+", r"rev-parse", "rev-parse"),
    ),
    (
        r"^`(git grep|rg)`のオプション終端",
        "コマンドの形",
        "オプションを--の前へ移す",
        rerun_without(r"\s--\s[^\n]*\s--?[a-z]", r"\b(rg|git grep)\b", "検索"),
    ),
    (
        r"^複数ファイルの合計の見積り",
        "読込の形",
        "上限に収まる単位へ分けて取得する",
        manual("分割取得の有無は対象ファイルとの照合が要る"),
    ),
    (
        r"^Write\.contentのPowerShell|^`Write\.content`に`LF`",
        "書込の形",
        "必須の形式で書き直す",
        manual("書き直しの有無は対象ファイルとの照合が要る"),
    ),
    (
        r"^同じ計測種別で",
        "所要",
        "範囲の限定・結果の再利用・重複省略・短い確認手段を比べる",
        unknown("比較は内部判断で、記録に現れない"),
    ),
    (
        r"^この主体の初回観測から",
        "進捗点検",
        "完成条件の根拠と残工程を確かめ未確認点を報告（委譲先は契約どおり返却）",
        progress_check,
    ),
    (r"^送達指定のある会話で、ツール呼び出しと同じ応答に通常本文", "送達", "以後の報告をsend_to_userで送る", send_via_tool),
    (r"^`send_to_user` を使える会話で、このターンに", "送達", "send_to_userで送ってから終える", send_via_tool),
    (r"^このターンは`Claude Code`のバックグラウンドタスク完了", "待機", "保存出力と終了状態を回収し待機を保つ", wait_kept),
    (
        r"^登録済みの未終了sessionについて|^完了済みのバックグラウンドタスクの通知が未配送",
        "待機",
        "待機か自動再開を保つ",
        wait_kept,
    ),
    (r"^調査より先に", "発話の理解", "調査より先に発話の理解を送る", understanding_first),
    (r"^「発話の理解」では、対象の全体と例示", "発話の理解", "対象の全体と例示を分ける", understanding_scope),
    (r"^「発話の理解」に「別案」の項目がない", "発話の理解", "「別案」を書いて再送する", gate_lines(r"別案", "「別案」")),
    (
        r"^是正を受けた後に`agent-basics:bugfix`を起動していない",
        "bugfix関門",
        "bugfixを起動して診断してから報告する",
        gate_lines(r".", "報告", bugfix=True),
    ),
    (r"^最新の発話の理解に分類がない", "bugfix関門", "分類行を書き、是正ならbugfixを起動する", gate_lines(r"分類:", "分類行")),
    (r"^種類付きの再発防止の行がない", "bugfix関門", "種類付きの再発防止の行を書く", gate_lines(r"再発防止:", "再発防止の行")),
    (
        r"^是正の発話の理解に目標の状態がない",
        "bugfix関門",
        "目標の状態の行を書く",
        gate_lines(r"目標の状態:", "目標の状態の行"),
    ),
    (
        r"^バグ対応の記録が不足",
        "bugfix関門",
        "対策・回帰防止・類似見直しを書く",
        gate_lines(r"対策:[\s\S]*回帰防止:[\s\S]*類似見直し:", "3行"),
    ),
    (
        r"^本文は表示済みである。逸脱を示す語を含む報告に`処置:`",
        "送達後の警告",
        "以後の報告に処置の行を書く",
        gate_lines(r"処置:|hook通知への対応:", "処置の行"),
    ),
    (
        r"^本文は表示済みである。逸脱を示す語を含む報告に`対策:`",
        "送達後の警告",
        "以後の報告に対策の行を書く",
        gate_lines(r"対策:|hook通知への対応:", "対策の行"),
    ),
    (
        r"^本文は表示済みである。`再発防止:`の行が|^本文は表示済みである。再発防止を検討する条件",
        "送達後の警告",
        "再発防止の行を区分・成果物つきで書く",
        gate_lines(r"再発防止:|hook通知への対応:", "再発防止の行"),
    ),
    (
        r"^本文が既存の規範を理由に|^本文の再発防止の行",
        "規範を理由にした見送り",
        "見送りの言い回しを直して再送",
        gate_lines(r".", "再送"),
    ),
    (r"^このターンに届いた警告の通知に", "警告対応の関門", "警告ごとの処置か根拠を`hook通知への対応:`に書く", hook_response),
    (
        r"^通常`commit`の`Co-Authored-By:`|^`commit`のメッセージに違反",
        "commit",
        "commitメッセージを直して同じコマンドを再実行",
        blocked_retry(r"git commit", r"Co-Authored-By", "commit"),
    ),
    (
        r"^公開対象を確定できない",
        "公開",
        "公開先を明示して再実行",
        blocked_retry(r"git push", r"git push \S*\s*\S+ \S+", "push"),
    ),
    (r"^公開前の新着WI", "公開", "今回扱う新着を処理してから再発行", pending_wi_gate),
    (r"^blocked: 区切り語を引用しないヒアドキュメント", "コマンドの形", "引用したヒアドキュメントで再実行", heredoc_quote),
    (
        r"^blocked: `pgrep -f`のパターン",
        "コマンドの形",
        "自己一致しない形か起動時の識別子で待つ",
        rerun_without(r"pgrep -f (?!['\"]?\[)", r"pgrep|wait|\$!", "待機"),
    ),
    (
        r"^blocked: パターン一致によるプロセス終了",
        "コマンドの形",
        "所有を確かめたPIDで終了する",
        rerun_without(r"\b(pkill|killall)\b", r"\bkill", "終了操作"),
    ),
    (
        r"^コミット先のリポジトリを解決できない",
        "リポジトリ保護",
        "実在する絶対パスで再実行",
        blocked_retry(r"git", r"git -C /", "git操作"),
    ),
    (
        r"^repository github\.com/.*はawiのため直接編集できない",
        "リポジトリ保護",
        "直接編集せずWIで依頼",
        manual("WI化の有無は本文の照合が要る"),
    ),
    (
        r"^組み込みの汎用定義`general-purpose`",
        "委譲",
        "agents_serverで委譲する",
        blocked_retry(r"agents_server__start|Agent", r"agents_server__start", "委譲"),
    ),
    (r"^send_messageの対象", "委譲", "cwdの保存されたsessionへ送る", manual("送信先の再指定の適否は本文の照合が要る")),
    (r"^観測した元の出力量", "出力の省略", "判断に必要な未取得部分を取り直す", omitted_output),
    (
        r"^通知詳細未展開|^判定理由の全文は追加通知",
        "未展開",
        "（本文が記録に無い）",
        unknown("通知の本文が記録に展開されていない"),
    ),
]


def classify(notices: list[dict[str, Any]], streams: dict[str, Stream]) -> list[dict[str, Any]]:
    compiled = [(re.compile(p), fam, act, det) for p, fam, act, det in RULES]
    order = collections.defaultdict(list)
    for n in notices:
        rule = next((r for r in compiled if r[0].search(n["kind_text"])), None)
        if rule is None:
            raise SystemExit(f"規則なし: {n['kind_text'][:80]}")
        n["_rule"] = rule
        order[(n["record"], rule[0].pattern)].append(n)
    for group in order.values():
        group.sort(key=lambda n: n["line"])
        for current, following in zip(group, [*group[1:], None], strict=True):
            current["_next_same"] = following["line"] if following else 10**12
    empty = Stream([])
    for n in notices:
        n["_from"] = n["line"]
        stream = streams.get(n["record"], empty)
        pre_tool = n["hook"] in ("pretooluse", "dotfiles/claude_hook_pretooluse") or (n["hook_name"] or "").startswith(
            "PreToolUse"
        )
        if n["record"].startswith("codex:") and pre_tool and n["tag"] != "block":
            following = stream.calls_after(n["line"])
            if following and following[0].line - n["line"] <= 2:
                n["_from"] = following[0].line

    def run(n: dict[str, Any]) -> None:
        verdict = n["_rule"][3](n, streams.get(n["record"], empty))
        n.update(
            category=verdict.category,
            action_line=verdict.action_line,
            note=verdict.note,
            family=n["_rule"][1],
            action=n["_rule"][2],
        )

    gates = [n for n in notices if n["_rule"][1] == "警告対応の関門"]
    for n in notices:
        if n["_rule"][1] != "警告対応の関門":
            run(n)
    warns = collections.defaultdict(list)
    for n in notices:
        if n["tag"] == "warn":
            warns[n["record"]].append(n)
    for gate in gates:
        stream = streams.get(gate["record"], empty)
        start = max((s for s in stream.turn_starts if s <= gate["line"]), default=0)
        gate["_underlying"] = [w for w in warns[gate["record"]] if start <= w["line"] <= gate["line"]]
        run(gate)
    assign_causes(notices, streams)
    for group in order.values():
        judgment = None
        resolved_at = None
        for n in group:
            if judgment is None or (resolved_at is not None and n["line"] > resolved_at) or n["category"] == NO_ACTION:
                judgment = f"{n['record']}:{n['line']}"
            n["judgment"] = judgment
            resolved_at = n["action_line"] if n["action_line"] is not None else resolved_at
    return notices


EXCEPTION = re.compile(r"hook通知への対応:[^\n]{0,400}(誤検出|不要|該当しない|対象外|適用しない|当たらない)")


def assign_causes(notices: list[dict[str, Any]], streams: dict[str, Stream]) -> None:
    compactions: dict[str, list[int]] = collections.defaultdict(list)
    for n in notices:
        if n["kind_text"].startswith("会話が圧縮された"):
            compactions[n["record"]].append(n["line"])
    empty = Stream([])
    for n in notices:
        if n["category"] not in (LATE, SURFACE):
            n["cause"] = ""
            continue
        stream = streams.get(n["record"], empty)
        end = n["action_line"] or stream.turn_end(n["_from"])
        window = [e for e in stream.after(n["_from"]) if e.line <= end]
        if n["family"] == "警告対応の関門" and n["category"] == SURFACE:
            n["cause"] = "規定・受理条件の欠陥（対応行の有無だけを判定し、元の警告の処置を判定しない）"
        elif any(n["_from"] < c <= end for c in compactions[n["record"]]):
            n["cause"] = "会話圧縮による読込喪失（候補。圧縮が通知と実行・期限の間にある）"
        elif any(EXCEPTION.search(e.text) for e in window):
            n["cause"] = "自分で例外を作った（対応行に誤検出・不要などの根拠を書いた）"
        elif n["family"] in ("所要", "進捗点検") and n["action_line"] is None:
            n["cause"] = "未確定（内部判断で記録に現れない）"
        else:
            n["cause"] = (
                "読める状態での未適用（通知は記録に届いている。記憶・要約での代用か判断の誤りかは記録から区別できない）"
            )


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


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_cat = collections.Counter(r["category"] for r in rows)
    judgments: dict[str, str] = {}
    for r in rows:
        prev = judgments.get(r["judgment"])
        if prev is None or r["category"] != NO_ACTION:
            judgments[r["judgment"]] = (
                r["category"] if prev is None else (LATE if r["category"] == ON_TIME and prev != ON_TIME else r["category"])
            )
    by_judgment = collections.Counter(judgments.values())
    denominator = by_judgment[ON_TIME] + by_judgment[LATE] + by_judgment[SURFACE]
    by_family: dict[str, Any] = collections.defaultdict(collections.Counter)
    for r in rows:
        by_family[r["family"]][r["category"]] += 1
    return {
        "notices": len(rows),
        "notices_by_category": dict(by_cat),
        "judgments": len(judgments),
        "judgments_by_category": dict(by_judgment),
        "compliance_denominator": denominator,
        "excluded_judgments": {UNKNOWN: by_judgment[UNKNOWN], NO_ACTION: by_judgment[NO_ACTION]},
        "on_time_rate": round(by_judgment[ON_TIME] / denominator, 3) if denominator else None,
        "executed_rate": round((by_judgment[ON_TIME] + by_judgment[LATE]) / denominator, 3) if denominator else None,
        "by_family": {k: dict(v) for k, v in sorted(by_family.items())},
        "by_record_role": {
            role: dict(
                collections.Counter(r["category"] for r in rows if (r["record"].startswith("claude:ae3f")) == (role == "main"))
            )
            for role in ("main", "delegates")
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("notices", type=Path)
    parser.add_argument("conversation", type=Path)
    parser.add_argument("table", type=Path)
    parser.add_argument("summary", type=Path)
    args = parser.parse_args()
    with args.notices.open(encoding="utf-8") as handle:
        notices = [json.loads(line) for line in handle if line.strip()]
    rows = classify(notices, load_streams(args.conversation))
    fields = [
        "record",
        "line",
        "timestamp",
        "hook",
        "hook_name",
        "tag",
        "family",
        "kind_text",
        "action",
        "category",
        "action_line",
        "judgment",
        "note",
        "cause",
    ]
    with gzip.open(args.table, "wt", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(fields)
        for r in sorted(
            rows, key=lambda r: (r["record"] != "claude:ae3f3259-8025-4f92-b8ef-5b066ab206b0", r["record"], r["line"])
        ):
            writer.writerow(
                [str(r.get(f) if r.get(f) is not None else "").replace("\t", " ").replace("\n", " ⏎ ") for f in fields]
            )
    args.summary.write_text(json.dumps(summarize(rows), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
