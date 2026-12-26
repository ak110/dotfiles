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
_REVIEW_STATIC_UNFINISHED_DIR = "review-static-unfinished"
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
    # json_fileは使わない。素のpython3で動くcheck_plugin_version.pyが、探索先を足す前に読むため。
    # pyfltr: allow-comment(判断の理由)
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
    # atomic_writeは使わない。CIが素のpython3で起動する
    # check_plugin_version.pyも本モジュールをインポートするため。 pyfltr: allow-comment(判断の理由)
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
    directory = records_dir(repo_root)
    if directory is None:
        return False
    return any(item.get("head") == head for item in _read_records(directory / _IMPACT_FILE))


def record_review_static_success(
    repo_root: pathlib.Path, head: str, base: str, *, now: float | None = None
) -> pathlib.Path | None:
    directory = records_dir(repo_root)
    if directory is None:
        return None
    path = directory / _REVIEW_STATIC_FILE
    timestamp = time.time() if now is None else now
    records = [item for item in _read_records(path) if not (item.get("head") == head and item.get("base") == base)]
    records.append({"head": head, "base": base, "branch": _branch(repo_root), "recorded_at": timestamp})
    _write_records(path, records, now=timestamp)
    (directory / _REVIEW_STATIC_UNFINISHED_DIR / head).unlink(missing_ok=True)
    return path


def _branch(repo_root: pathlib.Path) -> str | None:
    return _git(repo_root, "symbolic-ref", "--quiet", "HEAD").stdout.strip() or None


def previous_review_static_head(repo_root: pathlib.Path) -> str | None:
    """同じブランチで最後に全体に成功した、まだ統合先に入っていないコミット。

    レビューの指摘は`git commit --amend`でも直すため、今のHEADの祖先かは問わない。
    pyfltr: allow-comment(判断の理由)
    """
    directory, branch, refs = records_dir(repo_root), _branch(repo_root), integration_refs(repo_root)
    if directory is None or branch is None or not refs:
        return None
    for item in reversed(_read_records(directory / _REVIEW_STATIC_FILE)):
        head = item.get("head")
        if item.get("branch") != branch or not isinstance(head, str):
            continue
        if _git(repo_root, "cat-file", "-e", f"{head}^{{commit}}").returncode == 0 and not needs_review_static(repo_root, head):
            return None if any(_is_ancestor(repo_root, head, ref) for ref in refs) else head
    return None


def own_files_changed_since(repo_root: pathlib.Path, previous: str) -> set[str]:
    """取り込んだ統合先の変更は、統合先に入る前に確かめてあるため除く。 pyfltr: allow-comment(判断の理由)"""
    integrated = _git(repo_root, "merge-base", "HEAD", *integration_refs(repo_root)).stdout.strip()
    since = _changed_files(repo_root, previous, "HEAD")
    own = _changed_files(repo_root, integrated, "HEAD") if integrated else None
    if since is None or own is None:
        raise ValueError(f"前に成功した{previous}からの変更を調べられない")
    return since & own


def start_review_static(repo_root: pathlib.Path) -> None:
    """途中で止められた検査も成功とみなされないよう、始める時に記録し、成功した時に消す。
    並行するレーンが互いの記録を消さないよう、先端ごとに別のファイルへ書く。 pyfltr: allow-comment(判断の理由)
    """
    if (directory := records_dir(repo_root)) is None:
        return
    unfinished = directory / _REVIEW_STATIC_UNFINISHED_DIR
    unfinished.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - _RETENTION_SECONDS
    for path in unfinished.iterdir():
        with contextlib.suppress(OSError):
            if path.stat().st_mtime < cutoff:
                path.unlink()
    (unfinished / _git(repo_root, "rev-parse", "HEAD").stdout.strip()).touch()


def finish_review_static(repo_root: pathlib.Path) -> None:
    if (directory := records_dir(repo_root)) is not None:
        head = _git(repo_root, "rev-parse", "HEAD").stdout.strip()
        (directory / _REVIEW_STATIC_UNFINISHED_DIR / head).unlink(missing_ok=True)


def review_static_unfinished(repo_root: pathlib.Path, head: str) -> bool:
    directory = records_dir(repo_root)
    return directory is not None and (directory / _REVIEW_STATIC_UNFINISHED_DIR / head).exists()


def matching_review_static_bases(repo_root: pathlib.Path, head: str) -> list[str]:
    directory = records_dir(repo_root)
    if directory is None:
        return []
    seen: list[str] = []
    for item in _read_records(directory / _REVIEW_STATIC_FILE):
        if item.get("head") == head and isinstance(base := item.get("base"), str) and base and base not in seen:
            seen.append(base)
    return seen


def integration_refs(repo_root: pathlib.Path) -> list[str]:
    refs = ("refs/heads/develop", "refs/remotes/origin/develop")
    return [ref for ref in refs if _git(repo_root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").returncode == 0]


def _is_ancestor(repo_root: pathlib.Path, ancestor: str, descendant: str) -> bool:
    return _git(repo_root, "merge-base", "--is-ancestor", ancestor, descendant).returncode == 0


def needs_review_static(repo_root: pathlib.Path, head: str) -> bool:
    refs = integration_refs(repo_root)
    if any(_is_ancestor(repo_root, head, ref) for ref in refs):
        return False
    return not any(
        base != head and _is_ancestor(repo_root, base, head) and any(_is_ancestor(repo_root, base, ref) for ref in refs)
        for base in matching_review_static_bases(repo_root, head)
    )


_SCREEN_ASSETS = "agent-toolkit/agent_toolkit/_atk/serve/static/"
"""画面のJavaScriptとCSSだけの変更をCIに通さないと、当たる画面の試験を統合時の検証がホストで動かす。
pyfltr: allow-comment(判断の理由)
"""


def requires_impact_record(relative_paths: list[str]) -> bool:
    return any(
        path.endswith(".py")
        or (path.startswith("agent-toolkit/skills/delegate/roles/") and path.endswith(".subagent.md"))
        or path.startswith(_SCREEN_ASSETS)
        for path in relative_paths
    )


def _changed_files(repo_root: pathlib.Path, left: str, right: str) -> set[str] | None:
    proc = _git(repo_root, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", left, right, "--")
    if proc.returncode != 0:
        return None
    return {name for name in proc.stdout.split("\0") if name}


def _clean_non_overlapping_merge_parent(
    repo_root: pathlib.Path, commit: str, expected_second_parent: str | None, base_oid: str
) -> str | None:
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
    head = _git(repo_root, "rev-parse", "--verify", "HEAD").stdout.strip()
    return bool(head) and (has_impact_success(repo_root, head) or _has_inherited_impact_success(repo_root, head, base_commit))


def exact_ci_record(repo_root: pathlib.Path, base_commit: str) -> str | None:
    """HEADそのものの成功記録があり、統合先を含み、未コミットの変更（未追跡を含む）が無い時に限る。
    取り込み前の成功を引き継いだHEADは、統合先と合わせた形をCIが確かめていないため当てはまらない。
    pyfltr: allow-comment(判断の理由)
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
    if (head := head_without_impact_record(repo_root, base_commit)) is None:
        return 0
    print(
        f"統合時の検証: 候補HEAD {head} にPythonファイル、役割文書"
        "（agent-toolkit/skills/delegate/roles/*.subagent.md）、画面の資産（_atk/serve/static/）のどれかの変更が含まれるが、"
        "候補のCIの成功記録が無い。\n"
        "次の操作: 候補HEADで `uv run --frozen python scripts/ci_candidate.py` を実行し、"
        "成功してから統合時の検証を再実行する。\n"
        "マージキューか公開担当へ渡すレーンは、統合時の検証を実行せず、`atk lane submit`へ進む。",
        file=sys.stderr,
    )
    print(Check.MISTAKE, file=sys.stderr)
    return 1


def record_review_static_for_head(repo_root: pathlib.Path, base_commit: str) -> None:
    head_proc = _git(repo_root, "rev-parse", "--verify", "HEAD")
    if head_proc.returncode == 0 and (head := head_proc.stdout.strip()):
        record_review_static_success(repo_root, head, base_commit)
