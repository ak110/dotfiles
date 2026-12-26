import argparse
import json
import pathlib
import re
import sys
from typing import NotRequired

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk import output_file
from agent_toolkit._atk.wi import background_sync
from agent_toolkit._atk.wi import branches as _wi_branches
from agent_toolkit._atk.wi import entries as _wi_entries
from agent_toolkit._atk.wi import filters as _wi_filters
from agent_toolkit._atk.wi.constants import WI_STATE_ADOPTED, WI_STATE_REJECTED
from agent_toolkit._atk.wi.repo import resolve_repo_id
from agent_toolkit._atk.wi.sections import SummaryRecord, summary_record
from agent_toolkit._common import next_action as _next_action


class _MatchSummary(SummaryRecord):
    match_count: int
    target_branch: NotRequired[str]
    state: str


class _DefaultLines:
    def __init__(self) -> None:
        self.remaining = output_file.AUTO_SAVE_THRESHOLD_BYTES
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

    def write(self, files: int, matches: int) -> None:
        if self.remaining >= 0:
            for row in self.lines:
                print(row)
            return
        print(f"検索結果: {files}件のWIで{matches}行が一致。表示上限を超えたため件数を表示します。")
        print("候補一覧: --summary-only。具体的な検索語や状態（例: --state=inbox）で対象を限定できます。")
        print("同じ対象の該当行を全件取得するには --state=active を指定してください。")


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
    lines_only = not (args.count or args.files_with_matches or args.summary_only)
    default_lines = _DefaultLines() if lines_only and args.status is None else None
    omitted = "all" if args.all_states else (WI_STATE_ADOPTED, WI_STATE_REJECTED) if ranged else "active"
    status = args.status or omitted
    matched_files = 0
    matched_lines = 0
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
        match_count = 0
        for line_no, line in enumerate(text.splitlines(), start=1):
            if any(pattern.search(line) for pattern in compiled):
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
                **({"target_branch": branch} if branch is not None else {}),
                "state": state,
            }
            print(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
    if matched_files == 0:
        _outcome.report_no_match("検索条件に一致する行は無い。検索は正常に完了した")
        return 0
    if default_lines is not None:
        default_lines.write(matched_files, matched_lines)
    return 0


def report_saved_active(path: pathlib.Path, remaining: int) -> None:
    rows: list[str] = []
    count = 0
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            record = json.loads(line)
            if record["state"] not in {"inbox", "processing", "hold"}:
                continue
            count += 1
            if remaining >= 0:
                row = f"{record['filename']} [{record['state']}] {record['summary']}\n"
                remaining -= len(row.encode())
                rows.append(row)
    while True:
        omitted = count - len(rows)
        header = f"未終了: {count}件" + (f"（ほか{omitted}件は保存先）" if omitted else "") + "\n"
        if len(header.encode()) <= remaining:
            print(header + "".join(rows), end="")
            return
        if not rows:
            return
        remaining += len(rows.pop().encode())
