"""範囲試験と実行レビュー前静的検査の成功記録を、同じリポジトリの全作業ツリーで共有して読み書きする。  pyfltr: allow-comment"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
from typing import Any

_RECORDS_DIR = "dotfiles-verification-records"
_IMPACT_FILE = "impact.json"
_REVIEW_STATIC_FILE = "review-static.json"
_MAX_RECORDS = 64
_RETENTION_SECONDS = 14 * 24 * 3600


def _git(repo_root: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo_root,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def records_dir(repo_root: pathlib.Path) -> pathlib.Path | None:
    """同じリポジトリの全作業ツリーから読める記録ディレクトリを返す。Gitリポジトリ外ならNone。  pyfltr: allow-comment"""
    completed = _git(repo_root, "rev-parse", "--git-common-dir")
    if completed.returncode != 0:
        return None
    raw = completed.stdout.strip()
    if not raw:
        return None
    common = pathlib.Path(raw)
    if not common.is_absolute():
        common = (repo_root / common).resolve()
    return common / _RECORDS_DIR


def _read_records(path: pathlib.Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return []
    if not isinstance(data, dict) or not isinstance(data.get("records"), list):
        return []
    return [item for item in data["records"] if isinstance(item, dict)]


def _write_records(path: pathlib.Path, records: list[dict[str, Any]], *, now: float | None = None) -> None:
    cutoff = (time.time() if now is None else now) - _RETENTION_SECONDS
    kept = [item for item in records if float(item.get("recorded_at") or 0) >= cutoff]
    kept = kept[-_MAX_RECORDS:]
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"records": kept}, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
        os.replace(tmp_name, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def record_impact_success(repo_root: pathlib.Path, head: str, *, source: str, now: float | None = None) -> pathlib.Path | None:
    """候補HEADに対する範囲試験（または終了3時の全件・候補CI）の成功を記録する。  pyfltr: allow-comment"""
    directory = records_dir(repo_root)
    if directory is None:
        return None
    path = directory / _IMPACT_FILE
    timestamp = time.time() if now is None else now
    records = [item for item in _read_records(path) if not (item.get("head") == head and item.get("source") == source)]
    records.append({"head": head, "source": source, "recorded_at": timestamp})
    _write_records(path, records, now=timestamp)
    return path


def has_impact_success(repo_root: pathlib.Path, head: str) -> bool:
    """候補HEADに対する範囲試験（または終了3時の全件・候補CI）の成功記録があるか返す。  pyfltr: allow-comment"""
    directory = records_dir(repo_root)
    if directory is None:
        return False
    return any(item.get("head") == head for item in _read_records(directory / _IMPACT_FILE))


def record_review_static_success(
    repo_root: pathlib.Path, head: str, base: str, *, now: float | None = None
) -> pathlib.Path | None:
    """対象HEADと基点OIDの組に対する--review-staticの成功を記録する。  pyfltr: allow-comment"""
    directory = records_dir(repo_root)
    if directory is None:
        return None
    path = directory / _REVIEW_STATIC_FILE
    timestamp = time.time() if now is None else now
    records = [item for item in _read_records(path) if not (item.get("head") == head and item.get("base") == base)]
    records.append({"head": head, "base": base, "recorded_at": timestamp})
    _write_records(path, records, now=timestamp)
    return path


def matching_review_static_bases(repo_root: pathlib.Path, head: str) -> list[str]:
    """対象HEADに一致する--review-static成功記録の基点OID一覧を返す。  pyfltr: allow-comment"""
    directory = records_dir(repo_root)
    if directory is None:
        return []
    seen: list[str] = []
    for item in _read_records(directory / _REVIEW_STATIC_FILE):
        if item.get("head") == head and isinstance(base := item.get("base"), str) and base and base not in seen:
            seen.append(base)
    return seen


def has_tracked_diff(repo_root: pathlib.Path) -> bool:
    """追跡ファイルに未commitの差分（作業ツリーまたはステージ済み）があるか返す。  pyfltr: allow-comment"""
    for args in (("diff", "--quiet", "--"), ("diff", "--quiet", "--cached", "HEAD", "--")):
        if _git(repo_root, *args).returncode == 1:
            return True
    return False


def worktree_snapshot(repo_root: pathlib.Path) -> tuple[str, str] | None:
    """Git作業ツリーであれば`(HEAD完全OID, git status --porcelain出力)`を返す。リポジトリ外ならNone。  pyfltr: allow-comment"""
    head_proc = _git(repo_root, "rev-parse", "--verify", "HEAD")
    if head_proc.returncode != 0:
        return None
    head = head_proc.stdout.strip()
    if not head:
        return None
    status_proc = _git(repo_root, "status", "--porcelain=v1")
    if status_proc.returncode != 0:
        return None
    return head, status_proc.stdout


def requires_impact_record(relative_paths: list[str]) -> bool:
    """Pythonファイルまたは役割文書の変更を含むか返す。  pyfltr: allow-comment"""
    return any(
        path.endswith(".py") or (path.startswith("agent-toolkit/skills/delegate/roles/") and path.endswith(".subagent.md"))
        for path in relative_paths
    )


def _changed_files(repo_root: pathlib.Path, left: str, right: str) -> set[str] | None:
    """2つのcommit間で変更されたファイル集合を返す。取得失敗時はNone。  pyfltr: allow-comment"""
    proc = _git(repo_root, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", left, right, "--")
    if proc.returncode != 0:
        return None
    return {name for name in proc.stdout.split("\0") if name}


def _clean_non_overlapping_merge_parent(
    repo_root: pathlib.Path, commit: str, expected_second_parent: str | None, base_oid: str
) -> str | None:
    """非重複・手編集なしの2親取り込みマージなら第一親の完全OIDを返し、それ以外はNoneを返す。  pyfltr: allow-comment"""
    parents_proc = _git(repo_root, "rev-list", "--parents", "-n", "1", commit)
    if parents_proc.returncode != 0:
        return None
    parts = parents_proc.stdout.strip().split()
    if len(parts) != 3:
        return None
    _, first_parent, second_parent = parts
    if expected_second_parent is not None:
        if second_parent != expected_second_parent:
            return None
    elif _git(repo_root, "merge-base", "--is-ancestor", second_parent, base_oid).returncode != 0:
        return None
    merge_base_proc = _git(repo_root, "merge-base", first_parent, second_parent)
    if merge_base_proc.returncode != 0:
        return None
    merge_base = merge_base_proc.stdout.strip()
    if not merge_base:
        return None
    first_files = _changed_files(repo_root, merge_base, first_parent)
    second_files = _changed_files(repo_root, merge_base, second_parent)
    if first_files is None or second_files is None or not first_files.isdisjoint(second_files):
        return None
    combined_proc = _git(repo_root, "diff-tree", "--cc", "--no-commit-id", "--name-only", "-r", commit)
    if combined_proc.returncode != 0 or combined_proc.stdout.strip():
        return None
    return first_parent


def _has_inherited_impact_success(repo_root: pathlib.Path, head: str, base_commit: str) -> bool:
    """非重複・手編集なしの統合先取り込みマージに限り第一親側の成功記録を引き継ぐ。  pyfltr: allow-comment"""
    base_proc = _git(repo_root, "rev-parse", "--verify", f"{base_commit}^{{commit}}")
    if base_proc.returncode != 0:
        return False
    base_oid = base_proc.stdout.strip()
    if not base_oid:
        return False
    current = head
    expected_second: str | None = base_oid
    seen: set[str] = set()
    while current not in seen:
        seen.add(current)
        first_parent = _clean_non_overlapping_merge_parent(repo_root, current, expected_second, base_oid)
        if first_parent is None:
            return False
        if has_impact_success(repo_root, first_parent):
            return True
        current = first_parent
        expected_second = None
    return False


def head_without_impact_record(repo_root: pathlib.Path, base_commit: str) -> str | None:
    """範囲試験が要る変更なのに成功記録の無い候補HEADを返す。記録が要らないか、あればNone。  pyfltr: allow-comment"""
    diff_proc = _git(repo_root, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", base_commit, "HEAD", "--")
    if diff_proc.returncode != 0:
        return None
    changed = [name for name in diff_proc.stdout.split("\0") if name]
    if not requires_impact_record(changed):
        return None
    head_proc = _git(repo_root, "rev-parse", "--verify", "HEAD")
    head = head_proc.stdout.strip()
    if (
        head_proc.returncode == 0
        and head
        and (has_impact_success(repo_root, head) or _has_inherited_impact_success(repo_root, head, base_commit))
    ):
        return None
    return head or "不明"


def check_integration_impact_record(repo_root: pathlib.Path, base_commit: str) -> int:
    """統合時検証でPythonファイル・役割文書変更に対する範囲試験の成功記録を照合する。  pyfltr: allow-comment"""
    if (head := head_without_impact_record(repo_root, base_commit)) is None:
        return 0
    print(
        f"統合の検証: 候補HEAD {head} にPythonファイルまたは役割文書"
        "（agent-toolkit/skills/delegate/roles/*.subagent.md）の変更が含まれるが、"
        "範囲試験の成功記録が無い。\n"
        "次の操作: 候補HEADで `uv run --frozen python scripts/lane_pytest_impact.py` を実行する。"
        "終了3（全件が必要）になった場合は `uv run --frozen python scripts/ci_candidate.py <統合先の完全OID>` "
        "または `make test` を実行してから統合の検証を再実行する。",
        file=sys.stderr,
    )
    return 1


def record_review_static_for_head(repo_root: pathlib.Path, base_commit: str) -> None:
    """現在のHEADと基点OIDの組で--review-staticの成功記録を保存する。  pyfltr: allow-comment"""
    head_proc = _git(repo_root, "rev-parse", "--verify", "HEAD")
    if head_proc.returncode == 0 and (head := head_proc.stdout.strip()):
        record_review_static_success(repo_root, head, base_commit)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    impact = sub.add_parser("record-impact", help="未commitの追跡差分が無ければ現在のHEADの成功記録を保存する")
    impact.add_argument("--source", required=True, choices=("lane-pytest-impact", "ci-candidate", "make-test"))
    args = parser.parse_args(argv)
    root = pathlib.Path.cwd()
    if args.command == "record-impact":
        if has_tracked_diff(root):
            return 0
        head_proc = _git(root, "rev-parse", "HEAD")
        if head_proc.returncode != 0 or not head_proc.stdout.strip():
            return 0
        record_impact_success(root, head_proc.stdout.strip(), source=args.source)
    return 0


if __name__ == "__main__":
    sys.exit(main())
