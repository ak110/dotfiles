import argparse
import collections
import itertools
import json
import pathlib
import re
import sys
from collections.abc import Mapping, Sequence
from typing import Any, NotRequired

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk import output_file
from agent_toolkit._atk.wi import background_sync
from agent_toolkit._atk.wi import branches as _wi_branches
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import filters as _wi_filters
from agent_toolkit._atk.wi import user_text as _wi_user_text
from agent_toolkit._atk.wi.constants import WI_STATE_ADOPTED, WI_STATE_REJECTED, WI_TYPE_UWI
from agent_toolkit._atk.wi.repo import resolve_repo_id
from agent_toolkit._atk.wi.sections import SummaryRecord, summary_record
from agent_toolkit._common import next_action as _next_action


class _MatchSummary(SummaryRecord):
    match_count: int
    patterns: NotRequired[list[str]]
    target_branch: NotRequired[str]
    state: str


class _DefaultLines:
    def __init__(self) -> None:
        self.remaining = output_file.auto_save_threshold_bytes()
        self.lines: list[str] = []

    def add(self, filename: str, number: int, line: str) -> None:
        if self.remaining < 0:
            return
        if len(line) <= self.remaining:
            row = f"{filename}:{number}:{line}"
            self.remaining -= len(row.encode("utf-8")) + 1
            if self.remaining >= 0:
                self.lines.append(row)
                return
        self.remaining = -1
        self.lines.clear()

    def write(self, files: int, matches: int, states: Sequence[str]) -> None:
        if self.remaining >= 0:
            for row in self.lines:
                print(row)
            return
        print(f"検索結果: {files}件のWIで{matches}行が一致。表示上限を超えたため件数を表示します。")
        example = _wi_filters.resolve_states(states)[0]
        print(f"候補一覧: --summary-only。具体的な検索語や状態（例: --state={example}）で対象を限定できます。")
        print(f"同じ対象の該当行を全件取得するには --state={','.join(states)} を指定してください。")


def cmd_grep(args: argparse.Namespace, private_notes: pathlib.Path) -> int:
    closed_since, closed_until = getattr(args, "closed_since", None), getattr(args, "closed_until", None)
    ranged = closed_since is not None or closed_until is not None
    force_pull = getattr(args, "pull", False)
    background_sync.prepare_read(private_notes, skip=args.skip_pull or (ranged and not force_pull), force=force_pull)
    filter_repo: str | None = None
    if args.target_repo is not None:
        filter_repo = resolve_repo_id(args.target_repo)
        if getattr(args, "target_repo_defaulted", False):
            print(f"対象: {filter_repo}（作業ツリーから決めた。全リポジトリは--target-repo=all）", file=sys.stderr)
    branch_settings = _wi_branches.registry()
    target_branch = _wi_branches.requested_filter(args, (filter_repo,) if filter_repo else (), branch_settings)
    flags = re.IGNORECASE if args.ignore_case else 0

    patterns = args.regexp if args.regexp is not None else [args.pattern]
    try:
        compiled = [re.compile(re.escape(pattern) if args.fixed_strings else pattern, flags) for pattern in patterns]
    except re.error as error:
        next_action = "Pythonの正規表現の構文を確かめて直すか、記号を文字として探す場合は`\\`でエスケープして再実行する"
        _next_action.record_failure("検索の正規表現が不正です", next_action=next_action)
        args.subparser.error(_next_action.with_next_action(f"正規表現が不正です: {error}", next_action))
        raise AssertionError("unreachable") from error  # pragma: no cover - args.subparser.error()はSystemExitを送出する
    literal = args.fixed_strings and not args.ignore_case
    per_pattern = args.summary_only and len(set(patterns)) > 1
    lines_only = not (args.count or args.files_with_matches or args.summary_only)
    user_text = args.user_text
    default_lines = _DefaultLines() if lines_only and not user_text and args.status is None and not args.all_states else None
    omitted = ("all",) if args.all_states else (WI_STATE_ADOPTED, WI_STATE_REJECTED) if ranged else ("active",)
    status = args.status or omitted
    matched_files = 0
    matched_lines = 0
    held_records: list[_MatchSummary] = []
    for path, entry_repo, text, state, entry_type in _wi_entries.select_entries(
        private_notes,
        status=status,
        target_repo=filter_repo,
        entry_type=args.type or "all",
        answered=args.answered or "all",
        source=args.source,
        target_branch=target_branch,
        branch_settings=branch_settings,
        indexed=True,
        submitted_since=getattr(args, "created_since", None),
    ):
        if not _wi_filters.submitted_matches(path.name, getattr(args, "created_since", None)):
            continue
        if ranged and not _wi_filters.closed_matches(text, state, entry_type, closed_since, closed_until):
            continue
        # `uwi_thread.py`の`marker`が問いの文字をエスケープするため、UWIの発話は本文の一致で先に絞れない。
        # pyfltr: allow-comment(連動先)
        narrowed = literal and not (user_text and entry_type == WI_TYPE_UWI)
        present = [(p, regex) for p, regex in zip(patterns, compiled, strict=True) if not narrowed or p in text]
        if not present:
            continue
        match_count = 0
        hits: set[str] = set()
        if user_text:
            for utterance in _wi_user_text.extract(text, entry_type):
                lines = utterance.text.splitlines()
                found = [pattern for pattern, regex in present if any(regex.search(line) for line in lines)]
                hits.update(found)
                match_count += bool(found)
                if found and lines_only:
                    print(utterance.render(path.name, state))
        for line_no, line in enumerate(() if user_text else text.splitlines(), start=1):
            if per_pattern:
                line_hits = [pattern for pattern, regex in present if regex.search(line)]
                hits.update(line_hits)
                match_count += bool(line_hits)
            elif any(regex.search(line) for _pattern, regex in present):
                match_count += 1
                if default_lines is not None:
                    default_lines.add(path.name, line_no, line)
                elif lines_only:
                    print(f"{path.name}:{line_no}:{line}")
        if match_count == 0:
            continue
        matched_files += 1
        matched_lines += match_count
        if args.count:
            print(f"{path.name}:{match_count}")
        elif args.files_with_matches:
            print(path.name)
        elif args.summary_only:
            summary = summary_record(path.name, text, state, entry_type)
            branch = _wi_branches.effective(text, entry_repo, branch_settings)
            record: _MatchSummary = {
                **summary,
                "match_count": match_count,
                **({"patterns": [pattern for pattern in dict.fromkeys(patterns) if pattern in hits]} if per_pattern else {}),
                **({"target_branch": branch} if branch is not None else {}),
                "state": state,
            }
            if per_pattern:
                held_records.append(record)
            else:
                print(_json_text(record))
    if matched_files == 0:
        _outcome.report_no_match(f"検索条件に一致する{'発話' if user_text else '行'}は無い。検索は正常に完了した")
        return 0
    if default_lines is not None:
        default_lines.write(matched_files, matched_lines, omitted)
    if per_pattern:
        _write_by_rarest_pattern(patterns, held_records)
    return 0


def _json_text(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _rarity_keys(records: Sequence[Mapping[str, Any]]) -> list[tuple[int, str]]:
    counts = collections.Counter(pattern for record in records for pattern in record["patterns"])
    return [min((counts[pattern], pattern) for pattern in record["patterns"]) for record in records]


def _write_by_rarest_pattern(patterns: list[str], records: list[_MatchSummary]) -> None:
    totals = {pattern: sum(pattern in record.get("patterns", []) for record in records) for pattern in patterns}
    print(f"語ごとの該当WI数: {_json_text(totals)}", file=sys.stderr)
    for _key, record in sorted(zip(_rarity_keys(records), records, strict=True), key=lambda pair: pair[0]):
        print(_json_text(record))


_CLOSED_PREVIEW_BYTES = 2 * 1024
_ACTIVE_STATES = frozenset({"inbox", "processing", "hold"})


def closed_summary_over_limit(text: str) -> bool:
    size = 0
    for line in text.split("\n"):
        if line and json.loads(line)["state"] not in _ACTIVE_STATES:
            size += len(line.encode()) + 1
            if size > _CLOSED_PREVIEW_BYTES:
                return True
    return False


def report_saved_summary(path: pathlib.Path, remaining: int) -> None:
    with path.open(encoding="utf-8") as stream:
        first = stream.readline()
    if first and "patterns" in json.loads(first):
        _report_saved_patterns(path, remaining)
    else:
        _report_saved_active(path, remaining)


def _report_saved_patterns(path: pathlib.Path, remaining: int) -> None:
    with path.open(encoding="utf-8") as stream:
        records = [json.loads(line) for line in stream]
    rows = [
        f"{record['filename']} [{record['state']}] {record['summary']} {_json_text(record['patterns'])}\n" for record in records
    ]
    sizes = [len(row.encode()) for row in rows]
    active = [index for index, record in enumerate(records) if record["state"] in _ACTIVE_STATES]
    remaining -= len(_saved_patterns_header(records, set()).encode())
    if remaining < 0:
        return
    shown: set[int] = set()
    closed_remaining = _CLOSED_PREVIEW_BYTES
    half = remaining // 2
    keys = _rarity_keys(records)
    for _key, group in itertools.groupby(range(len(rows)), key=keys.__getitem__):
        indexes = list(group)
        size = sum(sizes[index] for index in indexes)
        closed_size = sum(sizes[index] for index in indexes if records[index]["state"] not in _ACTIVE_STATES)
        if closed_size > closed_remaining:
            continue
        waiting_active = sum(sizes[index] for index in active if index not in shown and index not in indexes)
        if remaining - size < min(waiting_active, half):
            continue
        remaining -= size
        closed_remaining -= closed_size
        shown.update(indexes)
    for index in active:
        if index in shown:
            continue
        if remaining < sizes[index]:
            break
        remaining -= sizes[index]
        shown.add(index)
    print(_saved_patterns_header(records, shown) + "".join(rows[index] for index in sorted(shown)), end="")


def _saved_patterns_header(records: list[dict[str, Any]], shown: set[int]) -> str:
    omitted = [record for index, record in enumerate(records) if index not in shown]
    header = f"該当の少ない語から: {len(records)}件"
    if not omitted:
        return header + "\n"
    active = sum(record["state"] in _ACTIVE_STATES for record in omitted)
    by_pattern = collections.Counter(pattern for record in omitted for pattern in record["patterns"])
    return f"{header}（ほか{len(omitted)}件は保存先。うち未終了{active}件。語ごとの省略数: {_json_text(by_pattern)}）\n"


def _report_saved_active(path: pathlib.Path, remaining: int) -> None:
    rows: list[str] = []
    count = 0
    closed = 0
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            record = json.loads(line)
            if record["state"] not in _ACTIVE_STATES:
                closed += 1
                continue
            count += 1
            if remaining >= 0:
                row = f"{record['filename']} [{record['state']}] {record['summary']}\n"
                remaining -= len(row.encode())
                rows.append(row)
    while True:
        omitted = count - len(rows)
        header = f"終了済み: {closed}件は保存先。未終了: {count}件" + (f"（ほか{omitted}件は保存先）" if omitted else "") + "\n"
        if len(header.encode()) <= remaining:
            print(header + "".join(rows), end="")
            return
        if not rows:
            return
        remaining += len(rows.pop().encode())
