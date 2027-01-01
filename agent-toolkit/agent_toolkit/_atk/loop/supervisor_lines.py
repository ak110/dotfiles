from __future__ import annotations

import json
import pathlib
import re

from agent_toolkit._atk.loop import periodic
from agent_toolkit._atk.loop.periodic_notices import periodic_notice
from agent_toolkit._atk.loop.supervisor_records import (
    AUDIT_LINE_FINDINGS,
    AUDIT_LINE_QUIET,
    PendingItem,
)
from agent_toolkit._atk.wi import listing_candidates
from agent_toolkit._common import display_time, message_format, user_utterance

NOTE_HEADING = "送り手の注記・依頼（ユーザーの指示ではない。依頼の採否はオーケストレーターが決める）"
RECEIPT_LINE = (
    "\n  - 受領時の操作: 指摘の原文と対応済みの範囲を確かめる。{guidance}"
    "このIDの正式対応の結果か、残る工程・担当・再開条件を残してから処理済みにする"
    "（`agent-toolkit:process-loop`「交代とターンの返却」）。"
)
INLINE_LIMIT_BYTES = 4096
NOTICE_LABEL = "通知の全文（担当の出力）"
IMPROVEMENT_GUIDANCE = (
    "\n  改善点の処置の記録（届いた受付IDに共通。同じ処置は`--id`を繰り返して1回にまとめる）: "
    "`atk run-script improvement-intake -- decide --id <受付ID> --status <区分> --reason <根拠>`"
    "\n  区分: `registered`（AWIにした）と`covered`（既存のWIで扱う）は`--wi <WIのファイル名>`を、"
    "`waiting`（保留）は`--review-at <時差付きISO 8601>`か`--review-event <契機の識別子>`を足す。"
    "`discarded`（見送り）には足さない。採否の基準は`agent-toolkit:process-wi/references/selection.md`「選定」。"
)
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
        f"- 未仕分けの改善点が{count}件ある。atk run-script improvement-intake -- list --undecidedで未処置と見直し対象を読み、"
        "対象のリポジトリ・意図・影響と処置をまとめて決め、decideで残す。"
    )


def item_line(item: PendingItem, shown: set[str] | None = None) -> str:
    """別のバージョンが保存した項目が1件あるだけで、残りの配送を止めない。 pyfltr: allow-comment(判断の理由)"""
    try:
        return _item_line(item, set() if shown is None else shown)
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        return (
            f"- [{item['id']}] 今のバージョンでは表示できない項目（{type(error).__name__}）。"
            f"元の値を読み、要る処置だけを行う: {json.dumps(item, ensure_ascii=False)}"
        )


def _item_line(item: PendingItem, shown: set[str]) -> str:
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
            "断られたら、また空いた時に知らせる。断られるまで頼まずに残した仕事は、始めないと決めたものとして、"
            "空いても知らせず、後任の起動の依頼にも載せない（条件を待つ仕事は、その条件を段取りに書く）。"
        )
    if "lost" in item:
        return (
            f"{head} 待機記録が古い行を畳んだため、"
            f"スーパーバイザー宛ての担当のターン終了を含みうる行{item['lost']}件を読めなかった。"
            "atk agents list --include-terminatedで担当の状態を確かめる。"
        )
    if "periodic" in item:
        title, action = periodic_notice(item["periodic"])
        capacity = _capacity(item) + _throughput(item) if item["periodic"] == "queue" else ""
        return (
            f"{head} 定期: {title}。{capacity}{action}。"
            f"スーパーバイザーは出力の取得だけを済ませた。判断と処置はこのターンで行う。コマンドの出力 {item.get('body')}"
            + _inlined(item.get("body"), shown, "出力の全文", item)
        )
    if "intake_ready" in item:
        return (
            f"{head} 見直し時刻か契機を迎えた改善点の保留が{item['intake_ready']}件ある。"
            "atk run-script improvement-intake -- list --undecidedで読み、処置をまとめて決めてdecideで残す。"
            "同じ項目は繰り返し知らせない。"
        )
    if "expiring" in item:
        rows = "".join(f"\n  - {row['title']}（担当 {row['agent']}）: {row['text']}" for row in item["expiring"])
        return (
            f"{head} 数時間で尽きる見込みの利用枠を使う、未提出のレーンがある。"
            "`agent-toolkit:process-loop`「レーンの進め方」に従い、担当へ先行提出を頼む。"
            "同じ枠について同じレーンを繰り返し知らせない。" + rows
        )
    if "awi" in item:
        what = "にコメントした" if item.get("commented") else "を登録した"
        prev_host = item.get("prev_host") if isinstance(item.get("prev_host"), str) else None
        prev_session = item.get("prev_session") if isinstance(item.get("prev_session"), str) else None
        previous = user_utterance.resolve_previous(prev_host, prev_session) or user_utterance.resolve_previous_by_label(
            f"{user_utterance.ROLE}-{pathlib.PurePath(item['awi']).stem}"
        )
        return (
            f"{head} ユーザーがAWI {item['awi']}（{item.get('target_repo') or 'リポジトリ未定'}）{what}。"
            "atk wi showで読み、`agent-toolkit:process-loop`「ユーザーのAWIとコメント」で対応を決める。"
            + user_utterance.classification(shown)
            + user_utterance.launch_for_wi(item["awi"], previous=previous)
        )
    if "policies" in item:
        rows = "".join(f"\n  - {label}: {'、'.join(names)}" for label, names in item["policies"].items() if names)
        return (
            f"{head} ユーザーの指示による先行適用が変わった。下の一覧に従い、担当へ伝えた指示も合わせる。"
            "外れたものは、AWIの処理結果でユーザーの取り消しか規範への反映済みかを確かめ、反映済みなら担当への指示を保つ。"
            + rows
        )
    if "uwi_answered" in item:
        if item.get("held"):
            guidance = (
                "着手した担当がこの投稿にも返事を書くため、返事も別の担当の起動もしない。"
                "担当が`atk agents list`で動作中なら、古い前提で進めないよう、投稿の全文を`atk agents send-message`で送る"
                "（止まっていれば、候補の表に出る）。"
            )
        elif item.get("choice_only"):
            guidance = ""
        else:
            prev_host = item.get("prev_host") if isinstance(item.get("prev_host"), str) else None
            prev_session = item.get("prev_session") if isinstance(item.get("prev_session"), str) else None
            previous = user_utterance.resolve_previous(prev_host, prev_session)
            guidance = user_utterance.launch_for_uwi(item["uwi_answered"], shown=shown, previous=previous)
        return (
            f"{head} ユーザーがUWI {item['uwi_answered']}（{item.get('target_repo')}）に回答した。"
            f"atk wi show {item['uwi_answered']}で回答を読む。"
            + guidance
            + "回答を待っていた作業への反映は、答えが決まってから行う。"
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
            line += (
                "\n  - 前のバージョンが残した続けて守る指示。守り続けるなら、この発話を引用したAWIに先行適用を書く"
                "（`agent-toolkit:process-loop`「ユーザーのAWIとコメント」）。"
            )
            if item.get("until"):
                line += f"外す条件: {item['until']}"
        if item.get("note"):
            line += f"\n  - {NOTE_HEADING}: {item['note']}"
        return line + RECEIPT_LINE.format(guidance=user_utterance.classification(shown))
    if "note" in item:
        return f"{head} {NOTE_HEADING}: {item['note']}" + RECEIPT_LINE.format(guidance=user_utterance.CORRECTION_GUIDANCE)
    if "audit" in item:
        return f"{head} {AUDIT_LINE_QUIET if item.get('quiet') else AUDIT_LINE_FINDINGS}\n{item['audit']}"
    if "notice" in item:
        return (
            f"{head} 担当 {item.get('session')} がターンの途中で通知を送った。{_agent_name(item)}本文 {item.get('body') or '（保存できなかった）'}"
            "\n  本文の事項へ対処する。担当のターンは続いており、終了は別の項目で届く。"
            + _inlined(item.get("body"), shown)
            + _improvement_note(item, shown)
        )
    body = item.get("body") or "（本文なし）"
    line = f"{head} 担当 {item.get('session')} のターンが終わった。状態 {item.get('status')}。{_agent_name(item)}本文 {body}"
    line += _inlined(item.get("body"), shown)
    if notices := item.get("notices"):
        quoted = _inlined(notices, shown, NOTICE_LABEL)
        unread = "" if quoted.startswith(f"\n  {NOTICE_LABEL}") else "通知のファイルも読み、"
        line += (
            f"\n  同じ回収で届いた通知（返却の本文とは別）: {notices}"
            f"\n  {unread}返却に無い事項（後から失敗したCIのジョブなど）にも対処する。" + quoted
        )
    if diagnostic := item.get("diagnostic"):
        line += "\n  失敗の診断（同じ追送を再送してよいかの判断に使う）: " + json.dumps(diagnostic, ensure_ascii=False)
    if action := item.get("next_action"):
        line += "\n  次の操作（atk agents waitの案内）: " + str(action).replace("\n", "\n  ")
    return line + _improvement_note(item, shown)


def _agent_name(item: PendingItem) -> str:
    return f"表示名 {name}。" if (name := item.get("agent_name")) else ""


def _drain_text(item: PendingItem) -> str:
    if item["drain"] == "resumed":
        return "終了待ちが解除された。通常の動作に戻り、新しいWIの割当とレーンの作成を再開する。"
    if item["drain"] == "start":
        return (
            "ユーザーがこの場所を終了待ちにした。agent-toolkit:process-loop「終了待ち」に従う。"
            "新しいWIの割当とレーンの作成をせず、動いているレーンの担当へ、着手中のWIだけを仕上げて未着手のWIに着手しないと伝える。"
        )
    rest = "".join(f"\n  - {line}" for line in item.get("remains", ()))
    return f"終了待ちの停止を妨げる仕事が、担当のいないまま残っている。agent-toolkit:process-loop「終了待ち」で処置する。{rest}"


def read_body(path: object) -> str | None:
    if not isinstance(path, str):
        return None
    try:
        return pathlib.Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def report_paths(text: str | None) -> list[str]:
    return list(dict.fromkeys(_REPORT_PATH.findall(text or "")))


ADOPTION_KINDS = ("要望", "不具合", "種別なし")


def _throughput(item: PendingItem) -> str:
    counts = item.get("queue_counts") or {}
    if (actual := counts.get("処理量")) is not None:
        stamp = counts.get("観測時刻")
        when = f"（{display_time.format_display_time(stamp, seconds=True)}観測）" if stamp is not None else ""
        kinds = "・".join(f"{key}{value}" for key in ADOPTION_KINDS if (value := counts.get(key)) is not None)
        return f"3時間の採用は今回{actual}件{f'（{kinds}）' if kinds else ''}{when}。"
    last = item.get("last_throughput")
    previous = (
        f"前回成功{last['count']}件（{display_time.format_display_time(last['at'], seconds=True)}観測）"
        if last
        else "前回値なし"
    )
    return f"3時間の採用は今回未確認、{previous}。"


def _capacity(item: PendingItem) -> str:
    counts = item.get("queue_counts") or {}
    suffixes = [key.removeprefix("使用中") for key in counts if key.startswith("使用中:")]
    surplus_used = "余り枠のレーンの使用中"
    lines = []
    idle = 0
    for suffix in suffixes or [""]:
        present = (*listing_candidates.BESIDES, surplus_used)
        unused = counts.get("使用中" + suffix) == counts.get("未割当" + suffix) == 0
        if suffix and unused and not any(counts.get(label + suffix) for label in present):
            idle += 1
            continue
        target = f"{suffix[1:]} " if suffix else ""
        values = []
        for label in ("使用中", "上限", "未割当"):
            value = counts.get(label + suffix)
            values.append(f"{label}{value if value is not None else '不明'}")
        for label in (*listing_candidates.BESIDES, surplus_used, "余り枠のレーンの上限"):
            if (value := counts.get(label + suffix)) is not None:
                values.append(f"{label}{value}")
        lines.append(target + "、".join(values))
    if idle:
        lines.append(listing_candidates.idle_repositories(idle, others=bool(lines)))
    return "。".join(lines) + "。"


def _summary(item: PendingItem, text: str) -> str:
    if item.get("periodic") != "queue":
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

    summary = "、".join(change(key) for key in ("放置", "要対応", "未割当通常", "未割当マージ用"))
    attention = (
        "放置・要対応は前回と同数でも全文から項目ごとに処置する。"
        if any((counts.get(key) or 0) > 0 for key in ("放置", "要対応"))
        else ""
    )
    return f"\n  要約（前回配送比）: {_capacity(item)}{summary}。\n  全文を読む: {attention}対象ごとの根拠は要約に含まない。"


def _inlined(path: object, shown: set[str], label: str = "本文の全文（担当の出力）", item: PendingItem | None = None) -> str:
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


def _improvement_note(item: PendingItem, shown: set[str]) -> str:
    if ids := item.get("improvement_ids"):
        guidance = "" if IMPROVEMENT_GUIDANCE in shown else IMPROVEMENT_GUIDANCE
        shown.add(IMPROVEMENT_GUIDANCE)
        return "\n  改善点の受付ID（本文、通知の順）: " + " ".join(ids) + guidance
    if not (count := item.get("unsaved_improvements")):
        return ""
    return f"\n  改善点{count}件を受付へ保存できなかった。受付（atk run-script improvement-intake）の状態を直してcaptureする。"


def clock(at: float) -> str:
    return display_time.format_display_time(at)
