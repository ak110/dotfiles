"""スーパーバイザーがオーケストレーターへ送る伝言と契約の行の文面。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import re

from agent_toolkit._atk.loop import periodic
from agent_toolkit._atk.loop.periodic_notices import periodic_notice
from agent_toolkit._atk.loop.supervisor_records import (
    AUDIT_LINE_FINDINGS,
    AUDIT_LINE_QUIET,
    KEPT_HEADING,
    KeptInstruction,
    PendingItem,
)
from agent_toolkit._common import display_time, message_format, user_utterance

NOTE_HEADING = "送り手の注記・依頼（ユーザーの指示ではない。依頼の採否はオーケストレーターが決める）"
RECEIPT_LINE = (
    f"\n  - 受領時の操作: 指摘の原文と対応済みの範囲を確かめる。{user_utterance.CORRECTION_GUIDANCE}"
    "このIDの正式対応の結果か、残る工程・担当・再開条件を残してから処理済みにする"
    "（`agent-toolkit:process-loop`「交代とturnの返却」）。"
)
INLINE_LIMIT_BYTES = 4096
"""伝言へ全文を載せる本文・報告の大きさの上限。  pyfltr: allow-comment

超える定期の出力と取り込み待ちには要約と全文を読む理由を添える。

2026年12月16日10時からの24時間では、本文の90%が2,372バイト以下、報告の最大が3,474バイトだった。
"""
NOTICE_LABEL = "通知の全文（担当の出力）"
REPEAT_NOTE = "\n  本文は先に通知で届いた報告を指すだけで、新しい事項は無い。"
"""報告済みの内容だけの終了に付ける行。  pyfltr: allow-comment

`wi-stage-costs`は、この行を持つ項目を起こした契機に数えない。
"""
_REPORT_PATH = re.compile(r"^報告: (\S+\.json)\s*$", re.MULTILINE)
_WRAPPER = re.compile(rf"^</?(?:{message_format.AUTO_ELEMENT_NAME_PATTERN})(?:\s[^>\n]*)?>[ \t]*$\n?", re.MULTILINE)


def periodic_line(job: periodic.Job, done: float | None) -> str:
    title, action = periodic_notice(job.key)
    previous = clock(done) if done is not None else "記録なし"
    return (
        f"- 定期: {title}の期日（前回 {previous}）。{action}。済んだらatk wi process-loop periodic-done {job.key}で記録する。"
    )


def unsorted_line(count: int) -> str:
    return (
        f"- 未仕分けの改善点が{count}件ある。atk run-script improvement-intake -- list --undecidedで原文を読み、"
        "対象のリポジトリ・意図・影響と処置をまとめて決め、decideで残す。"
    )


def item_line(item: PendingItem, shown: set[str] | None = None) -> str:
    """項目1件の文面。  pyfltr: allow-comment

    `shown`は同じ伝言で全文を添えた報告のパスで、項目をまたいで渡すと同じ報告の全文を1回だけ添える。
    """
    shown = set() if shown is None else shown
    head = f"- [{item['id']}]"
    if "drain" in item:
        return f"{head} {_drain_text(item)}"
    if "unconfirmed" in item:
        carried = "、".join(item["unconfirmed"]) or "項目なし"
        return (
            f"{head} 前の伝言（{carried}）が{item.get('session')}へ渡ったか確かめられなかった。送り直していない。"
            f"処置した伝言IDと状態を確かめ、処置していない項目だけを処置する。本文 {item.get('body') or '（残っていない）'}"
        )
    if "vacancy" in item:
        return (
            f"{head} 満員で断られていた担当を始められる空きができた。その時に始めたい順に、断られるまで続けて頼む。"
            "断られたら、また空いた時に知らせる（断られるまで頼まずに残した仕事は、空いても知らされない）。"
        )
    if "lost" in item:
        return (
            f"{head} 待機記録が古い行を畳んだため、"
            f"スーパーバイザー宛ての担当のturn終了を含みうる行{item['lost']}件を読めなかった。"
            "atk agents list --include-terminatedで担当の状態を確かめる。"
        )
    if "periodic" in item:
        title, action = periodic_notice(item["periodic"])
        capacity = _capacity(item) + _throughput(item) if item["periodic"] == "queue" else ""
        return (
            f"{head} 定期: {title}。{capacity}{action}。"
            f"スーパーバイザーは出力の取得だけを済ませた。判断と処置はこのturnで行う。コマンドの出力 {item.get('body')}"
            + _inlined(item.get("body"), shown, "出力の全文", item)
        )
    if item.get("merge_wait"):
        return f"{head} 取り込み待ちの判断: 未割当のマージ用AWIが30分を超えた。本文 {item.get('body')}" + _inlined(
            item.get("body"), shown, "キュー再確認の結果", item
        )
    if "uwi_answered" in item:
        return (
            f"{head} ユーザーがUWI {item['uwi_answered']}（{item.get('target_repo')}）に回答した。"
            f"atk wi show {item['uwi_answered']}で回答を読む。{user_utterance.CORRECTION_GUIDANCE}"
            "そのうえで、回答を待っていた作業へ反映する。"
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
            + _inlined(item.get("body"), shown)
            + _improvement_note(item)
        )
    body = item.get("body") or "（本文なし）"
    line = f"{head} 担当 {item.get('session')} のturnが終わった。状態 {item.get('status')}。本文 {body}"
    if item.get("repeat"):
        line += REPEAT_NOTE
    else:
        line += _inlined(item.get("body"), shown)
    if notices := item.get("notices"):
        quoted = _inlined(notices, shown, NOTICE_LABEL)
        unread = "" if quoted.startswith(f"\n  {NOTICE_LABEL}") else "通知のファイルも読み、"
        line += (
            f"\n  同じ回収で届いた通知（返却の本文とは別）: {notices}"
            f"\n  {unread}返却に無い事項（後から失敗したCIのjobなど）にも対処する。" + quoted
        )
    if diagnostic := item.get("diagnostic"):
        line += "\n  失敗の診断（同じ追送を再送してよいかの判断に使う）: " + json.dumps(diagnostic, ensure_ascii=False)
    if action := item.get("next_action"):
        line += "\n  次の操作（atk agents waitの案内）: " + str(action).replace("\n", "\n  ")
    return line + _improvement_note(item)


def _drain_text(item: PendingItem) -> str:
    if item["drain"] == "resumed":
        return "終了待ちが解除された。通常の巡回に戻り、新しいWIの割当とレーンの作成を再開する。"
    if item["drain"] == "start":
        return (
            "ユーザーがこの場所を終了待ちにした。agent-toolkit:process-loop「終了待ち」に従う。"
            "新しいWIの割当とレーンの作成をせず、動いているレーンの担当へ、着手中のWIだけを仕上げて未着手のWIに着手しないと伝える。"
        )
    rest = "".join(f"\n  - {line}" for line in item.get("remains", ()))
    return f"終了待ちの停止を妨げる仕事が、担当のいないまま残っている。agent-toolkit:process-loop「終了待ち」で処置する。{rest}"


def read_body(path: object) -> str | None:
    """担当の返却・通知・報告のファイルの本文。読めなければNone。  pyfltr: allow-comment"""
    if not isinstance(path, str):
        return None
    try:
        return pathlib.Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def report_paths(text: str | None) -> list[str]:
    """本文の`報告: <パス>`の行が指す、レーンの報告ファイル（`atk lane report`が保存したJSON）。  pyfltr: allow-comment"""
    return list(dict.fromkeys(_REPORT_PATH.findall(text or "")))


ADOPTION_KINDS = ("要望", "不具合", "種別なし")


def _throughput(item: PendingItem) -> str:
    counts = item.get("queue_counts") or {}
    if (actual := counts.get("処理量")) is not None:
        stamp = counts.get("観測時刻")
        when = f"（{display_time.format_display_time(stamp, seconds=True)}観測）" if stamp is not None else ""
        kinds = "・".join(f"{key}{value}" for key in ADOPTION_KINDS if (value := counts.get(key)) is not None)
        return f"3時間の非マージ採用は今回{actual}件{f'（{kinds}）' if kinds else ''}{when}。"
    last = item.get("last_throughput")
    previous = (
        f"前回成功{last['count']}件（{display_time.format_display_time(last['at'], seconds=True)}観測）"
        if last
        else "前回値なし"
    )
    return f"3時間の非マージ採用は今回未確認、{previous}。"


def _capacity(item: PendingItem) -> str:
    counts = item.get("queue_counts") or {}
    suffixes = [key.removeprefix("使用中") for key in counts if key.startswith("使用中:")]
    lines = []
    for suffix in suffixes or [""]:
        target = f"{suffix[1:]} " if suffix else ""
        values = []
        for label in ("使用中", "上限", "未割当"):
            value = counts.get(label + suffix)
            values.append(f"{label}{value if value is not None else '不明'}")
        lines.append(target + "、".join(values))
    return "。".join(lines) + "。"


def _summary(item: PendingItem, text: str) -> str:
    if item.get("periodic") != "queue" and not item.get("merge_wait"):
        first = text.splitlines()[0]
        excerpt = first[:100] + ("…" if len(first) > 100 else "")
        return f"\n  要約（冒頭）: {excerpt}\n  全文を読む: 対象と処置の詳細が省かれている。"
    counts = item.get("queue_counts") or {}
    previous = item.get("previous") or {}

    def change(key: str) -> str:
        value = counts.get(key)
        if value is None:
            return f"{key}不明"
        before = previous.get(key)
        delta = "前回不明" if before is None else f"{value - before:+d}"
        return f"{key}{value}件（{delta}）"

    summary = "、".join(change(key) for key in ("放置", "要対応", "観測期限", "未割当通常", "未割当マージ用"))
    attention = (
        "放置・要対応・観測期限超過は前回と同数でも全文から項目ごとに処置する。"
        if any((counts.get(key) or 0) > 0 for key in ("放置", "要対応", "観測期限"))
        else ""
    )
    return f"\n  要約（前回配送比）: {_capacity(item)}{summary}。\n  全文を読む: {attention}対象ごとの根拠は要約に含まない。"


def _inlined(path: object, shown: set[str], label: str = "本文の全文（担当の出力）", item: PendingItem | None = None) -> str:
    """本文と、本文が指すレーンの報告の全文。別に読む手数をなくすために添え、大きいものは所在だけにする。

    本文が上限を超える時も、報告は単独で判定して添える。`shown`にある報告は同じ伝言で既に添えたので省く。
    担当の出力なので、伝言の項目の行と見分けられるよう字下げし、hook通知と同じ形の囲みを外す。  pyfltr: allow-comment
    """
    text = _WRAPPER.sub("", read_body(path) or "").strip()
    quoted = _quoted(label, text)
    if item is not None and text and not quoted:
        quoted = _summary(item, text)
    for report in report_paths(text):
        if report not in shown:
            shown.add(report)
            quoted += _quoted(f"報告の全文（{pathlib.PurePath(report).name}）", (read_body(report) or "").strip())
    return quoted


def _quoted(label: str, text: str) -> str:
    if not text or len(text.encode("utf-8")) > INLINE_LIMIT_BYTES:
        return ""
    quoted = "\n".join(f"    {line}".rstrip() for line in text.splitlines())
    return f"\n  {label}:\n{quoted}"


def _improvement_note(item: PendingItem) -> str:
    """受付へ保存できなかった本文の改善点の扱い。保存できた項目と改善点のない項目では空。  pyfltr: allow-comment"""
    if not (count := item.get("unsaved_improvements")):
        return ""
    return f"\n  改善点{count}件を受付へ保存できなかった。受付（atk run-script improvement-intake）の状態を直してcaptureする。"


def kept_line(row: KeptInstruction) -> str:
    said = f"、{clock(float(row['said_at']))}の発話" if isinstance(row.get("said_at"), (int, float)) else ""
    text = str(row["text"]).replace("\n", "\n  ")
    until = f"\n  外す条件: {row['until']}" if row.get("until") else ""
    return f"- [{row['id']}]（{clock(float(row['at']))}に受付{said}）{text}{until}"


def clock(at: float) -> str:
    return display_time.format_display_time(at)
