"""レーン担当が相の区切りの報告を保存する`atk lane report`と、常駐スケジューラーが報告を読み直す関数。  pyfltr: allow-comment

報告は所有登録（`atk lane create`の`record_path`）と同じディレクトリの`reports/`へ1件1ファイルで置く。
CLIは形とGitの事実（`head`がレーンのbranchの先端であること、`integrated_head`を統合先branchが含むこと）を確かめてから保存し、
スケジューラーは読み込み時に同じ事実を`facts`で確かめ直す。相を進める根拠は、この報告とGitの事実だけである。
`atk lane integrate`は統合先が進んでいると承認HEADへ統合先をmergeしてから統合するため、
スケジューラーは承認HEADから`head`までが統合先の取り込みだけかも`facts`で確かめる（`merged_from`）。
"""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
import tempfile
import time
from typing import Any

import pydantic

from agent_toolkit._atk import outcome
from agent_toolkit._atk.loop import judgments
from agent_toolkit._atk.loop import model as m
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._git import command as git_command

REPORTS = "reports"
_REQUIRED = {
    "integration_ready": ("review", "verification"),
    "integrated": ("integrated_head",),
    "blocked": ("blocker",),
}


def reports_directory(record_path: pathlib.Path) -> pathlib.Path:
    return record_path.parent / REPORTS


def read_record(record_path: pathlib.Path) -> dict[str, Any]:
    record = json.loads(record_path.read_text(encoding="utf-8"))
    missing = [key for key in ("lane", "repo", "branch", "base_branch") if not isinstance(record.get(key), str)]
    if missing:
        raise ValueError(f"所有登録に{'、'.join(missing)}が無い: {record_path}")
    return record


def _git(repo: str, *argv: str) -> subprocess.CompletedProcess[str]:
    return git_command.run(list(argv), repo, capture_output=True, text=True)


def facts(record: dict[str, Any], report: m.LaneReport, approved_head: str | None = None) -> m.ReportFacts:
    tip = _git(record["repo"], "rev-parse", "--verify", "--quiet", f"refs/heads/{record['branch']}^{{commit}}")
    contained = report.integrated_head is not None and (
        _git(
            record["repo"], "merge-base", "--is-ancestor", report.integrated_head, f"refs/heads/{record['base_branch']}"
        ).returncode
        == 0
    )
    followed = None
    if approved_head is not None and approved_head != report.head:
        followed = merged_from(record["repo"], f"refs/heads/{record['base_branch']}", approved_head, report.head)
    return m.ReportFacts(
        head_is_tip=tip.returncode == 0 and tip.stdout.strip() == report.head,
        integrated_contained=contained,
        merged_from=followed,
    )


_FOLLOW_LIMIT = 20
_TreeEntry = tuple[str, str]


def merged_from(repo: str, target: str, approved: str, head: str) -> str | None:
    """`head`が`approved`へ統合先の取り込みmergeだけを重ねたものなら`approved`を返す。  pyfltr: allow-comment

    第1親をたどる各commitが、第2親が統合先`target`の履歴にある2親のmergeで、
    treeが両親の素直な3-way merge（rename検出なし、内容の衝突なし）と一致する時だけ取り込みと認める。
    衝突の解消や追加の変更を含むmergeは、承認HEADに無い変更を足すので認めない。
    """
    current = head
    for _ in range(_FOLLOW_LIMIT):
        if current == approved:
            return approved
        parents = _git(repo, "rev-list", "--parents", "-n", "1", current).stdout.split()[1:]
        if len(parents) != 2:
            return None
        ours, theirs = parents
        if _git(repo, "merge-base", "--is-ancestor", theirs, target).returncode != 0:
            return None
        if not _plain_merge(repo, current, ours, theirs):
            return None
        current = ours
    return None


def _plain_merge(repo: str, merge: str, ours: str, theirs: str) -> bool:
    bases = _git(repo, "merge-base", "--all", ours, theirs).stdout.split()
    if len(bases) != 1:
        return False
    base: dict[str, _TreeEntry] = {}
    sides = []
    for commit in (ours, theirs, merge):
        changed = _changes(repo, bases[0], commit, base)
        if changed is None:
            return False
        sides.append(changed)
    ours_changes, theirs_changes, merge_changes = sides
    for path in ours_changes.keys() | theirs_changes.keys() | merge_changes.keys():
        before = base[path]
        mine, other = ours_changes.get(path, before), theirs_changes.get(path, before)
        if mine == other or other == before:
            expected = mine
        elif mine == before:
            expected = other
        else:
            merged = _merge_blobs(repo, before, mine, other)
            if merged is None:
                return False
            expected = merged
        if merge_changes.get(path, before) != expected:
            return False
    return True


def _changes(repo: str, base: str, commit: str, before: dict[str, _TreeEntry]) -> dict[str, _TreeEntry] | None:
    """`base`から`commit`への変更（pathごとの変更後の項目）。変更前の項目は`before`へ足す。  pyfltr: allow-comment"""
    result = _git(repo, "diff", "--raw", "-z", "--no-renames", "--no-abbrev", base, commit)
    if result.returncode != 0:
        return None
    fields = result.stdout.split("\0")
    changes = {}
    for header, path in zip(fields[0::2], fields[1::2], strict=False):
        old_mode, new_mode, old_object, new_object, _ = header.lstrip(":").split(" ")
        before[path] = (old_mode, old_object)
        changes[path] = (new_mode, new_object)
    return changes


def _merge_blobs(repo: str, base: _TreeEntry, ours: _TreeEntry, theirs: _TreeEntry) -> _TreeEntry | None:
    """両側が変えた通常ファイルを`git merge-file`で3-way mergeする。衝突か通常ファイル以外はNone。  pyfltr: allow-comment"""
    regular = {"100644", "100755"}
    if base[0] not in regular or ours[0] != theirs[0] or ours[0] not in regular:
        return None
    with tempfile.TemporaryDirectory() as directory:
        names = []
        for label, (_, blob) in zip(("ours", "base", "theirs"), (ours, base, theirs), strict=True):
            content = git_command.run(["cat-file", "blob", blob], repo, capture_output=True)
            if content.returncode != 0:
                return None
            path = pathlib.Path(directory) / label
            path.write_bytes(content.stdout)
            names.append(str(path))
        merged = git_command.run(["merge-file", "-p", *names], repo, capture_output=True)
        if merged.returncode != 0:
            return None
        written = git_command.run(["hash-object", "--no-filters", "--stdin"], repo, capture_output=True, input=merged.stdout)
    return (ours[0], written.stdout.decode().strip()) if written.returncode == 0 else None


def problems(record: dict[str, Any], report: m.LaneReport, observed: m.ReportFacts) -> list[str]:
    found = [
        f"{name}が無い（phaseが{report.phase}の時は必須）"
        for name in _REQUIRED.get(report.phase, ())
        if getattr(report, name) is None
    ]
    if report.lane_id != record["lane"]:
        found.append(f"lane_idが所有登録のレーン（{record['lane']}）と異なる: {report.lane_id}")
    if not observed.head_is_tip:
        found.append(f"headがレーンのbranch（{record['branch']}）の先端と異なる: {report.head}")
    if report.phase == "integrated" and report.integrated_head is not None and not observed.integrated_contained:
        found.append(f"統合先branch（{record['base_branch']}）がintegrated_headを含まない: {report.integrated_head}")
    integration = record.get("integration")
    if report.phase == "integrated" and not (isinstance(integration, dict) and integration.get("phase") == "finalized"):
        # WIの採否と選定の統合状態は`atk lane integrate`が書く。Gitの統合だけではレーンを回収できない。  # pyfltr: allow-comment
        found.append("所有登録の統合が完了していない（`atk lane integrate`で統合とWIの採否を済ませてから報告する）")
    return found


def save(record_path: pathlib.Path, report: m.LaneReport) -> pathlib.Path:
    directory = reports_directory(record_path)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{report.lane_id}-{time.time_ns()}-{report.phase}.json"
    atomic_write(path, report.model_dump_json(indent=2))
    return path


def prune(directory: pathlib.Path, now: float, *, keep_seconds: float = 30 * 86400) -> None:
    """読み終えた報告を保持期間（処置・報告と同じ30日）の後に消す。  pyfltr: allow-comment"""
    for path in directory.glob("*.json") if directory.is_dir() else ():
        try:
            if now - path.stat().st_mtime > keep_seconds:
                path.unlink()
        except OSError:
            continue


def build_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--record", type=pathlib.Path, required=True, help="atk lane createが返した所有登録の絶対パス。")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--file", metavar="PATH", help="報告のJSONを書いたUTF-8のファイル。`-`は標準入力から読む。")
    source.add_argument("--schema", action="store_true", help="報告のJSON Schemaを表示する。")


def dispatch(args: argparse.Namespace) -> int:
    if args.schema:
        print(json.dumps(m.LaneReport.model_json_schema(), ensure_ascii=False))
        return 0
    resubmit = "誤りを直した報告を同じコマンドで出し直す。形は`atk lane report --record <所有登録> --schema`で確かめる"
    try:
        record = read_record(args.record)
        text = sys.stdin.read() if args.file == "-" else pathlib.Path(args.file).read_text(encoding="utf-8")
    except (OSError, ValueError) as error:
        outcome.report_failure(
            f"所有登録か報告のファイルを読めない: {error}", next_action="--recordと--fileへ実在する絶対パスを指定する"
        )
        return 2
    try:
        report = m.LaneReport.model_validate_json(text)
    except pydantic.ValidationError as error:
        outcome.report_failure(
            "\n".join(("報告の形が誤り", *(f"- {line}" for line in judgments.problems(error)))), next_action=resubmit
        )
        return 1
    found = problems(record, report, facts(record, report))
    if found:
        outcome.report_failure(
            "\n".join(("報告をGitの事実と照合できない", *(f"- {line}" for line in found))), next_action=resubmit
        )
        return 1
    path = save(args.record, report)
    print(json.dumps({"lane_id": report.lane_id, "phase": report.phase, "report": str(path)}, ensure_ascii=False))
    return 0
