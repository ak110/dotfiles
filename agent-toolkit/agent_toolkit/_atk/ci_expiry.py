from __future__ import annotations

import contextlib
import pathlib
import re
import shutil
import time

import filelock

from agent_toolkit._atk import git_sync
from agent_toolkit._atk.wi import layout
from agent_toolkit._common import ci_cache, json_file, private_notes, state_paths

_DAY = 86400
_OID = re.compile(r"[0-9a-f]{64}|[0-9a-f]{40}")
_CANDIDATE = re.compile(r"(?:[\w.-]+[-.])?([0-9a-f]{64}|[0-9a-f]{40})(?:[-.][\w.-]+)?\.json(?:\.logs)?")
_JOB = re.compile(r"job-\d+\.log")
_RELEASE = re.compile(r"(?:claude-plugin-validate|function-hooks-types)\.json")


def _fail(error: OSError) -> None:
    raise error


def _protected(notes: pathlib.Path) -> set[str]:
    references: set[str] = set()
    for path in layout.iter_entry_paths(notes, on_error=_fail):
        data = path.read_bytes()
        if not any(name in data for name in (b"ci-candidate", b"ci-lane", b"ci-first-failures", b"release-verification")):
            continue
        text = data.decode("utf-8-sig")
        if layout.entry_state_of(path, text) not in {"adopted", "rejected"}:
            references.update(_OID.findall(text))
    return references


def _directory(path: pathlib.Path) -> bool:
    return not path.is_symlink() and not path.is_junction() and path.is_dir()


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
    directory = state_paths.state_dir() / "ci-candidate"
    if not _directory(directory) or not prefix:
        return
    notes = private_notes.default_private_notes()
    cutoff = time.time() - 7 * _DAY
    with contextlib.suppress(OSError, ValueError), ci_cache.sweep_lock().acquire_write(timeout=0):
        obsolete = {}
        for path in directory.glob("*.json"):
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
            with git_sync.repo_lock(notes, timeout=0):
                protected = _protected(notes) if notes.exists() else set()
                for path, candidate in obsolete.items():
                    if candidate not in protected:
                        path.unlink()


def finish_rerun(sha: str, run: int, attempt: int) -> None:
    directory = state_paths.state_dir() / "ci-candidate"
    if not _directory(directory) or not _OID.fullmatch(sha):
        return
    for path in directory.glob(f"*{sha}*.rerun.json"):
        if (match := _CANDIDATE.fullmatch(path.name)) and match[1] == sha and not path.is_symlink():
            with contextlib.suppress(OSError):
                if json_file.read_object(path) == {"run": run, "attempt": attempt}:
                    path.unlink()


def _sweep_candidates(directory: pathlib.Path, cutoff: float, protected: set[str]) -> None:
    groups: dict[str, list[pathlib.Path]] = {}
    for item in directory.iterdir():
        if re.fullmatch(r"last-failure-[0-9a-f]{12}\.json", item.name):
            record = json_file.read_object(item)
            if record and isinstance(candidate := record.get("candidate"), str):
                protected.add(candidate)
        elif match := _CANDIDATE.fullmatch(item.name):
            if item.name.endswith(".json"):
                protected.add(match[1])
            else:
                groups.setdefault(match[1], []).append(item)
        elif (
            item.name.startswith(".")
            and item.name.endswith(".json.logs.expired")
            and _CANDIDATE.fullmatch(item.name[1:-8])
            and _old_bundle(item, _JOB, float("inf"))
        ):
            with contextlib.suppress(OSError):
                shutil.rmtree(item)
    for candidate, paths in groups.items():
        if candidate in protected:
            continue
        with contextlib.suppress(OSError):
            if not all(_old_bundle(path, _JOB, cutoff) for path in paths):
                continue
            for path in paths:
                _remove_bundle(path)


def sweep(now: float) -> None:
    root = state_paths.state_dir()
    failures = root / "ci-first-failures"
    candidates = root / "ci-candidate"
    releases = root / "release-verification"
    if not any(map(_directory, (failures, candidates, releases))):
        return
    notes = private_notes.default_private_notes()
    with (
        contextlib.suppress(filelock.Timeout),
        ci_cache.sweep_lock().acquire_write(timeout=0),
        git_sync.repo_lock(notes, timeout=0),
    ):
        protected = _protected(notes) if notes.exists() else set()
        if _directory(failures):
            for path in failures.iterdir():
                with contextlib.suppress(OSError):
                    if (
                        re.fullmatch(r"[0-9a-f]{64}\.json", path.name)
                        and path.stem not in protected
                        and _expired(path, now - 30 * _DAY)
                    ):
                        path.unlink()
        if _directory(candidates):
            _sweep_candidates(candidates, now - 7 * _DAY, protected)
        if _directory(releases):
            for path in releases.iterdir():
                with contextlib.suppress(OSError):
                    if (
                        _OID.fullmatch(path.name)
                        and path.name not in protected
                        and _old_bundle(path, _RELEASE, now - 30 * _DAY)
                    ):
                        shutil.rmtree(path)
