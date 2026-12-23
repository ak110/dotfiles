from __future__ import annotations

import base64
import codecs
import csv
import dataclasses
import hashlib
import json
import os
import pathlib
import re
import stat
import typing
from collections.abc import Iterable, Mapping

from agent_toolkit._atk import lane_activity as _lane_activity
from agent_toolkit._atk import lane_launch_cache, lane_prepare_outputs, lane_retirement
from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._atk.managed_temp import paths as temp_paths
from agent_toolkit._atk.managed_temp import permissions as temp_permissions
from agent_toolkit._common import plugin_manifest
from agent_toolkit._common.rejection import Check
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


_TEST_IMPACT_RECORDS = pathlib.Path(".testscope")
_IMPACT_RECORD_NAMES = re.compile(
    r"map\.json|lastfailed\.json|last-selection\.json|ai-cache\.json|shard-[A-Za-z0-9_]+\.json"
    r"|tmp/[A-Za-z0-9_]+/\d+/\d+-\d+\.json|pyfltr\.json|pyfltr\.lock|boundary(?:-[A-Za-z0-9_]+)?\.json|modes\.json"
)
"""`.testscope/`へtestscope・pyfltr・試験補助（_testing/impact_boundary.py）が書く名前。  pyfltr: allow-comment"""


def _raise(error: OSError) -> typing.Never:
    raise error


def _test_impact_records(path: pathlib.Path) -> bool:
    """試験の影響範囲の記録か。ツールが書く名前の通常ファイルだけから成るときに限る。  pyfltr: allow-comment

    testscopeは保存先をCACHEDIR.TAGで印さないため、書くファイルの名前で同定する。他の名前が1つでもあれば保持する。
    """
    for directory, folders, files in path.walk(on_error=_raise):
        if any((directory / name).is_junction() for name in folders):
            return False
        for name in files:
            file = directory / name
            relative = file.relative_to(path).as_posix()
            if file.is_symlink() or not file.is_file() or not _IMPACT_RECORD_NAMES.fullmatch(relative):
                return False
    return True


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

    pending = set(fingerprints)
    projected_dirs = {parent.as_posix() for name in pending for parent in pathlib.PurePosixPath(name).parents}
    for directory, folders, files in path.walk(on_error=_raise):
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


_HYPOTHESIS_SIGNATURE = (
    b"# This .gitignore file was automatically created by Hypothesis. Hypothesis gitignores\n"
    b"# .hypothesis by default, because we generally recommend that .hypothesis not be checked\n"
    b"# into version control.\n"
    b"#\n"
    b"# If you *would* like to check .hypothesis into version control, you should delete this\n"
    b"# file. Hypothesis will not re-create this .gitignore unless .hypothesis is deleted (and\n"
    b"# if it does, that's a bug - please report it!)\n"
    b"\n"
    b"*\n"
)
_HYPOTHESIS_SIGNATURE_CRLF = _HYPOTHESIS_SIGNATURE.replace(b"\n", b"\r\n")
_HYPOTHESIS_DIGEST = re.compile(r"[0-9a-f]{16}")
_UNICODE_VERSION = re.compile(r"[0-9]{1,3}(?:\.[0-9]{1,3}){2}")
_UNICODE_CODEC_CACHE = re.compile(r"codec-v2-([a-z0-9][a-z0-9_-]{0,63})\.json\.gz")
_HYPOTHESIS_SUBDIRS = frozenset({"examples", "constants", "unicode_data"})


def _hypothesis_unicode_file(path: pathlib.Path) -> bool:
    if path.name != "charmap.json.gz":
        match = _UNICODE_CODEC_CACHE.fullmatch(path.name)
        if match is None:
            return False
        try:
            if codecs.lookup(match[1]).name != match[1]:
                return False
        except LookupError:
            return False
    with path.open("rb") as source:
        return source.read(3) == b"\x1f\x8b\x08"


def _hypothesis_entry(path: pathlib.Path, relative: pathlib.Path, *, directory: bool) -> bool:
    parts = relative.parts
    if len(parts) == 1:
        return relative.name in _HYPOTHESIS_SUBDIRS if directory else relative.name == ".gitignore"
    if parts[0] == "examples":
        return _HYPOTHESIS_DIGEST.fullmatch(parts[1]) is not None and (
            len(parts) == 2 if directory else len(parts) == 3 and _HYPOTHESIS_DIGEST.fullmatch(parts[2]) is not None
        )
    if parts[0] == "constants":
        return not directory and len(parts) == 2 and _HYPOTHESIS_DIGEST.fullmatch(parts[1]) is not None
    if parts[0] != "unicode_data" or _UNICODE_VERSION.fullmatch(parts[1]) is None:
        return False
    return len(parts) == 2 if directory else len(parts) == 3 and _hypothesis_unicode_file(path)


_HYPOTHESIS_MAX_ENTRIES = 10_000
_HYPOTHESIS_FILE_BYTES = 16 * 1024 * 1024
_HYPOTHESIS_TREE_BYTES = 64 * 1024 * 1024
_HYPOTHESIS_MANIFEST_BYTES = 1024 * 1024


def _hypothesis_signature_matches(path: pathlib.Path) -> bool:
    metadata = path.lstat()
    if temp_paths.is_link(metadata) or not stat.S_ISREG(metadata.st_mode):
        return False
    with path.open("rb") as source:
        return source.read(len(_HYPOTHESIS_SIGNATURE_CRLF) + 1) in (_HYPOTHESIS_SIGNATURE, _HYPOTHESIS_SIGNATURE_CRLF)


def _hypothesis_manifest_object(pairs: list[tuple[str, typing.Any]]) -> dict[str, typing.Any]:
    decoded = dict(pairs)
    if len(decoded) != len(pairs):
        raise ValueError("生成記録に重複したキーがある")
    return decoded


def _reject_hypothesis_manifest_constant(_text: str) -> typing.NoReturn:
    raise ValueError("生成記録にJSONで表せない数値がある")


def _hypothesis_manifest(path: pathlib.Path) -> dict[str, str] | None:
    marker = path / PROJECTION_MANIFEST
    try:
        metadata = marker.lstat()
    except FileNotFoundError:
        return {}
    if temp_paths.is_link(metadata) or not stat.S_ISREG(metadata.st_mode) or metadata.st_size > _HYPOTHESIS_MANIFEST_BYTES:
        return None
    with marker.open("rb") as source:
        raw = source.read(metadata.st_size + 1)
    if len(raw) != metadata.st_size:
        return None
    try:
        decoded = json.loads(
            raw, object_pairs_hook=_hypothesis_manifest_object, parse_constant=_reject_hypothesis_manifest_constant
        )
    except UnicodeError, ValueError, RecursionError:
        return None
    if not isinstance(decoded, dict) or decoded.keys() != {"root", "files"} or decoded["root"] != path.name:
        return None
    files = decoded["files"]
    if not isinstance(files, dict) or not files or len(files) > _HYPOTHESIS_MAX_ENTRIES or PROJECTION_MANIFEST.name in files:
        return None
    if any(
        len(name) > 256
        or len(parts := name.split("/")) > 3
        or any(part in {"", ".", ".."} for part in parts)
        or not isinstance(value, str)
        or re.fullmatch(r"[a-f0-9]{64}", value) is None
        for name, value in files.items()
    ):
        return None
    return files


def _hypothesis_digest_matches(path: pathlib.Path, size: int, expected: str | None) -> bool:
    if expected is None:
        return False
    with path.open("rb") as source:
        raw = source.read(size + 1)
    return len(raw) == size and hashlib.sha256(raw).hexdigest() == expected


def _hypothesis_cache(path: pathlib.Path) -> bool:
    metadata = path.lstat()
    if (
        temp_paths.is_link(metadata)
        or not stat.S_ISDIR(metadata.st_mode)
        or not _hypothesis_signature_matches(path / ".gitignore")
    ):
        return False
    pending = _hypothesis_manifest(path)
    if pending is None:
        return False
    recorded = bool(pending)
    projected_dirs = {parent.as_posix() for name in pending for parent in pathlib.PurePosixPath(name).parents}
    folders = [path]
    count = total = 0
    while folders:
        folder = folders.pop()
        folder_info = folder.lstat()
        if temp_paths.is_link(folder_info) or not stat.S_ISDIR(folder_info.st_mode):
            return False
        with os.scandir(folder) as entries:
            for entry in entries:
                count += 1
                if count > _HYPOTHESIS_MAX_ENTRIES or entry.name.casefold() == ".git":
                    return False
                child = pathlib.Path(entry.path)
                info = entry.stat(follow_symlinks=False)
                directory = stat.S_ISDIR(info.st_mode)
                if temp_paths.is_link(info) or (not directory and not stat.S_ISREG(info.st_mode)):
                    return False
                if not directory:
                    total += info.st_size
                    if info.st_size > _HYPOTHESIS_FILE_BYTES or total > _HYPOTHESIS_TREE_BYTES:
                        return False
                key = child.relative_to(path)
                if recorded and key == PROJECTION_MANIFEST and not directory:
                    continue
                if not _hypothesis_entry(child, key, directory=directory):
                    return False
                if directory:
                    if recorded and key.as_posix() not in projected_dirs:
                        return False
                    folders.append(child)
                elif recorded and not _hypothesis_digest_matches(child, info.st_size, pending.pop(key.as_posix(), None)):
                    return False
    return not pending


def _registered_generated_directory(worktree: pathlib.Path, raw: str) -> bool:
    relative = pathlib.Path(raw)
    if not raw.endswith("/") or relative.is_absolute() or ".." in relative.parts:
        return False
    path = worktree / relative
    if relative == lane_launch_cache.RELATIVE_PATH:
        return not path.parent.is_symlink() and not path.parent.is_junction() and lane_launch_cache.recognized(path)
    if path.is_symlink() or path.is_junction() or not path.is_dir():
        return False
    if relative == _TEST_IMPACT_RECORDS:
        return _test_impact_records(path)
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
        metadata = plugin_manifest.read(path, relative=pathlib.PurePath("plugin.json"))
        recognized = metadata.get("name") == path.name.removesuffix("-agy")
    else:
        return False
    if not recognized:
        return False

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
    for directory, folders, files in path.walk(on_error=_raise):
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


CHECKED_OUT_REASON = "レーンのbranchが登録外のworktreeでcheckoutされている"


@dataclasses.dataclass
class WorktreeData:
    """回収の可否。reasonsは資源の構造や利用による保持、contentsは作業ツリーの中身による保持を持つ。  pyfltr: allow-comment"""

    reasons: list[str] = dataclasses.field(default_factory=list)
    contents: list[str] = dataclasses.field(default_factory=list)
    generated_untracked: bool = False
    prepare_inventory: lane_prepare_outputs.Inventory = dataclasses.field(default_factory=dict)
    force: bool = False
    early_head: str | None = None
    switched: dict[str, str | None] | None = None
    detached: bool = False
    bypass_warnings: list[str] = dataclasses.field(default_factory=list)

    @property
    def reason(self) -> str | None:
        return "; ".join((*self.reasons, *self.contents)) or None

    def discard_contents(self) -> None:
        """成果の取込みか不要の明示が確定した資源の中身を、保持の理由から外して強制除去にする。  pyfltr: allow-comment"""
        self.contents.clear()
        self.force = True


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


def inspect_worktree(
    worktree: pathlib.Path,
    protected_paths: Iterable[str],
    *,
    record: dict[str, typing.Any] | None = None,
    inspect_ignored: bool = True,
    read_only: bool = False,
    gitdir: pathlib.Path | None = None,
    status: list[str] | None = None,
    recognize_hypothesis_cache: bool = False,
) -> WorktreeData:
    result = WorktreeData()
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
    operations = sorted(name for name in _lane_records.GIT_OPERATIONS if os.path.lexists(gitdir / name))
    if operations:
        result.contents.append(f"worktreeでGit操作が中断中: {', '.join(operations)}")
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
            raise ValueError(Check.DATA.explain("準備出力の所有記録を確認できない"))
        raw_roots = outputs.get("roots", record.get("commands", {}).get("prepare_outputs", []))
        if not isinstance(raw_roots, list) or not all(isinstance(raw, str) for raw in raw_roots):
            raise ValueError(Check.DATA.explain("準備出力の所有記録を確認できない"))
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
                if raw == ".hypothesis/" and recognize_hypothesis_cache:
                    if not _hypothesis_cache(worktree / relative):
                        ignored.add(raw)
                elif raw.endswith("/") and raw.removesuffix("/") in _HASH_ONLY_ROOTS:
                    blocker = _hashed_output_blocker(worktree, relative)
                    if blocker is not None:
                        ignored.add(blocker.as_posix())
                elif not _registered_generated_directory(worktree, raw):
                    ignored.add(raw)
            except _lane_records.record_errors() as error:
                result.contents.append(f"無視対象を確認できない: {raw}: {error}")
    if dirty:
        result.contents.append(f"未commitまたは未追跡の変更がある: {', '.join(sorted(dirty))}")
    if ignored:
        result.contents.append(f"Gitの無視対象または新たな変更がある: {', '.join(sorted(ignored))}")
    if blocked:
        result.contents.append(f"準備出力として確認できない: {', '.join(sorted(path.as_posix() for path in blocked))}")
    return result


def inspect_registered_worktree(
    record: dict[str, typing.Any], worktree: pathlib.Path, trees: dict[str, str], *, inspect_ignored: bool = True
) -> WorktreeData:
    listed = _lane_records.list_resources()
    if listed["errors"]:
        return WorktreeData(["所有登録を確認できないため回収しない"])
    protected_paths = {str(pathlib.Path(item["record"]["worktree"]).resolve()) for item in listed["records"]} | set(trees)
    return inspect_worktree(worktree, protected_paths, record=record, inspect_ignored=inspect_ignored)


def remove_registered_worktree(repo: pathlib.Path, worktree: pathlib.Path, data: WorktreeData) -> None:
    temp_permissions.prepare_tree(worktree)
    if data.force:
        # 中身を捨てると確定した作業ツリーは、退避を作らずにGitの強制除去で片付ける。  # pyfltr: allow-comment
        _lane_records.git(repo, "worktree", "remove", "--force", str(worktree))
        return
    if data.generated_untracked:
        # 未追跡の準備出力だけを取り除き、通常のgit worktree removeによるGit側の再判定を残す。  # pyfltr: allow-comment
        index = _lane_records.git(worktree, "ls-files", "--stage", "-z")
        if any(entry.startswith("160000 ") for entry in index.split("\0")):
            raise ValueError(Check.DATA.explain("submoduleを含むworktreeは準備出力が未追跡のままでは回収しない"))
        untracked = _lane_records.git(worktree, "ls-files", "--others", "--exclude-standard", "-z")
        paths = [pathlib.Path(raw) for raw in untracked.split("\0") if raw]
        lane_prepare_outputs.remove_untracked(worktree, paths, data.prepare_inventory)
    _lane_records.git(repo, "worktree", "remove", str(worktree))


def protected_worktree(repo: pathlib.Path, worktree: pathlib.Path) -> bool:
    path = worktree.resolve()
    return path == git_worktrees.list_worktrees(repo, timeout=_lane_records.TIMEOUT)[
        0
    ].path.resolve() or pathlib.Path.cwd().is_relative_to(path)


def _structure_reasons(worktree: pathlib.Path, trees: dict[str, str], listed: dict[str, typing.Any]) -> list[str]:
    """作業ツリーの中身を見ずに、別のworktreeの内包とGitのロックだけを確かめる。  pyfltr: allow-comment"""
    path = worktree.resolve()
    protected = {pathlib.Path(item["record"]["worktree"]).resolve() for item in listed["records"]} | {
        pathlib.Path(raw) for raw in trees
    }
    reasons = []
    nested = sorted(str(other) for other in protected if other != path and other.is_relative_to(path))
    if nested:
        reasons.append("別のworktreeを内包するため回収しない: " + ", ".join(nested))
    gitdir = pathlib.Path(_lane_records.git(worktree, "rev-parse", "--absolute-git-dir"))
    if os.path.lexists(gitdir / "locked"):
        reasons.append("ロック中のworktreeは回収しない")
    return reasons


def sharing_records(
    record: dict[str, typing.Any],
    record_path: pathlib.Path,
    listed: dict[str, typing.Any] | None = None,
    *,
    ignore_errors: bool = False,
) -> list[str]:
    """同じworktreeかbranchを指す他の登録のパスを返す。

    中断した登録はworktreeを持たないため、branchだけを比べる。 pyfltr: allow-comment
    """
    if listed is None:
        listed = _lane_records.list_resources()
    if listed["errors"] and not ignore_errors:
        raise ValueError(Check.DATA.explain("所有登録を確認できないため回収しない"))
    worktree = pathlib.Path(record["worktree"]).resolve()
    return [
        item["record_path"]
        for item in listed["records"]
        if pathlib.Path(item["record_path"]) != record_path
        and item["record"].get("common_dir") == record["common_dir"]
        and (
            (
                not _lane_records.recovered(record)
                and not _lane_records.recovered(item["record"])
                and pathlib.Path(item["record"].get("worktree", "")).resolve() == worktree
            )
            or item["record"].get("branch") == record["branch"]
        )
    ]


def eligibility(
    record: dict[str, typing.Any],
    repo: pathlib.Path,
    state: _lane_records.ResourceState,
    *,
    record_path: pathlib.Path,
    wait_release: bool,
    callers: frozenset[str],
    early: bool = False,
    discard: bool = False,
    force: bool = False,
    read_only: bool = False,
) -> WorktreeData:
    """登録済みレーンの回収の可否を返す。  pyfltr: allow-comment

    割当のWIが処理中（リースを持つprocessing）の間は保持し、不要の明示（discard）はリースを持つ会話だけが行える。
    稼働中の利用、主・統合先のworktree、upstreamのbranch、ロック、別のworktreeの内包は常に保持する。
    同じworktreeかbranchを別の登録が指すときは保持し、不要の明示では登録だけを外して資源には触れない。
    終了済みの委譲先だけが使った作業ツリーに残るCLIは、止めてから利用を判定する。
    branchのcommitは、統合先から辿れるか、引き渡しの記録の先端と一致するときだけ回収する（`lane_retirement.prove`）。
    引き渡しを終えた割当と、返却の後に別の場所が着手したWIは、その処理中を保持の理由にしない。
    早期回収では最終化済みの割当も中身を検査し、外部の削除手順と強制除去を使わない。
    通常の回収では割当の全WIの処置（選定の統合状態か統合の記録）を確かめた登録だけを、作業ツリーの中身に依らず強制除去にする。
    最終化後に今の採否か返却の後に着手し直していないことで処置を確かめた登録は回収するが、未commit・未追跡の変更があれば保持する。
    処置を確かめられない割当は、Gitの状態（部分統合、最終化の未完了、branchの切替、開始HEADのまま）に依らず、
    準備を終えていれば保持する。担当がリースを取る前の再開と回収の競合で作業を失わないためである。
    準備未完了の割当は、未commit・未追跡の変更がないときだけ回収し、除去は強制せずGitの検査に任せる。
    force=Trueのときは、主・呼出元・統合先worktree、共有・upstream付きbranch、他会話のリース中（foreign_leases）などの
    硬い制約を維持したまま、うっかり対策や誤検出（稼働プロセス・未処置WI・作業ツリーbranch不一致）を警告にして通過させる。
    """
    data = WorktreeData()
    origin = pathlib.Path(record["repo"])
    worktree = pathlib.Path(record["worktree"])
    if early:
        if discard or force or not record.get("ready") or (record.get("integration") or {}).get("phase") != "finalized":
            return WorktreeData(["早期回収には最終化済みの割当を指定し、破棄や強制は指定しない"])
        if record.get("project_hook") or record["commands"].get("delete"):
            return WorktreeData(["外部の削除手順を持つ割当は公開の検収後に回収する"])
        if "early_removed_head" in record:
            if state.worktree_registered or not _lane_records.path_absent(worktree):
                return WorktreeData(["早期回収で除去した作業ツリーの場所に別の資源がある"])
            if state.branch and not record["early_removed_head"]:
                return WorktreeData(["早期回収で除去したbranchが再作成されている"])
        elif not (state.worktree_registered and state.worktree_path and state.branch):
            return WorktreeData(["早期回収する作業ツリーとbranchの登録を確認できない"])
    if state.absent and not early:
        return data
    handed_off = (
        not (early or discard)
        and state.branch
        and lane_retirement.handed_off(
            record, _lane_records.git(repo, "rev-parse", "--verify", f"refs/heads/{record['branch']}")
        )
    )
    if discard:
        if foreign := _lane_records.foreign_leases(record, callers):
            return WorktreeData([f"割当のWIは、別の会話が所有して処理中: {', '.join(foreign)}"])
    elif not handed_off and (busy := sorted(set(_lane_records.processing_wis(record)) - _lane_records.taken_elsewhere(record))):
        reason = (
            f"割当のWIが処理中: {', '.join(busy)}。採否を確定するか、所有が外れた後に回収する"
            "（担当を起動せずにやめる時は、`--discard`で自分が所有するWIをinboxへ戻して回収する）"
        )
        if (record.get("integration") or {}).get("phase") == "finalized":
            reason += (
                "。統合を終えて公開後の観測（延期adopt）だけを待つWIなら、観測担当を記録して割当から外してから回収する"
                "（選定原本が無ければ`atk lane delete --lane <割当識別子> --handoff-observation <WI>`、"
                "あれば`pick-wi-check --handoff-observation <WI> --output <選定原本>`）"
            )
        if force:
            if foreign := _lane_records.foreign_leases(record, callers):
                return WorktreeData([f"割当のWIは、別の会話が所有して処理中: {', '.join(foreign)}"])
            data.bypass_warnings.append(f"割当のWIが処理中（{', '.join(busy)}）だが--forceにより続行した")
        else:
            return WorktreeData([reason])
    listed = _lane_records.list_resources()
    if sharing := sharing_records(record, record_path, listed, ignore_errors=force):
        if not discard and not force:
            return WorktreeData(
                [
                    f"同じworktreeかbranchを別の登録が指す: {', '.join(sharing)}。"
                    "使い終えた方を`atk lane delete --lane <割当識別子> --repo <統合先worktree> --discard`で外す"
                ]
            )
        return WorktreeData(force=True, detached=True, bypass_warnings=list(data.bypass_warnings))
    if repo != origin and record["base_branch"] not in _lane_records.branches(repo):
        return WorktreeData(["登録の統合先branchを確認できない"])
    if state.worktree_path:
        try:
            activity = _lane_activity.worktree_activity(
                worktree,
                wait_release=wait_release,
                stop_released_delegates=not read_only,
                read_only=read_only,
            )
        except _lane_records.record_errors() as error:
            if force:
                activity = f"稼働判定でエラー（{error}）"
            else:
                raise
        if activity:
            if force:
                data.bypass_warnings.append(f"{activity}（--forceにより続行した）")
            else:
                return WorktreeData([activity])
    trees = _lane_records.worktrees(repo)
    if state.worktree_registered and (worktree in {origin, repo} or protected_worktree(repo, worktree)):
        return WorktreeData(["主・呼出元・統合先のworktreeを回収しない"])
    if state.branch and (
        record["branch"] in {"worktree-process-loop", record["base_branch"]}
        or record["branch"] in lane_retirement.upstream_branches(repo)
    ):
        return WorktreeData(["統合先またはupstreamを設定したbranchを回収しない"])
    if state.branch and any(
        branch == record["branch"] and (_lane_records.recovered(record) or path != str(worktree))
        for path, branch in trees.items()
    ):
        return WorktreeData([CHECKED_OUT_REASON])
    if state.worktree_registered:
        if state.worktree_path:
            if worktree.is_symlink() or worktree.is_junction() or _lane_records.common(worktree) != record["common_dir"]:
                return WorktreeData(["worktreeのGit共通ディレクトリが所有記録と異なる"])
            use_delete_procedure = bool(record["commands"].get("delete") and not record["teardown_done"])
            if repo != origin and (record.get("project_hook") or use_delete_procedure):
                procedure = "WorktreeRemove hookの確認" if record.get("project_hook") else "delete手順"
                return WorktreeData([f"{procedure}に必要な統合先worktreeがない: {origin}"])
            data.reasons.extend(_structure_reasons(worktree, trees, listed))
            checked_out = trees.get(str(worktree))
            if checked_out != record["branch"] and not discard:
                try:
                    head = _lane_records.git(worktree, "rev-parse", "--verify", "HEAD")
                    base_head = _lane_records.git(repo, "rev-parse", "--verify", f"refs/heads/{record['base_branch']}")
                    lane_retirement.prove_heads(repo, head, base_head)
                except _lane_records.record_errors() as error:
                    if force:
                        data.bypass_warnings.append(
                            f"作業ツリーのbranchが登録と異なり（{checked_out or 'detached'}）、{error}（--forceにより続行した）"
                        )
                    else:
                        data.reasons.append(f"作業ツリーのbranchが登録と異なり（{checked_out or 'detached'}）、{error}")
                else:
                    data.switched = {"branch": checked_out or None, "head": head}
    elif state.worktree_path:
        return WorktreeData(["登録の無いworktreeが残っている"])
    if discard:
        data.discard_contents()
        return data
    if state.branch:
        try:
            head = lane_retirement.prove(record, repo)["head"]
            if early:
                if record.get("early_removed_head", head) != head:
                    return WorktreeData(["早期回収の途中でbranchの先端が変わった"])
                data.early_head = head
        except _lane_records.record_errors() as error:
            data.reasons.insert(0, str(error))
            return data
    current = _lane_records.allocation(dict(record))
    remaining = set(current["lane_wis"]) - set(current["processed_wis"])
    if handed_off:
        if state.worktree_path:
            data.contents.extend(inspect_worktree(worktree, trees, inspect_ignored=False, read_only=True).contents)
        return data
    if not current["integrated"] and (record.get("integration") or {}).get("phase") == "finalized" and remaining:
        # 統合入力で採否を省いたWIを後から採否したか、成果を残さずに返した割当を処置済みに数える。  # pyfltr: allow-comment
        remaining -= _lane_records.settled_wis(record, remaining)
        if not remaining and not early:
            # 統合で取り込まない中身は返却や採否で不要と決まらないため、強制除去にしない。  # pyfltr: allow-comment
            if state.worktree_path:
                data.contents.extend(inspect_worktree(worktree, trees, inspect_ignored=False, read_only=True).contents)
            return data
    if early:
        if data.reason:
            return data
        if data.switched is not None:
            return WorktreeData(["早期回収には割当時のbranchが必要"])
        if remaining:
            return WorktreeData(["未処置の割当は早期回収しない"])
        if state.worktree_path:
            checked = inspect_worktree(worktree, trees, record=record, read_only=True, recognize_hypothesis_cache=True)
            checked.early_head = data.early_head
            return checked
        return data
    if current["integrated"]:
        data.discard_contents()
        return data
    if force:
        pending = sorted(remaining)
        data.bypass_warnings.append(
            f"割当のWIに未処置が残る（{', '.join(pending) or '処置の記録なし'}）が--forceにより続行した"
        )
        if state.worktree_path:
            data.contents.extend(inspect_worktree(worktree, trees, inspect_ignored=False, read_only=True).contents)
        return data
    if record.get("ready"):
        pending = sorted(remaining)
        data.reasons.append(
            f"割当のWIに未処置が残る（{', '.join(pending) or '処置の記録なし'}）。"
            "再開は同じ割当識別子で`atk lane create`、不要と確定したら"
            f"`atk lane delete --lane {record['lane']} --discard`で回収する"
        )
    elif state.worktree_path:
        data.contents.extend(inspect_worktree(worktree, trees, inspect_ignored=False, read_only=True).contents)
    return data
