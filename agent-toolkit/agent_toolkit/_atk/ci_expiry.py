from __future__ import annotations

import contextlib
import logging
import os
import pathlib
import re
import shutil
import subprocess
import time
from collections.abc import Iterator

import filelock

from agent_toolkit._atk import git_sync
from agent_toolkit._atk.wi import layout
from agent_toolkit._common import ci_cache, json_file, private_notes, state_paths, unused_locks
from agent_toolkit._git import command

_DAY = 86400
_OID = re.compile(r"[0-9a-f]{64}|[0-9a-f]{40}")
_CANDIDATE = re.compile(r"(?:[\w.-]+[-.])?([0-9a-f]{64}|[0-9a-f]{40})(?:[-.][\w.-]+)?\.json(?:\.logs)?")
_LAST_FAILURE = re.compile(r"last-failure-[0-9a-f]{12}\.json")
_FAILURE_LOCK = re.compile(r"last-failure-[0-9a-f]{12}\.lock")
_PREFIX_DIRECTORY = re.compile(r"[0-9a-f]{16}")
_JOB = re.compile(r"job-\d+\.log")
_RELEASE = re.compile(r"(?:claude-plugin-validate|function-hooks-types)\.json")


def _fail(error: OSError) -> None:
    raise error


def _protected(notes: pathlib.Path) -> set[str]:
    references: set[str] = set()
    for path in layout.iter_entry_paths(notes, on_error=_fail):
        data = path.read_bytes()
        if not any(
            name in data
            for name in (b"ci-candidate", b"ci-lane", b"ci-first-failures", b"release-verification", b"last-failure-")
        ):
            continue
        text = data.decode("utf-8-sig")
        if layout.entry_state_of(path, text) not in {"adopted", "rejected"}:
            references.update(_OID.findall(text))
            references.update(_LAST_FAILURE.findall(text))
    return references


def _directory(path: pathlib.Path) -> bool:
    return not path.is_symlink() and not path.is_junction() and path.is_dir()


def _candidate_directories(root: pathlib.Path) -> list[pathlib.Path]:
    """ブランチの接頭辞別の保存先に加え、分ける前のコードが直下に残した記録も対象にする。 pyfltr: allow-comment(判断の理由)"""
    if not _directory(root):
        return []
    return [root, *(path for path in root.iterdir() if _PREFIX_DIRECTORY.fullmatch(path.name) and _directory(path))]


def _expired(path: pathlib.Path, cutoff: float) -> bool:
    return not path.is_symlink() and path.is_file() and path.stat().st_mtime < cutoff


def _old_bundle(path: pathlib.Path, pattern: re.Pattern[str], cutoff: float) -> bool:
    return (
        _directory(path)
        and path.stat().st_mtime < cutoff
        and all(pattern.fullmatch(child.name) and _expired(child, cutoff) for child in path.iterdir())
    )


def _remove_bundle(path: pathlib.Path) -> None:
    retired = path.with_name(f".{path.name}.expired")
    path.rename(retired)
    shutil.rmtree(retired)


def discard_superseded(repository: str, prefix: str, heads: dict[str, str]) -> None:
    """中断した待機の再開にはbaselineが要る。候補の照会でブランチの置換か消滅を確かめた後だけ回収する。
    pyfltr: allow-comment(判断の理由)
    """
    root = state_paths.state_dir() / "ci-candidate"
    if not _directory(root) or not prefix:
        return
    try:
        with ci_cache.sweep_lock().acquire_write(timeout=0):
            _discard_baselines(root, repository, prefix, heads)
    except filelock.Timeout:
        logging.getLogger(__name__).info("CIの記録が使用中。次の%sの照会でbaselineの回収をやり直す", prefix)
    except OSError, ValueError:
        logging.getLogger(__name__).debug("CIのbaselineの回収に失敗した", exc_info=True)


def _discard_baselines(root: pathlib.Path, repository: str, prefix: str, heads: dict[str, str]) -> None:
    cutoff = time.time() - 7 * _DAY
    obsolete = {}
    for path in (path for directory in _candidate_directories(root) for path in directory.glob("*.json")):
        if (match := _CANDIDATE.fullmatch(path.name)) and _expired(path, cutoff):
            record = json_file.read_object(path) or {}
            ref = record.get("ref")
            if (
                record.get("repository") == repository
                and record.get("sha") == match[1]
                and isinstance(ref, str)
                and ref.startswith(f"refs/heads/{prefix}")
                and match[1] not in heads.values()
            ):
                obsolete[path] = match[1]
    if obsolete:
        notes = private_notes.default_private_notes()
        with git_sync.repo_lock(notes, timeout=0):
            protected = _protected(notes) if notes.exists() else set()
            for path, candidate in obsolete.items():
                if candidate not in protected:
                    path.unlink()


def finish_rerun(sha: str, run: int, attempt: int) -> None:
    if not _OID.fullmatch(sha):
        return
    directories = _candidate_directories(state_paths.state_dir() / "ci-candidate")
    for path in (path for directory in directories for path in directory.glob(f"*{sha}*.rerun.json")):
        if (match := _CANDIDATE.fullmatch(path.name)) and match[1] == sha and not path.is_symlink():
            with contextlib.suppress(OSError):
                record = json_file.read_object(path) or {}
                if record.get("run") == run and record.get("attempt") == attempt:
                    path.unlink()


def worktree_origin(worktree: str) -> dict[str, str]:
    """作業ツリーが消えたのかマウントが外れただけなのかを後で見分けるため、マウント先も残す。
    pyfltr: allow-comment(判断の理由)
    """
    tree = pathlib.Path(worktree)
    return {"worktree": worktree, "mount": str(next(path for path in (tree, *tree.parents) if os.path.ismount(path)))}


def _abandoned(record: dict[str, object], *, rerun: str | None = None) -> bool:
    value, mount = record.get("worktree"), record.get("mount")
    if not isinstance(value, str) or not isinstance(mount, str) or not (tree := pathlib.Path(value)).is_absolute():
        return False
    try:
        tree.lstat()
    except FileNotFoundError:
        return tree.is_relative_to(mount) and os.path.ismount(mount)
    if not rerun or not _directory(tree) or not (tree / ".git").exists():
        return False
    # 前回の失敗は次の提出にも要る。再実行の印だけは、元の候補から先へ進んだら役目を終える。
    # pyfltr: allow-comment(判断の理由)
    head = command.run(["rev-parse", "--verify", "HEAD"], tree, capture_output=True, text=True, check=True).stdout.strip()
    return bool(
        head != rerun
        and _OID.fullmatch(head)
        and command.run(["merge-base", "--is-ancestor", rerun, head], tree, capture_output=True).returncode == 0
    )


def _candidate_targets(root: pathlib.Path, cutoff: float) -> Iterator[tuple[str, pathlib.Path]]:
    groups: dict[str, list[pathlib.Path]] = {}
    protected: set[str] = set()
    for item in (item for directory in _candidate_directories(root) for item in directory.iterdir()):
        if _LAST_FAILURE.fullmatch(item.name):
            record = json_file.read_object(item)
            if record and isinstance(candidate := record.get("candidate"), str) and _OID.fullmatch(candidate):
                if _expired(item, cutoff) and _expired_failure(record):
                    yield candidate, item
                else:
                    protected.add(candidate)
        elif match := _CANDIDATE.fullmatch(item.name):
            if item.name.endswith(".logs"):
                groups.setdefault(match[1], []).append(item)
            elif item.name.endswith(".rerun.json") and _expired(item, cutoff) and _expired_rerun(item, match[1]):
                yield match[1], item
            else:
                protected.add(match[1])
        elif (
            item.name.startswith(".")
            and item.name.endswith(".json.logs.expired")
            and _CANDIDATE.fullmatch(item.name[1:-8])
            and _old_bundle(item, _JOB, float("inf"))
        ):
            shutil.rmtree(item)
        elif _FAILURE_LOCK.fullmatch(item.name):
            _remove_failure_lock(item, cutoff)
    for candidate, paths in groups.items():
        if candidate not in protected and all(_old_bundle(path, _JOB, cutoff) for path in paths):
            for path in paths:
                yield candidate, path


def _remove_failure_lock(lock: pathlib.Path, cutoff: float) -> None:
    with contextlib.suppress(OSError):
        unused_locks.remove_if_unused(
            lock, unused=lambda: _expired(lock, cutoff) and not os.path.lexists(lock.with_suffix(".json"))
        )


def _expired_failure(record: dict[str, object]) -> bool:
    if record.keys() - {"push_id"} != {"branch", "candidate", "prefix", "run_id", "url", "shown_job_ids", "worktree", "mount"}:
        return False
    if record["run_id"] is not None and not isinstance(record["run_id"], int):
        return False
    with contextlib.suppress(OSError, ValueError):
        return _abandoned(record)
    return False


def _expired_rerun(path: pathlib.Path, sha: str) -> bool:
    record = json_file.read_object(path)
    if (
        record
        and set(record) == {"run", "attempt", "worktree", "mount"}
        and all(isinstance(record[key], int) and record[key] > 0 for key in ("run", "attempt"))
    ):
        with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
            return _abandoned(record, rerun=sha)
    return False


def _targets(
    failures: pathlib.Path, candidates: pathlib.Path, releases: pathlib.Path, now: float
) -> Iterator[tuple[str, pathlib.Path]]:
    if _directory(failures):
        for path in failures.iterdir():
            if re.fullmatch(r"[0-9a-f]{64}\.json", path.name) and _expired(path, now - 30 * _DAY):
                yield path.stem, path
    yield from _candidate_targets(candidates, now - 7 * _DAY)
    if _directory(releases):
        for path in releases.iterdir():
            if _OID.fullmatch(path.name) and _old_bundle(path, _RELEASE, now - 30 * _DAY):
                yield path.name, path


def sweep(now: float) -> None:
    root = state_paths.state_dir()
    directories = root / "ci-first-failures", root / "ci-candidate", root / "release-verification"
    if not any(map(_directory, directories)):
        return
    with ci_cache.sweep_lock().acquire_write(timeout=0):
        if not (targets := list(_targets(*directories, now))):
            return
        notes = private_notes.default_private_notes()
        with git_sync.repo_lock(notes, timeout=0):
            protected = _protected(notes) if notes.exists() else set()
            protected.update(key for key, path in targets if path.name in protected)
            for key, path in targets:
                if key in protected:
                    continue
                if path.name.endswith(".json"):
                    path.unlink()
                elif path.name.endswith(".logs"):
                    _remove_bundle(path)
                else:
                    shutil.rmtree(path)
