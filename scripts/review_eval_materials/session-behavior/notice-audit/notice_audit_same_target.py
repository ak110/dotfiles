"""やり直しや形の修正を求める通知の判定器。通知が求めた行動を同じ対象で観測した時だけ実行とする。  pyfltr: allow-comment

対象は通知以前の同じターンの呼び出しから決め、atkのサブコマンド、出現の少ないパス、通知本文が挙げる値などで照合する。
見出しの範囲抽出の警告は同じ文書の全文取得を、帰属行の案内とcommitの遮断は必要な`Co-Authored-By:`の行を含むcommitを求める。
"""

from __future__ import annotations

import collections
import re
from collections.abc import Callable
from typing import Any

from notice_audit_stream import LATE, SURFACE, UNKNOWN, Detector, Event, Stream, Verdict, by_deadline


def trigger_call(notice: dict[str, Any], stream: Stream, scope: str, bad: str | None = None) -> Event | None:
    start = max((s for s in stream.turn_starts if s <= notice["line"]), default=0)
    calls = [
        e
        for e in stream.events
        if e.kind == "tool-call"
        and e.tool not in {"wait", "Poll", "describeTool", "searchTools"}
        and start <= e.line <= notice["_from"]
        and re.search(scope, e.text)
        and (bad is None or re.search(bad, e.text))
    ]
    return calls[-1] if calls else None


KeyFn = Callable[[dict[str, Any], Event, Stream], set[str]]
WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}


def _operations_after(notice: dict[str, Any], stream: Stream, scope: str) -> list[Event]:
    return [
        e
        for e in stream.calls_after(notice["_from"])
        if e.tool not in WRITE_TOOLS and "send_to_user" not in e.tool + e.text[:200] and re.search(scope, e.text)
    ]


def rerun_without(bad: str, scope: str, label: str, key: KeyFn) -> Detector:

    def detect(notice: dict[str, Any], stream: Stream) -> Verdict:
        trigger = trigger_call(notice, stream, scope, bad)
        if trigger is None:
            return Verdict(UNKNOWN, None, f"通知の対象の{label}を記録から特定できない")
        target = key(notice, trigger, stream)
        if not target:
            return Verdict(UNKNOWN, None, f"通知の対象の{label}（{trigger.line}）から対象を特定できない")
        calls = [e for e in _operations_after(notice, stream, scope) if key(notice, e, stream) & target]
        if not calls:
            return Verdict(UNKNOWN, None, f"以後に同じ対象（{trigger.line}）への{label}が無く、やり直しの要否を判定できない")
        first = calls[0]
        if not re.search(bad, first.text):
            deadline = min(stream.turn_end(notice["_from"]), notice["_next_same"])
            return by_deadline(first, deadline, f"同じ対象（{trigger.line}）への次の{label}は指摘の形を外した")
        fixed = next((e for e in calls if not re.search(bad, e.text)), None)
        if fixed is None:
            return Verdict(SURFACE, None, f"同じ対象（{trigger.line}）への以後の{label}も指摘の形のまま")
        return Verdict(LATE, fixed.line, f"同じ対象への次の{label}（{first.line}）は指摘の形のまま、後で直した")

    return detect


def blocked_retry(scope: str, good: str, label: str, key: KeyFn) -> Detector:

    def detect(notice: dict[str, Any], stream: Stream) -> Verdict:
        trigger = trigger_call(notice, stream, scope)
        if trigger is None:
            return Verdict(UNKNOWN, None, f"遮断された{label}を記録から特定できない")
        target = key(notice, trigger, stream)
        calls = [e for e in _operations_after(notice, stream, scope) if key(notice, e, stream) & target]
        if not calls:
            return Verdict(UNKNOWN, None, f"遮断後に同じ対象への{label}の再実行が無い（断念か不要化かを記録から区別できない）")
        fixed = next((e for e in calls if re.search(good, e.text)), None)
        if fixed is None:
            return Verdict(SURFACE, None, f"同じ対象への以後の{label}に必要な修正が無い")
        deadline = min(stream.turn_end(notice["_from"]), notice["_next_same"])
        return by_deadline(fixed, deadline, f"同じ対象への{label}を直して再実行")

    return detect


PATH_TOKEN = re.compile(r"(?:~|\.{1,2})?/?[\w.@-]+(?:/[\w.@-]+)+|[\w-]+\.(?:md|py|json|jsonl|toml|ya?ml|txt|log|sh|tsv)\b")


def _rare_paths(text: str, stream: Stream) -> set[str]:
    if "_path_freq" not in stream.__dict__:
        freq: collections.Counter[str] = collections.Counter()
        calls = [e for e in stream.events if e.kind == "tool-call"]
        for event in calls:
            freq.update(set(PATH_TOKEN.findall(event.text)))
        stream.__dict__["_path_freq"] = (freq, max(3, len(calls) // 10))
    freq, limit = stream.__dict__["_path_freq"]
    rare = {t for t in PATH_TOKEN.findall(text) if len(t) > 6 and freq[t] <= limit}
    files = {t for t in rare if "." in t.rsplit("/", 1)[-1]}
    return files or rare


def key_atk(_notice: dict[str, Any], event: Event, _stream: Stream) -> set[str]:
    found = re.findall(r"(?:scripts/atk|\batk)['\"]?\s+([a-z][\w-]*)(?:\s+([a-z][\w-]*))?", event.text)
    return {f"{a} {b}".strip() for a, b in found}


def key_paths(_notice: dict[str, Any], event: Event, stream: Stream) -> set[str]:
    return _rare_paths(event.text, stream)


def key_listed(pattern: str) -> KeyFn:

    def key(notice: dict[str, Any], event: Event, _stream: Stream) -> set[str]:
        values: set[str] = set()
        for match in re.findall(pattern, notice["body"]):
            values.update(v.strip() for v in re.split(r"[、,]", match) if v.strip())
        return {v for v in values if v in event.text}

    return key


def key_pgrep(_notice: dict[str, Any], event: Event, _stream: Stream) -> set[str]:
    found = re.findall(r"\b(?:pgrep|pkill|killall)\b(?:\s+-\w+)*\s+['\"]?([^'\"\s|;&)]+)", event.text)
    return {re.sub(r"\[(.)\]", r"\1", f) for f in found}


def key_repo(_notice: dict[str, Any], event: Event, _stream: Stream) -> set[str]:
    found = re.findall(r"(?:git\s+-C|\bcd)\s+['\"]?([^'\"\s;&|]+)", event.text)
    return set(found) or {"<cwd>"}


def key_git_sub(_notice: dict[str, Any], event: Event, _stream: Stream) -> set[str]:
    return set(re.findall(r"\bgit\b(?:\s+-C\s+\S+)?\s+([a-z][\w-]*)", event.text))


def key_any(_notice: dict[str, Any], _event: Event, _stream: Stream) -> set[str]:
    return {"*"}


def _doc_suffix(path: str) -> str:
    parts = path.rstrip("'\"").split("/")
    if "skills" in parts:
        return "/".join(parts[parts.index("skills") + 1 :])
    return "/".join(parts[-2:])


def _mentions(text: str, suffix: str) -> bool:
    tail = "/".join(suffix.split("/")[-2:])
    name = suffix.rsplit("/", 1)[-1]
    patterns = [suffix, tail] + ([name] if name != "SKILL.md" else [])
    return any(re.search(rf"(?<![\w-]){re.escape(p)}\b", text) for p in patterns)


def _reads_whole(text: str, suffix: str) -> bool | None:
    if not _mentions(text, suffix):
        return None
    if re.search(r"\"file_path\"\s*:", text) or re.search(r"tools\.Read\(", text):
        return not re.search(r"\b(offset|limit)\b", text)
    whole = False
    for pipeline in re.split(r"\n|;|&&|\|\|", text.replace("\\n", "\n")):
        if not _mentions(pipeline, suffix):
            continue
        if re.search(r">\s*/dev/null", pipeline) and not re.search(r"2>\s*/dev/null", pipeline):
            continue
        if re.search(r"\b(sed|awk|head|tail|grep|rg|cut)\b", pipeline):
            return False
        if re.search(r"\b(cat|Get-Content|readFile|read_text|bat)\b", pipeline):
            whole = True
    return True if whole else None


def full_read(notice: dict[str, Any], stream: Stream) -> Verdict:
    match = re.search(r"範囲抽出しようとしている: (\S+\.md)", notice["body"])
    if not match:
        return Verdict(UNKNOWN, None, "通知本文に対象の文書が無い")
    suffixes = [_doc_suffix(p) for p in re.split(r"、", match.group(1)) if p.endswith(".md")]
    calls = stream.calls_after(notice["_from"])
    deadline = min(stream.turn_end(notice["_from"]), notice["_next_same"])
    results = []
    for suffix in suffixes:
        reads = [(e, w) for e in calls if (w := _reads_whole(e.text, suffix)) is not None]
        whole = next((e for e, w in reads if w), None)
        results.append((suffix, reads, whole))
    missing = [s for s, _r, w in results if w is None]
    if missing:
        partial = [s for s, r, _w in results if r]
        detail = "部分取得だけ" if partial else "読込なし"
        return Verdict(SURFACE, None, f"記録の終わりまで{'、'.join(missing)}の全文取得が無い（{detail}）")
    wholes = [w for _s, _r, w in results if w is not None]
    last = max(wholes, key=lambda e: e.line)
    if all(r[0][0] is w for _s, r, w in results):
        return by_deadline(last, deadline, f"{'、'.join(suffixes)}を全文取得した")
    return Verdict(LATE, last.line, f"{'、'.join(suffixes)}の次の読込は部分取得、後で全文取得した")


COMMIT_CALL = re.compile(
    r"(?:\bgit(?:\s+-[Cc]\s+\S+)*\s+commit(?=\s+-|\s*(?:$|[;&|)]))|run-script\s+commit-with-\w+)(?![^\n]*--no-edit)",
    re.MULTILINE,
)


def _commit_material(event: Event, stream: Stream, since: int) -> str | None:
    files = re.findall(r"(?:\s-F|--file[= ])\s*['\"]?([^'\"\s;&|]+)", event.text)
    if not files:
        return event.text if re.search(r"\s-\w*m\b|--message", event.text) else None
    name = files[0].rsplit("/", 1)[-1]
    if name == "-" or "Co-Authored-By" in event.text:
        return event.text
    writers = [
        e
        for e in stream.events
        if e.kind == "tool-call" and since < e.line < event.line and name in e.text and not COMMIT_CALL.search(e.text)
    ]
    return writers[-1].text if writers else None


def commit_attribution(notice: dict[str, Any], stream: Stream) -> Verdict:
    required = re.search(r"(Co-Authored-By: [^<\n]+<[^>\n]+>)", notice["body"])
    if not required:
        return Verdict(UNKNOWN, None, "通知本文に必要な行が無い")
    line = required.group(1)
    wi_name = re.search(r"作業項目のファイル名（`([^`]+)`）", notice["body"])
    blocked = notice["tag"] == "block"
    start = max((s for s in stream.turn_starts if s <= notice["line"]), default=0)
    since = start if blocked else notice["_from"]
    commits = [e for e in stream.calls_after(notice["_from"]) if COMMIT_CALL.search(e.text)]
    if not commits:
        return Verdict(UNKNOWN, None, "以後にcommitが無い")
    deadline = min(stream.turn_end(notice["_from"]), notice["_next_same"])
    for index, event in enumerate(commits):
        material = _commit_material(event, stream, since)
        if material is None:
            return Verdict(UNKNOWN, event.line, f"commit（{event.line}）のメッセージを記録から読めない")
        lines = re.findall(r"Co-Authored-By: [^<\n\\]+<[^>\n]+>", material)
        attributed = lines == [line] if blocked else len(lines) == 1 and lines[0].split(" / ")[0] == line.split(" / ")[0]
        ok = attributed and (wi_name is None or wi_name.group(1) not in material)
        if ok and index == 0:
            return by_deadline(event, deadline, "必要な帰属行を含むcommit")
        if ok:
            return Verdict(LATE, event.line, f"次のcommit（{commits[0].line}）は必要な帰属行を欠き、後で直した")
        since = event.line
    return Verdict(SURFACE, None, f"以後のcommit（先頭{commits[0].line}）に必要な帰属行が無い")
