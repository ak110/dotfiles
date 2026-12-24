"""候補のCIと実行レビュー前静的検査の成功記録を、同じリポジトリの全作業ツリーで共有して読み書きする。  pyfltr: allow-comment"""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
from typing import Any

from check_rejection import Check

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
    # json_fileは使わない。素のpython3で動くcheck_plugin_version.pyが、探索先を足す前に読むため。  # pyfltr: allow-comment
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
    # atomic_writeは使わない。CIが素のpython3で起動する  pyfltr: allow-comment
    # check_plugin_version.pyも本モジュールをimportするため。  pyfltr: allow-comment
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
        os.replace(tmp_name, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def record_impact_success(repo_root: pathlib.Path, head: str, *, now: float | None = None) -> pathlib.Path | None:
    """候補HEADのCI全体の成功を記録する。  pyfltr: allow-comment"""
    directory = records_dir(repo_root)
    if directory is None:
        return None
    path = directory / _IMPACT_FILE
    timestamp = time.time() if now is None else now
    records = [item for item in _read_records(path) if item.get("head") != head]
    records.append({"head": head, "recorded_at": timestamp})
    _write_records(path, records, now=timestamp)
    return path


def has_impact_success(repo_root: pathlib.Path, head: str) -> bool:
    """候補HEADのCI全体の成功記録があるか返す。  pyfltr: allow-comment"""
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


def integration_refs(repo_root: pathlib.Path) -> list[str]:
    """統合先を指すローカルとremote追跡のrefのうち、実在するものを返す。  pyfltr: allow-comment"""
    refs = ("refs/heads/develop", "refs/remotes/origin/develop")
    return [ref for ref in refs if _git(repo_root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").returncode == 0]


def _is_ancestor(repo_root: pathlib.Path, ancestor: str, descendant: str) -> bool:
    return _git(repo_root, "merge-base", "--is-ancestor", ancestor, descendant).returncode == 0


def needs_review_static(repo_root: pathlib.Path, head: str) -> bool:
    """統合先に入っていないcommitで、`--review-static`の有効な成功記録がないか返す。

    基点が統合先に含まれ、対象の祖先である記録だけを有効とする。
    pyfltr: allow-comment
    """
    refs = integration_refs(repo_root)
    if any(_is_ancestor(repo_root, head, ref) for ref in refs):
        return False
    return not any(
        base != head and _is_ancestor(repo_root, base, head) and any(_is_ancestor(repo_root, base, ref) for ref in refs)
        for base in matching_review_static_bases(repo_root, head)
    )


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


def ci_passed(repo_root: pathlib.Path, base_commit: str) -> bool:
    """HEADか、引き継げる取り込み前のHEADに、CI全体の成功記録があるか返す。  pyfltr: allow-comment"""
    head = _git(repo_root, "rev-parse", "--verify", "HEAD").stdout.strip()
    return bool(head) and (has_impact_success(repo_root, head) or _has_inherited_impact_success(repo_root, head, base_commit))


def exact_ci_record(repo_root: pathlib.Path, base_commit: str) -> str | None:
    """CIが確かめた形のまま統合できるHEADなら、CI全体の成功記録のファイルとHEADを1行で返す。それ以外はNoneを返す。

    HEADそのものの成功記録があり、統合先を含み、未commitの変更（未追跡を含む）が無い時に限る。
    取り込み前の成功を引き継いだHEADは、統合先と合わせた形をCIが確かめていないため当てはまらない。
    pyfltr: allow-comment
    """
    head = _git(repo_root, "rev-parse", "--verify", "HEAD").stdout.strip()
    directory = records_dir(repo_root)
    if not head or directory is None or not has_impact_success(repo_root, head):
        return None
    if _git(repo_root, "merge-base", "--is-ancestor", base_commit, head).returncode != 0:
        return None
    status = _git(repo_root, "status", "--porcelain")
    return f"{directory / _IMPACT_FILE} の {head}" if status.returncode == 0 and not status.stdout else None


def head_without_impact_record(repo_root: pathlib.Path, base_commit: str) -> str | None:
    """候補のCIが要る変更なのに成功記録の無い候補HEADを返す。記録が要らないか、あればNone。  pyfltr: allow-comment"""
    diff_proc = _git(repo_root, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", base_commit, "HEAD", "--")
    if diff_proc.returncode != 0:
        return None
    changed = [name for name in diff_proc.stdout.split("\0") if name]
    if not requires_impact_record(changed):
        return None
    if ci_passed(repo_root, base_commit):
        return None
    return _git(repo_root, "rev-parse", "--verify", "HEAD").stdout.strip() or "不明"


def check_integration_impact_record(repo_root: pathlib.Path, base_commit: str) -> int:
    """統合時検証でPythonファイル・役割文書変更に対する候補のCIの成功記録を照合する。  pyfltr: allow-comment"""
    if (head := head_without_impact_record(repo_root, base_commit)) is None:
        return 0
    print(
        f"統合の検証: 候補HEAD {head} にPythonファイルまたは役割文書"
        "（agent-toolkit/skills/delegate/roles/*.subagent.md）の変更が含まれるが、"
        "候補のCIの成功記録が無い。\n"
        "次の操作: 候補HEADで `uv run --frozen python scripts/ci_candidate.py` を実行し、成功してから統合の検証を再実行する。\n"
        "`atk lane handoff`で公開担当へ渡すレーンは、統合の検証を実行せず、`atk lane handoff`へ進む。",
        file=sys.stderr,
    )
    print(Check.MISTAKE, file=sys.stderr)
    return 1


def record_review_static_for_head(repo_root: pathlib.Path, base_commit: str) -> None:
    """現在のHEADと基点OIDの組で--review-staticの成功記録を保存する。  pyfltr: allow-comment"""
    head_proc = _git(repo_root, "rev-parse", "--verify", "HEAD")
    if head_proc.returncode == 0 and (head := head_proc.stdout.strip()):
        record_review_static_success(repo_root, head, base_commit)
