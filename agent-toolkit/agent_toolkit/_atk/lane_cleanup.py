"""レーン資源の安全な回収と旧所有登録の回復。"""

from __future__ import annotations

import base64
import concurrent.futures
import contextlib
import csv
import dataclasses
import functools
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import time
import typing
from collections.abc import Iterable, Mapping

from agent_toolkit._atk import lane_activity as _lane_activity
from agent_toolkit._atk import lane_launch_cache, lane_prepare_outputs, lane_retirement, managed_temp
from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._atk.managed_temp import permissions as temp_permissions
from agent_toolkit._common import worktree_hooks
from agent_toolkit._git import worktrees as git_worktrees

_CACHE_SIGNATURE = b"Signature: 8a477f597d28d172789f06886806bc55"


def _starts_with_regular_file(path: pathlib.Path, prefix: bytes) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    with path.open("rb") as handle:
        return handle.read(len(prefix)) == prefix


def _recorded_venv_files(root: pathlib.Path) -> dict[pathlib.Path, tuple[str, str]]:
    installed: dict[pathlib.Path, tuple[str, str]] = {}
    for site in (root / "Lib" / "site-packages", *root.glob("lib/python*/site-packages")):
        for record in site.glob("*.dist-info/RECORD"):
            if record.is_symlink() or not record.is_file() or not record.resolve().is_relative_to(root):
                continue
            with record.open(encoding="utf-8", newline="") as source:
                for row in csv.reader(source, strict=True):
                    if len(row) == 3:
                        target = pathlib.Path(os.path.normpath(site / row[0]))
                        if target.is_relative_to(root):
                            installed[target.relative_to(root)] = (row[1], row[2])
    return installed


def _is_bytecode(relative: pathlib.Path) -> bool:
    return relative.parent.name == "__pycache__" and relative.suffix == ".pyc"


def _record_matches(path: pathlib.Path, recorded: tuple[str, str]) -> bool:
    digest, length = recorded
    if not digest and not length:
        return path.name == "RECORD" and path.parent.name.endswith(".dist-info")
    if not length.isdecimal() or path.stat().st_size != int(length):
        return False
    algorithm, _, encoded = digest.partition("=")
    if algorithm != "sha256":
        return False
    with path.open("rb") as source:
        computed = hashlib.file_digest(source, "sha256").digest()
    return base64.urlsafe_b64encode(computed).decode("ascii").rstrip("=") == encoded


def _venv_file(root: pathlib.Path, relative: pathlib.Path, installed: dict[pathlib.Path, tuple[str, str]]) -> bool:
    if relative in installed:
        return _record_matches(root / relative, installed[relative])
    if _is_bytecode(relative):
        return True
    if len(relative.parts) == 1:
        return relative.name in {".gitignore", ".lock", "CACHEDIR.TAG", "pyvenv.cfg", "lib64"}
    if len(relative.parts) != 2 or relative.parts[0] not in {"bin", "Scripts"}:
        return False
    return bool(
        re.fullmatch(r"python(?:w|3(?:\.\d+)?)?(?:\.exe)?", relative.name)
        or relative.name
        in {
            "activate",
            "activate.bat",
            "activate.csh",
            "activate.fish",
            "activate.nu",
            "activate.ps1",
            "activate_this.py",
            "deactivate.bat",
            "activate.xsh",
            "pydoc.bat",
        }
    )


def _cache_file(root: pathlib.Path, relative: pathlib.Path) -> bool:
    if len(relative.parts) == 1:
        return relative.name in {"CACHEDIR.TAG", ".gitignore"} or (
            root.name == ".pytest_cache" and relative.name == "README.md"
        )
    if root.name == ".ruff_cache":
        return (
            len(relative.parts) == 2
            and bool(re.fullmatch(r"\d+\.\d+\.\d+.*", relative.parts[0]))
            and relative.name.isascii()
            and relative.name.isdecimal()
        )
    return relative.as_posix() in {"v/cache/nodeids", "v/cache/lastfailed", "v/cache/stepwise"}


PROJECTION_MANIFEST = pathlib.Path(".agent-toolkit-generated-files.json")
_HASH_ONLY_ROOTS = frozenset({".hypothesis", "rust/claude-statusline/target", "agent-toolkit/.claude-plugin/types"})


def projection_manifest(root_name: str, outputs: Mapping[pathlib.Path, tuple[bytes, int]]) -> tuple[bytes, int]:
    files = {path.as_posix(): hashlib.sha256(content).hexdigest() for path, (content, _mode) in sorted(outputs.items())}
    return (json.dumps({"root": root_name, "files": files}, ensure_ascii=False) + "\n").encode(), 0o644


def _projection_fingerprints(path: pathlib.Path) -> dict[str, str] | None:
    marker = path / PROJECTION_MANIFEST
    if marker.is_symlink() or not marker.is_file():
        return None
    try:
        decoded = json.loads(marker.read_text(encoding="utf-8"))
    except OSError, UnicodeError, ValueError:
        return None
    if not isinstance(decoded, dict) or decoded.get("root") != path.name:
        return None
    files = decoded.get("files")
    if not isinstance(files, dict) or not files or PROJECTION_MANIFEST.as_posix() in files:
        return None
    if any(not isinstance(value, str) or re.fullmatch(r"[a-f0-9]{64}", value) is None for value in files.values()):
        return None
    return files


def _matches_projection_file(path: pathlib.Path, expected: str | None) -> bool:
    if expected is None or path.is_symlink() or not path.is_file():
        return False
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest() == expected


def _hashed_output_blocker(worktree: pathlib.Path, relative: pathlib.Path) -> pathlib.Path | None:
    path = worktree
    for part in relative.parts:
        path /= part
        if path.is_symlink() or path.is_junction() or not path.is_dir():
            return path.relative_to(worktree)
    fingerprints = _projection_fingerprints(path)
    if fingerprints is None:
        return relative

    def on_error(error: OSError) -> typing.Never:
        raise error

    pending = set(fingerprints)
    projected_dirs = {parent.as_posix() for name in pending for parent in pathlib.PurePosixPath(name).parents}
    for directory, folders, files in path.walk(on_error=on_error):
        for name in (*folders, *files):
            child = directory / name
            key = child.relative_to(path).as_posix()
            if (
                name.casefold() == ".git"
                or child.is_symlink()
                or child.is_junction()
                or (name in folders and key not in projected_dirs)
            ):
                return child.relative_to(worktree)
            if name in files and key != PROJECTION_MANIFEST.as_posix():
                if not _matches_projection_file(child, fingerprints.get(key)):
                    return child.relative_to(worktree)
                pending.remove(key)
    return relative if pending else None


def _registered_generated_directory(worktree: pathlib.Path, raw: str) -> bool:
    relative = pathlib.Path(raw)
    if not raw.endswith("/") or relative.is_absolute() or ".." in relative.parts:
        return False
    path = worktree / relative
    if relative == lane_launch_cache.RELATIVE_PATH:
        return not path.parent.is_symlink() and not path.parent.is_junction() and lane_launch_cache.recognized(path)
    if path.is_symlink() or path.is_junction() or not path.is_dir():
        return False
    if path.name == "__pycache__":
        return all(child.is_file() and not child.is_symlink() and child.suffix == ".pyc" for child in path.iterdir())
    if path.name in {".pytest_cache", ".ruff_cache"}:
        recognized = _starts_with_regular_file(path / "CACHEDIR.TAG", _CACHE_SIGNATURE)
    elif relative == pathlib.Path(".venv"):
        recognized = _starts_with_regular_file(path / "pyvenv.cfg", b"home = ")
    elif relative == pathlib.Path("agent-toolkit-codex"):
        recognized = _starts_with_regular_file(path / "GENERATED.md", "# 自動生成ファイル".encode())
    elif relative.as_posix() in {"agent-toolkit-agy", "agent-basics-agy"}:
        manifest = path / "plugin.json"
        if manifest.is_symlink() or not manifest.is_file() or not (worktree / ".claude-plugin" / "marketplace.json").is_file():
            return False
        metadata = json.loads(manifest.read_text(encoding="utf-8"))
        recognized = isinstance(metadata, dict) and metadata.get("name") == path.name.removesuffix("-agy")
    else:
        return False
    if not recognized:
        return False

    def on_error(error: OSError) -> typing.Never:
        raise error

    is_venv = relative == pathlib.Path(".venv")
    try:
        installed = _recorded_venv_files(path) if is_venv else {}
    except csv.Error:
        return False
    is_cache = path.name in {".pytest_cache", ".ruff_cache"}
    fingerprints = None if is_venv or is_cache else _projection_fingerprints(path)
    if not is_venv and not is_cache and fingerprints is None:
        return False
    projected_dirs = {
        parent.as_posix() for relative in fingerprints or () for parent in pathlib.PurePosixPath(relative).parents
    }
    for directory, folders, files in path.walk(on_error=on_error):
        if ".git" in {name.casefold() for name in (*folders, *files)}:
            return False
        if any((directory / name).is_junction() for name in folders):
            return False
        if fingerprints is not None and any(
            name != "__pycache__" and (directory / name).relative_to(path).as_posix() not in projected_dirs for name in folders
        ):
            return False
        for name in files:
            file = directory / name
            child = file.relative_to(path)
            if is_venv:
                if not _venv_file(path, child, installed):
                    return False
                if child == pathlib.Path("lib64") and (not file.is_symlink() or file.resolve() != path / "lib"):
                    return False
            elif is_cache:
                if not _cache_file(path, child):
                    return False
            elif (
                fingerprints is not None
                and child != PROJECTION_MANIFEST
                and not _is_bytecode(child)
                and not _matches_projection_file(file, fingerprints.get(child.as_posix()))
            ):
                return False
    return True


@dataclasses.dataclass
class _WorktreeData:
    reasons: list[str] = dataclasses.field(default_factory=list)
    generated_untracked: bool = False
    prepare_inventory: lane_prepare_outputs.Inventory = dataclasses.field(default_factory=dict)

    @property
    def reason(self) -> str | None:
        return "; ".join(self.reasons) or None


def _status_paths(status: Iterable[str]) -> Iterable[tuple[str, str]]:
    entries = iter(status)
    for entry in entries:
        match entry[:2]:
            case "? " | "! ":
                yield entry[0], entry[2:]
            case "1 ":
                yield "tracked", entry.split(" ", 8)[8]
            case "2 ":
                yield "tracked", entry.split(" ", 9)[9]
                renamed = next(entries, "")
                if not renamed:
                    raise ValueError("git statusのrename前のパスを確認できない")
                yield "tracked", renamed
            case "u ":
                yield "tracked", entry.split(" ", 10)[10]
            case "" | "# ":
                continue
            case _:
                raise ValueError(f"git statusの出力種別を確認できない: {entry[:2]!r}")


def _worktree_data(
    worktree: pathlib.Path,
    protected_paths: Iterable[str],
    *,
    record: dict[str, typing.Any] | None = None,
    inspect_ignored: bool = True,
    read_only: bool = False,
    gitdir: pathlib.Path | None = None,
    status: list[str] | None = None,
) -> _WorktreeData:
    result = _WorktreeData()
    path = worktree.resolve()
    nested = sorted(other for other in map(pathlib.Path, protected_paths) if other != path and other.is_relative_to(path))
    if nested:
        result.reasons.append("別のworktreeを内包するため回収しない: " + ", ".join(str(other) for other in nested))
    if gitdir is None:
        gitdir = pathlib.Path(_lane_records.git(worktree, "rev-parse", "--absolute-git-dir"))
    locked = os.path.lexists(gitdir / "locked")
    if locked:
        result.reasons.append("ロック中のworktreeは回収しない")
    if not (read_only or nested or locked):
        _lane_activity.prepare_unignored(worktree)
    operations = sorted(name for name in _GIT_OPERATIONS if os.path.lexists(gitdir / name))
    if operations:
        result.reasons.append(f"worktreeでGit操作が中断中: {', '.join(operations)}")
    if status is None:
        inspect_args = ("--ignored=matching",) if inspect_ignored else ()
        try:
            status = _lane_records.git(
                worktree,
                "--no-optional-locks",
                "status",
                "--porcelain=v2",
                *inspect_args,
                "--untracked-files=normal",
                "--ignore-submodules=none",
                "-z",
            ).split("\0")
        except _lane_records.record_errors() as error:
            result.reasons.append(str(error))
            return result

    roots: list[pathlib.Path] = []
    blocked: set[pathlib.Path] = set()
    if record and inspect_ignored:
        outputs = record.get("prepare_outputs", {})
        if not isinstance(outputs, dict):
            raise ValueError("準備出力の所有記録を確認できない")
        raw_roots = outputs.get("roots", record.get("commands", {}).get("prepare_outputs", []))
        if not isinstance(raw_roots, list) or not all(isinstance(raw, str) for raw in raw_roots):
            raise ValueError("準備出力の所有記録を確認できない")
        roots = [lane_prepare_outputs.relative_path(raw) for raw in raw_roots]
        if roots:
            recorded = outputs.get("entries", {}) if record.get("ready") else {}
            result.prepare_inventory, blocked = lane_prepare_outputs.compare(worktree, roots, recorded)
    dirty = set()
    ignored = set()
    for code, raw in _status_paths(status):
        if code == "tracked":
            dirty.add(raw)
            continue
        relative = pathlib.Path(raw)
        covered = any(relative.is_relative_to(root) for root in roots)
        below = [root for root in roots if root.is_relative_to(relative)]
        if covered or below:
            if below and not covered:
                blocked.update(lane_prepare_outputs.siblings(worktree, relative, below))
            if code == "?":
                result.generated_untracked = True
        elif code == "?":
            dirty.add(raw)
        elif not record or not record.get("ready"):
            ignored.add(raw)
        else:
            try:
                if raw.endswith("/") and raw.removesuffix("/") in _HASH_ONLY_ROOTS:
                    blocker = _hashed_output_blocker(worktree, relative)
                    if blocker is not None:
                        ignored.add(blocker.as_posix())
                elif not _registered_generated_directory(worktree, raw):
                    ignored.add(raw)
            except _lane_records.record_errors() as error:
                result.reasons.append(f"無視対象を確認できない: {raw}: {error}")
    if dirty:
        result.reasons.append(f"未commitまたは未追跡の変更がある: {', '.join(sorted(dirty))}")
    if ignored:
        result.reasons.append(f"Gitの無視対象または新たな変更がある: {', '.join(sorted(ignored))}")
    if blocked:
        result.reasons.append(f"準備出力として確認できない: {', '.join(sorted(path.as_posix() for path in blocked))}")
    return result


def _registered_worktree_data(
    record: dict[str, typing.Any], worktree: pathlib.Path, trees: dict[str, str], *, inspect_ignored: bool = True
) -> _WorktreeData:
    listed = _lane_records.list_resources()
    if listed["errors"]:
        return _WorktreeData(["所有登録を確認できないため回収しない"])
    protected_paths = (
        {str(pathlib.Path(item["record"]["worktree"]).resolve()) for item in listed["records"]}
        | set(trees)
        | lane_retirement.integration_worktrees(record["common_dir"])
    )
    return _worktree_data(worktree, protected_paths, record=record, inspect_ignored=inspect_ignored)


def _remove_registered_worktree(repo: pathlib.Path, worktree: pathlib.Path, data: _WorktreeData) -> None:
    temp_permissions.prepare_tree(worktree)
    if data.generated_untracked:
        # 未追跡の準備出力だけを取り除き、通常のgit worktree removeによるGit側の再判定を残す。  # pyfltr: allow-comment
        index = _lane_records.git(worktree, "ls-files", "--stage", "-z")
        if any(entry.startswith("160000 ") for entry in index.split("\0")):
            raise ValueError("submoduleを含むworktreeは準備出力が未追跡のままでは回収しない")
        untracked = _lane_records.git(worktree, "ls-files", "--others", "--exclude-standard", "-z")
        paths = [pathlib.Path(raw) for raw in untracked.split("\0") if raw]
        lane_prepare_outputs.remove_untracked(worktree, paths, data.prepare_inventory)
    _lane_records.git(repo, "worktree", "remove", str(worktree))


def _protected_worktree(repo: pathlib.Path, worktree: pathlib.Path, common_dir: str) -> bool:
    path = worktree.resolve()
    return (
        path == git_worktrees.list_worktrees(repo, timeout=_lane_records.TIMEOUT)[0].path.resolve()
        or pathlib.Path.cwd().is_relative_to(path)
        or str(path) in lane_retirement.integration_worktrees(common_dir)
    )


def _eligibility(
    record: dict[str, typing.Any],
    repo: pathlib.Path,
    state: _lane_records.ResourceState,
    *,
    wait_release: bool,
    retire_integrated: bool,
) -> _WorktreeData:
    data = _WorktreeData()
    origin = pathlib.Path(record["repo"])
    worktree = pathlib.Path(record["worktree"])
    if state.absent:
        return data
    if not record.get("ready"):
        return _WorktreeData(["作成または環境準備が未完了"])
    selected = _lane_records.selection_state(record)["integrated"]
    if not selected and (not retire_integrated or not state.branch):
        return _WorktreeData(["選定の統合状態が未統合"])
    if repo != origin and record["base_branch"] not in _lane_records.branches(repo):
        return _WorktreeData(["登録の統合先branchを確認できない"])
    if state.worktree_path:
        activity = _lane_activity.worktree_activity(worktree, wait_release=wait_release)
        if activity:
            return _WorktreeData([activity])
    trees = _lane_records.worktrees(repo)
    if state.worktree_registered and (worktree in {origin, repo} or _protected_worktree(repo, worktree, record["common_dir"])):
        return _WorktreeData(["主・呼出元・統合先のworktreeを回収しない"])
    if state.branch and (
        record["branch"] in {"worktree-process-loop", record["base_branch"]}
        or record["branch"] in lane_retirement.upstream_branches(repo)
    ):
        return _WorktreeData(["統合先またはupstreamを設定したbranchを回収しない"])
    if state.worktree_registered:
        if trees.get(str(worktree)) != record["branch"]:
            return _WorktreeData(["worktreeの登録が所有記録と異なる"])
        if state.worktree_path:
            if worktree.is_symlink() or worktree.is_junction() or _lane_records.common(worktree) != record["common_dir"]:
                return _WorktreeData(["worktreeのGit共通ディレクトリが所有記録と異なる"])
            use_delete_procedure = bool(record["commands"].get("delete") and not record["teardown_done"])
            if repo != origin and (record.get("project_hook") or use_delete_procedure):
                procedure = "WorktreeRemove hookの確認" if record.get("project_hook") else "delete手順"
                return _WorktreeData([f"{procedure}に必要な統合先worktreeがない: {origin}"])
            use_remove_hook = bool(record.get("project_hook") and worktree_hooks.configured(repo, "WorktreeRemove"))
            has_prepare_outputs = bool(record.get("prepare_outputs") or record["commands"].get("prepare_outputs"))
            data = _registered_worktree_data(
                record,
                worktree,
                trees,
                inspect_ignored=not use_remove_hook and (not use_delete_procedure or has_prepare_outputs or not selected),
            )
    elif state.worktree_path:
        return _WorktreeData(["登録の無いworktreeが残っている"])
    if state.branch:
        try:
            if selected:
                _lane_records.branch_is_integrated(record, repo)
            else:
                lane_retirement.prove(record, repo)
        except _lane_records.record_errors() as error:
            if not data.reason:
                raise
            data.reasons.insert(0, str(error))
    return data


def retained_resource(path: pathlib.Path, error: BaseException) -> dict[str, str]:
    retained = {"record_path": str(path), "reason": str(error)}
    if isinstance(error, managed_temp.ManagedTempError):
        retained["next_action"] = error.next_action
    return retained


def _cleanup_state(record: dict[str, typing.Any], repo: pathlib.Path) -> _lane_records.ResourceState:
    if _lane_records.cleanup_repository(record) != repo:
        raise ValueError("回収直前にGitの照会先が変わった。同じ回収操作を再実行する")
    return _lane_records.resource_state(record, lookup=repo)


def cleanup_session(
    session_id: str | None, *, only: pathlib.Path | None = None, wait_release: bool = True, retire_integrated: bool = False
) -> dict[str, typing.Any]:
    """全登録を先に判定し、安全な対象だけを回収する。結果は削除対象の外へ保持する。

    onlyを指定すると、その登録だけを同じ条件で判定・回収する。
    自動終了ではwait_release=Falseを渡し、終了資源の解放が未確認なら理由付きで保持する。
    """
    result: dict[str, typing.Any] = {"session_id": session_id, "removed": [], "retained": [], "recovered": [], "missing": []}
    result["retire_integrated"] = retire_integrated
    if session_id is None or not _lane_records.session_directory(session_id).exists():
        return result
    with _lane_records.locked(session_id) as directory, contextlib.ExitStack() as lane_locks:
        records: list[tuple[pathlib.Path, dict[str, typing.Any]]] = []
        for path in sorted(directory.glob("lane-*.json")):
            if only is not None and path != only:
                continue
            try:
                # 統合中のレーンは待たずに保持する。統合はレーン単位の排他を持ったまま所有session単位を短く取るため、
                # ここで待つと取得順が逆になる。
                lane_locks.enter_context(_lane_records.lane_locked(path, blocking=False))
                record = json.loads(path.read_text(encoding="utf-8"))
                if record["session_id"] != session_id or path.stem != record["lane"]:
                    raise ValueError("登録の所有sessionまたはlaneが異なる")
                repo = _lane_records.cleanup_repository(record)
                state = _lane_records.resource_state(record, lookup=repo)
                if _lane_records.recovered(record) and not state.absent:
                    result["recovered"].append({"record_path": str(path), **record["recovery"]})
                    continue
                held = record.get("selection")
                data = _eligibility(record, repo, state, wait_release=wait_release, retire_integrated=retire_integrated)
                if record.get("selection") != held:
                    _lane_records.save(path, record)
                if reason := data.reason:
                    result["retained"].append({"record_path": str(path), "reason": reason})
                else:
                    if not state.worktree_path and (repo == pathlib.Path(record["repo"]) or state.absent):
                        integration = record.get("integration")
                        recovery = record.get("recovery")
                        last_head = (
                            integration.get("new_head")
                            if isinstance(integration, dict) and isinstance(integration.get("new_head"), str)
                            else recovery.get("head")
                            if isinstance(recovery, dict) and isinstance(recovery.get("head"), str)
                            else record.get("initial_head")
                        )
                        result["missing"].append(
                            {
                                "lane": record["lane"],
                                "worktree": record["worktree"],
                                "branch": record["branch"],
                                "last_head": last_head,
                                "skipped_procedure": "delete" if record["commands"].get("delete") else None,
                            }
                        )
                    if retire_integrated and state.branch and not _lane_records.selection_state(record)["integrated"]:
                        proof = lane_retirement.prove(record, repo)
                        result.setdefault("retirement_inputs", []).append(
                            {
                                "record_path": str(path),
                                "branch": record["branch"],
                                "worktree": record["worktree"],
                                "selection": _lane_records.selection_state(record),
                                **proof,
                            }
                        )
                    records.append((path, record))
            except _lane_records.record_errors() as error:
                result["retained"].append(retained_resource(path, error))
        result_index = directory / "cleanup-result.json"
        result_path = managed_temp.create_managed_temp("lane-cleanup") / "cleanup-result.json"
        result["result_path"] = str(result_path)
        result["pending"] = [record["lane"] for _path, record in records]
        # 保存先を確保して全登録の判定を残してから削除する。保存失敗では資源を保持する。
        _lane_records.save(result_path, result)
        _lane_records.save(result_index, {"session_id": session_id, "result_path": str(result_path)})
        for path, record in records:
            try:
                repo = _lane_records.cleanup_repository(record)
                state = _lane_records.resource_state(record, lookup=repo)
                if (
                    not state.absent
                    and repo != pathlib.Path(record["repo"])
                    and any(entry["lane"] == record["lane"] for entry in result["missing"])
                ):
                    raise ValueError("回収直前にレーンの実体が見つかった。同じ回収操作を再実行する")
                data = _eligibility(record, repo, state, wait_release=wait_release, retire_integrated=retire_integrated)
                if reason := data.reason:
                    raise ValueError(reason)
                if _cleanup_state(record, repo) != state:
                    raise ValueError("回収直前にレーン資源が変わった。同じ回収操作を再実行する")
                if not record["teardown_done"] and state.worktree_path:
                    _lane_records.procedure(record, "delete")
                    record["teardown_done"] = True
                    _lane_records.save(path, record)
                    if record["commands"].get("delete"):
                        state = _cleanup_state(record, repo)
                        data = _eligibility(record, repo, state, wait_release=wait_release, retire_integrated=retire_integrated)
                        if reason := data.reason:
                            raise ValueError(reason)
                if _cleanup_state(record, repo) != state:
                    raise ValueError("回収直前にレーン資源が変わった。同じ回収操作を再実行する")
                if (
                    state.worktree_registered
                    and record.get("project_hook")
                    and state.worktree_path
                    and worktree_hooks.configured(repo, "WorktreeRemove")
                ):
                    worktree_hooks.remove(
                        repo,
                        pathlib.Path(record["worktree"]),
                        session_id,
                        record["procedure_timeout"],
                        diagnostics_directory=_lane_records.hook_diagnostics(record, "WorktreeRemove"),
                    )
                    remaining = _lane_records.resource_state(record, lookup=repo)
                    if remaining.worktree_path or remaining.worktree_registered:
                        raise ValueError("WorktreeRemove hookの後にworktreeが残っている。hookを直して同じ回収操作を再実行する")
                elif state.worktree_registered:
                    if state.worktree_path:
                        _remove_registered_worktree(repo, pathlib.Path(record["worktree"]), data)
                    else:
                        _lane_records.git(repo, "worktree", "remove", "--force", record["worktree"])
                if _cleanup_state(record, repo).branch:
                    if repo != pathlib.Path(record["repo"]) and record["base_branch"] not in _lane_records.branches(repo):
                        raise ValueError("登録の統合先branchを確認できない")
                    if retire_integrated and not _lane_records.selection_state(record)["integrated"]:
                        lane_retirement.prove(record, repo)
                    else:
                        _lane_records.branch_is_integrated(record, repo)
                    _lane_records.git(repo, "branch", "-D", record["branch"])
                if record["managed_temp"]:
                    managed_temp.cleanup_managed_temp(pathlib.Path(record["managed_temp"]))
                integration_directory = _lane_records.integration_directory(record)
                if integration_directory.exists():
                    # 統合の対応表と検証記録は証拠として回収結果と同じ期限付き領域へ移し、状態ディレクトリから外す。
                    moved = result_path.parent / integration_directory.name
                    shutil.move(integration_directory, moved)
                    result.setdefault("integration_materials", {})[record["lane"]] = str(moved)
                path.unlink()
                result["removed"].append(record["lane"])
            except (OSError, ValueError, KeyError, subprocess.SubprocessError, managed_temp.ManagedTempError) as error:
                result["retained"].append(retained_resource(path, error))
                result["missing"] = [entry for entry in result["missing"] if entry["lane"] != record["lane"]]
            result["pending"].remove(record["lane"])
            _lane_records.save(result_path, result)
        for retained in result["retained"]:
            retained.setdefault(
                "next_action", "理由を解消し、所有登録の入力で作成を再開するか同じlane deleteで残る回収を実行する"
            )
        _lane_records.save(result_path, result)
    return result


_BRANCH_CONFIG_REASON = (
    "branch固有の設定があるため回収しない。"
    "`git config --show-origin --name-only --list`で設定元を確かめ、回収してよいか手動で判断する"
)


def _has_branch_config(repo: pathlib.Path, branch: str) -> bool:
    section = f"branch.{branch}".casefold()
    keys = _lane_records.git(repo, "config", "--includes", "--name-only", "--null", "--list")
    return any(key.rpartition(".")[0].casefold() == section for key in keys.split("\0"))


def repository_at(cwd: pathlib.Path) -> pathlib.Path | None:
    if not any(os.path.lexists(path / ".git") for path in (cwd, *cwd.parents)):
        return None
    return pathlib.Path(_lane_records.git(cwd, "rev-parse", "--show-toplevel")).resolve()


def _orphan_cleanup_input(
    repo: pathlib.Path, base: str, candidate: dict[str, str | None], *, read_only: bool
) -> tuple[pathlib.Path | None, str, str, dict[str, str]]:
    path, branch = candidate["worktree"], candidate["branch"]
    worktree = pathlib.Path(path) if path else None
    if worktree is not None:
        trees = _lane_records.worktrees(repo)
        if trees.get(str(worktree)) != (branch or ""):
            raise ValueError("worktreeの登録が回収候補と異なる")
        if _lane_records.common(worktree) != _lane_records.common(repo):
            raise ValueError("worktreeのGit共通ディレクトリが異なる")
        if activity := _lane_activity.worktree_activity(worktree, wait_release=False, read_only=read_only):
            raise ValueError(activity)
        if reason := _worktree_data(worktree, trees, read_only=read_only).reason:
            raise ValueError(reason)
    ref = f"refs/heads/{branch}" if branch else "HEAD"
    if branch and (_has_branch_config(repo, branch) or (worktree is not None and _has_branch_config(worktree, branch))):
        raise ValueError(_BRANCH_CONFIG_REASON)
    head = _lane_records.git(worktree or repo, "rev-parse", "--verify", ref)
    if worktree is not None and head != _lane_records.git(worktree, "rev-parse", "--verify", "HEAD"):
        raise ValueError("worktreeのHEADがbranchの先端と異なる")
    if ref == base:
        raise ValueError("統合先branchは回収しない")
    base_head = _lane_records.git(repo, "rev-parse", "--verify", base)
    return worktree, ref, head, lane_retirement.prove_heads(repo, head, base_head)


def _require_orphan_branch_idle(repo: pathlib.Path, branch: str, ref: str) -> None:
    if branch in lane_retirement.upstream_branches(repo):
        raise ValueError("upstreamを設定したbranchを回収しない")
    if branch in _lane_records.worktrees(repo).values():
        raise ValueError("branchがworktreeで使用中")
    if ref in lane_retirement.operation_branches(repo):
        raise ValueError("branchが中断中のGit操作で使用中")
    if ref in lane_retirement.symbolic_branches(repo):
        raise ValueError("シンボリックrefを回収しない")


def _worktree_age(path: str | None, now: float) -> int | None:
    if path is None:
        return None
    worktree = pathlib.Path(path)
    try:
        stat = (worktree / ".git").stat()
    except FileNotFoundError, NotADirectoryError:
        return None
    # 作成時刻が無い場合はGit登録時に作る.gitファイルを使い、内容編集で古さが変わるworktree本体を使わない。pyfltr: allow-comment
    return int(max(0, now - getattr(stat, "st_birthtime", stat.st_mtime)))


_GIT_OPERATIONS = ("rebase-apply", "rebase-merge", "BISECT_START", "sequencer", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD")


@dataclasses.dataclass(frozen=True)
class _ReadOnlyOrphanBatch:
    base: str
    common: str
    base_head: str
    config_sections: frozenset[str]
    local_config: bool
    parents: frozenset[pathlib.Path]
    activity: _lane_activity.ReadOnlyActivityInspection

    @classmethod
    def observe(cls, repo: pathlib.Path, base: str) -> _ReadOnlyOrphanBatch:
        keys = _lane_records.git(repo, "config", "--includes", "--name-only", "--null", "--list").casefold().split("\0")
        local_config = any(key.startswith("includeif.") or key == "extensions.worktreeconfig" for key in keys)
        activity = _lane_activity.observe_read_only_activity(git_worktrees.list_worktrees(repo, timeout=_lane_records.TIMEOUT))
        return cls(
            base,
            _lane_records.common(repo),
            _lane_records.git(repo, "rev-parse", "--verify", base),
            frozenset(key.rpartition(".")[0] for key in keys),
            local_config,
            frozenset(parent for path in activity.owners for parent in path.parents),
            activity,
        )

    def worktree_head(self, worktree: pathlib.Path, branch: str | None) -> str:
        registered = self.activity.owners.get(worktree)
        if registered is None or registered.branch != branch:
            raise ValueError("worktreeの登録が回収候補と異なる")
        reply = (worktree / ".git").read_text(encoding="utf-8", errors="surrogateescape").rstrip("\n")
        if not reply.startswith("gitdir: "):
            raise _UseSingleWorktreeInspection
        gitdir = (worktree / reply.removeprefix("gitdir: ")).resolve()
        link = (gitdir / "commondir").read_text(encoding="utf-8", errors="surrogateescape").rstrip("\n")
        if (gitdir / link).resolve() != pathlib.Path(self.common).resolve():
            raise ValueError("worktreeのGit共通ディレクトリが異なる")
        if activity := _lane_activity.worktree_activity(worktree, wait_release=False, read_only=True, inspection=self.activity):
            raise ValueError(activity)
        status = _lane_records.git(
            worktree,
            "--no-optional-locks",
            "status",
            "--porcelain=v2",
            "--branch",
            "--ignored=matching",
            "--untracked-files=normal",
            "--ignore-submodules=none",
            "-z",
        ).split("\0")
        protected_paths = (str(path) for path in self.activity.owners) if worktree in self.parents else ()
        if reason := _worktree_data(worktree, protected_paths, read_only=True, gitdir=gitdir, status=status).reason:
            raise ValueError(reason)
        if branch and (
            f"branch.{branch}".casefold() in self.config_sections
            or (self.local_config and _has_branch_config(worktree, branch))
        ):
            raise ValueError(_BRANCH_CONFIG_REASON)
        current = next((entry.removeprefix("# branch.head ") for entry in status if entry.startswith("# branch.head ")), None)
        head = next((entry.removeprefix("# branch.oid ") for entry in status if entry.startswith("# branch.oid ")), None)
        if current != (branch or "(detached)") or head is None or head == "(initial)":
            raise _UseSingleWorktreeInspection
        if branch and f"refs/heads/{branch}" == self.base:
            raise ValueError("統合先branchは回収しない")
        return head


class _UseSingleWorktreeInspection(Exception):
    pass


def classify_orphans(
    repo: pathlib.Path, registered: list[dict[str, typing.Any]], *, caller: pathlib.Path, now: float | None = None
) -> list[dict[str, typing.Any]]:
    candidates = lane_retirement.orphan_candidates(repo, registered, caller=caller)
    if not candidates:
        return []
    base_branch = _lane_records.git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    observed_at = time.time() if now is None else now
    base = f"refs/heads/{base_branch}"
    inspection = None
    if base_branch != "HEAD" and any(candidate["worktree"] and not candidate["reason"] for candidate in candidates):
        try:
            inspection = _ReadOnlyOrphanBatch.observe(repo, base)
        except _lane_records.record_errors():
            inspection = None

    @functools.cache
    def absence_reason(head: str) -> str | None:
        assert inspection is not None
        try:
            lane_retirement.prove_heads(repo, head, inspection.base_head)
        except _lane_records.record_errors() as error:
            return str(error)
        return None

    def classify(candidate: dict[str, str | None]) -> dict[str, typing.Any]:
        reason = candidate["reason"]
        age = None
        try:
            age = _worktree_age(candidate["worktree"], observed_at)
            if not reason:
                if base_branch == "HEAD":
                    raise ValueError("統合先のbranchを確認できない")
                if inspection is not None and (path := candidate["worktree"]):
                    try:
                        head = inspection.worktree_head(pathlib.Path(path), candidate["branch"])
                    except _UseSingleWorktreeInspection, OSError:
                        pass
                    else:
                        reason = absence_reason(head)
                        return {**candidate, "reason": reason, "removable": not reason, "age_seconds": age}
                worktree, ref, _head, _proof = _orphan_cleanup_input(repo, base, candidate, read_only=True)
                if worktree is None and (branch := candidate["branch"]):
                    _require_orphan_branch_idle(repo, branch, ref)
        except _lane_records.record_errors() as error:
            reason = reason or str(error)
        return {**candidate, "reason": reason, "removable": not reason, "age_seconds": age}

    if inspection is None or len(candidates) < 4:
        return [classify(candidate) for candidate in candidates]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(classify, candidates))


def cleanup_orphans(repo: pathlib.Path, base: str, caller: pathlib.Path) -> dict[str, typing.Any]:
    result: dict[str, typing.Any] = {"removed": [], "retained": [], "user_confirmation": []}
    registered = _lane_records.list_resources()
    if registered["errors"]:
        result["retained"].extend(registered["errors"])
        return result
    candidates = lane_retirement.orphan_candidates(repo, registered["records"], caller=caller)
    for candidate in candidates:
        branch = candidate["branch"]
        reason = candidate["reason"]
        if reason:
            key = "user_confirmation" if candidate["origin"] == "unknown" else "retained"
            result[key].append(candidate)
            continue
        try:
            worktree, ref, head, proof = _orphan_cleanup_input(repo, base, candidate, read_only=False)
            if worktree is not None:
                _lane_records.git(repo, "worktree", "remove", str(worktree))
                result["removed"].append({**candidate, **proof, "resource": "worktree"})
            if branch:
                _require_orphan_branch_idle(repo, branch, ref)
                _lane_records.git(repo, "update-ref", "--no-deref", "-d", ref, head)
                result["removed"].append({**candidate, **proof, "resource": "branch"})
        except _lane_records.record_errors() as error:
            result["retained"].append({**candidate, "reason": str(error)})
    return result


def exit_orphan_target(session_id: str, explicit: pathlib.Path | None) -> tuple[pathlib.Path, str] | None:
    if explicit is not None:
        repo = explicit.resolve(strict=True)
        if repository_at(repo) != repo:
            raise ValueError("--repoには確認済みの統合先worktreeのルートを指定する")
        base = _lane_records.git(repo, "symbolic-ref", "HEAD")
        if not base.startswith("refs/heads/"):
            raise ValueError("--repoの統合先ブランチを確認できない")
    else:
        resources = _lane_records.list_resources(session_id)
        if resources["errors"]:
            raise ValueError(f"レーンの所有登録を確認できない: {resources['errors'][0]['record_path']}")
        records = [entry["record"] for entry in resources["records"]]
        if not records:
            return None
        if any(record["session_id"] != session_id for record in records):
            raise ValueError("レーンの所有sessionが異なる")
        targets = {(record["repo"], record["base_branch"], record["common_dir"]) for record in records}
        if len(targets) != 1:
            raise ValueError("同じ所有sessionの統合先が複数あり、1つに確定できない")
        [(path, branch, common)] = targets
        repo = pathlib.Path(path)
        if not repo.is_absolute() or _lane_records.common(repo) != common:
            raise ValueError("レーンの統合先が所有登録のGit共通ディレクトリと異なる")
        base = f"refs/heads/{branch}"
    _lane_records.git(repo, "rev-parse", "--verify", f"{base}^{{commit}}")
    return repo, base


def cleanup_exit_orphans(
    session_id: str, target: tuple[pathlib.Path, str], caller: pathlib.Path, cleanup: dict[str, typing.Any]
) -> None:
    repo, base = target
    with _lane_records.locked(session_id) as directory:
        saved_path = cleanup.get("result_path")
        if not saved_path:
            result_path = managed_temp.create_managed_temp("lane-cleanup") / "cleanup-result.json"
            cleanup["result_path"] = saved_path = str(result_path)
            _lane_records.save(result_path, cleanup)
            _lane_records.save(directory / "cleanup-result.json", {"session_id": session_id, "result_path": saved_path})
        cleanup["orphans"] = cleanup_orphans(repo, base, caller)
        _lane_records.save(pathlib.Path(saved_path), cleanup)


def recover_record(record: dict[str, typing.Any], path: pathlib.Path) -> None:
    if record.get("recovery") is None and (
        _lane_records.read_selection(record) is not None or record.get("selection") is not None
    ):
        raise ValueError("選定情報が残る登録は回復の対象外。統合と`atk lane delete`か、--reuse-recordによる再利用で扱う")
    repo = pathlib.Path(record["repo"])
    worktree = pathlib.Path(record["worktree"])
    if _lane_records.common(repo) != record["common_dir"]:
        raise ValueError("repoのGit共通ディレクトリが所有記録と異なる")
    trees = _lane_records.worktrees(repo)
    registered = str(worktree) in trees
    use_remove_hook = False
    data = _WorktreeData()
    if registered:
        if _protected_worktree(repo, worktree, record["common_dir"]):
            raise ValueError("主・呼出元・統合先のworktreeを回復で撤去しない")
        if trees[str(worktree)] != record["branch"]:
            raise ValueError("worktreeの登録が所有記録と異なる")
        if os.path.lexists(worktree):
            if worktree.is_symlink() or worktree.is_junction() or _lane_records.common(worktree) != record["common_dir"]:
                raise ValueError("worktreeのGit共通ディレクトリが所有記録と異なる")
            activity = _lane_activity.worktree_activity(worktree)
            if activity:
                raise ValueError(activity)
            use_remove_hook = bool(record.get("project_hook") and worktree_hooks.configured(repo, "WorktreeRemove"))
            data = _registered_worktree_data(record, worktree, trees, inspect_ignored=not use_remove_hook)
            if reason := data.reason:
                raise ValueError(reason)
    elif os.path.lexists(worktree):
        raise ValueError("登録の無いworktreeが残っている。内容とGit登録を確認する")
    if record["branch"] not in _lane_records.branches(repo):
        raise ValueError(f"元のbranchが無い: {record['branch']}。成果の所在を確認する")
    head = _lane_records.git(repo, "rev-parse", "--verify", f"refs/heads/{record['branch']}")
    recovery = record.setdefault("recovery", {"phase": "started", "branch": record["branch"], "head": head})
    if recovery["head"] != head:
        raise ValueError("回復の開始後に元branchのHEADが変わった。成果を確認して同じ操作を再実行する")
    _lane_records.save(path, record)
    if registered:
        if use_remove_hook:
            worktree_hooks.remove(
                repo,
                worktree,
                record["session_id"],
                record["procedure_timeout"],
                diagnostics_directory=_lane_records.hook_diagnostics(record, "WorktreeRemove"),
            )
            remaining = _lane_records.resource_state(record)
            if remaining.worktree_path or remaining.worktree_registered:
                raise ValueError("WorktreeRemove hookの後にworktreeが残っている。hookを直して同じ回復操作を再実行する")
        elif worktree.exists():
            _remove_registered_worktree(repo, worktree, data)
        else:
            _lane_records.git(repo, "worktree", "remove", "--force", str(worktree))
    recovery["phase"] = "done"
    _lane_records.save(path, record)


def recover(session_id: str, lanes: list[str] | None = None) -> dict[str, typing.Any]:
    for lane_id in lanes or []:
        if not _lane_records.LANE.fullmatch(lane_id):
            raise ValueError("レーンは割当識別子（lane-NNかlane-<先頭WIのID>）で指定する")
    directory = _lane_records.session_directory(session_id)
    if not directory.is_dir():
        raise ValueError(f"所有sessionの登録が無い: {session_id}。`atk lane delete --list`で所有sessionを確認する")
    result: dict[str, typing.Any] = {"session_id": session_id, "recovered": [], "removed": [], "retained": []}
    with _lane_records.locked(session_id):
        paths = sorted(directory.glob("lane-*.json"))
        if lanes:
            missing = sorted(set(lanes) - {path.stem for path in paths})
            if missing:
                raise ValueError(f"指定したレーンの登録が無い: {', '.join(missing)}")
            paths = [path for path in paths if path.stem in lanes]
        for path in paths:
            try:
                with _lane_records.lane_locked(path, blocking=False):
                    record = json.loads(path.read_text(encoding="utf-8"))
                    if record["session_id"] != session_id or path.stem != record["lane"]:
                        raise ValueError("登録の所有sessionまたはlaneが異なる")
                    if _lane_records.resource_state(record).absent:
                        path.unlink()
                        result["removed"].append(record["lane"])
                        continue
                    if not _lane_records.recovered(record):
                        recover_record(record, path)
                    result["recovered"].append({"record_path": str(path), "worktree": record["worktree"], **record["recovery"]})
            except _lane_records.record_errors() as error:
                result["retained"].append(retained_resource(path, error))
    return result
