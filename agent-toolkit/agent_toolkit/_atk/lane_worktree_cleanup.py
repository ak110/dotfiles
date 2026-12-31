from __future__ import annotations

import base64
import csv
import dataclasses
import hashlib
import json
import os
import pathlib
import re
import shlex
import typing
from collections.abc import Iterable, Mapping

import psutil

from agent_toolkit._atk import lane_claims, lane_launch_cache, lane_retirement, lane_stage, place, prepare_outputs
from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._atk import worktree_usage as _lane_activity
from agent_toolkit._atk.managed_temp import permissions as temp_permissions
from agent_toolkit._atk.managed_temp import removal
from agent_toolkit._atk.wi import frontmatter, lease
from agent_toolkit._atk.wi.constants import WI_STATE_PROCESSING
from agent_toolkit._common import plugin_manifest, registry_index
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import worktrees as git_worktrees
lazy from agent_toolkit._atk import trial_git

_CACHE_SIGNATURE = b"Signature: 8a477f597d28d172789f06886806bc55"


def _starts_with_regular_file(path: pathlib.Path, prefix: bytes) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    with path.open("rb") as handle:
        return handle.read(len(prefix)) == prefix


def _recorded_venv_files(root: pathlib.Path) -> dict[str, tuple[str, str]]:
    installed: dict[str, tuple[str, str]] = {}
    prefix = os.path.join(root, "")
    for site in (root / "Lib" / "site-packages", *root.glob("lib/python*/site-packages")):
        for record in site.glob("*.dist-info/RECORD"):
            if record.is_symlink() or not record.is_file() or not record.resolve().is_relative_to(root):
                continue
            with record.open(encoding="utf-8", newline="") as source:
                for row in csv.reader(source, strict=True):
                    if len(row) == 3:
                        target = os.path.normpath(os.path.join(site, row[0]))
                        if target.startswith(prefix):
                            installed[os.path.normcase(target.removeprefix(prefix))] = (row[1], row[2])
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


def _unrecorded_venv_file(relative: pathlib.Path) -> bool:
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


def _venv_unchanged(root: pathlib.Path) -> bool:
    installed = _recorded_venv_files(root)
    recorded: list[tuple[pathlib.Path, tuple[str, str]]] = []
    for directory, folders, files in os.walk(root, onerror=_raise):
        if ".git" in {name.casefold() for name in (*folders, *files)}:
            return False
        if any(os.path.isjunction(os.path.join(directory, name)) for name in folders):
            return False
        base = os.path.relpath(directory, root)
        # `os.walk`は、ディレクトリを指すリンクを、たどらずに`folders`へ入れる。 pyfltr: allow-comment(外部制約)
        for name in (*files, *(name for name in folders if os.path.islink(os.path.join(directory, name)))):
            relative = os.path.normpath(os.path.join(base, name))
            if (expected := installed.get(os.path.normcase(relative))) is not None:
                recorded.append((root / relative, expected))
            elif not _unrecorded_venv_file(pathlib.Path(relative)):
                return False
    link = root / "lib64"
    if os.path.lexists(link) and (not link.is_symlink() or link.resolve() != root / "lib"):
        return False
    return all(_record_matches(path, expected) for path, expected in recorded)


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


def _raise(error: OSError) -> typing.Never:
    raise error


def _test_impact_records(path: pathlib.Path) -> bool:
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
    if relative == pathlib.Path("node_modules"):
        return (path / ".modules.yaml").is_file() and (worktree / "pnpm-lock.yaml").is_file()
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

    if relative == pathlib.Path(".venv"):
        try:
            return _venv_unchanged(path)
        except csv.Error:
            return False
    is_cache = path.name in {".pytest_cache", ".ruff_cache"}
    fingerprints = None if is_cache else _projection_fingerprints(path)
    if not is_cache and fingerprints is None:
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
            if is_cache:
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


CHECKED_OUT_REASON = "レーンのブランチが登録外のworktreeでチェックアウトされている"


@dataclasses.dataclass
class WorktreeData:
    reasons: list[str] = dataclasses.field(default_factory=list)
    contents: list[str] = dataclasses.field(default_factory=list)
    force: bool = False
    submodules: bool = False
    switched: dict[str, str | None] | None = None
    detached: bool = False
    bypass_warnings: list[str] = dataclasses.field(default_factory=list)

    @property
    def reason(self) -> str | None:
        return "; ".join((*self.reasons, *self.contents)) or None

    def discard_contents(self) -> None:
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
    unchecked = git_worktrees.first_unchecked_path(worktree, timeout=_lane_records.TIMEOUT)
    if unchecked is not None:
        result.contents.append(f"Gitの索引の印により変更の有無を確認できない: {unchecked}")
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

    roots = prepare_outputs.recorded_roots(record) if record and inspect_ignored else []
    dirty = set()
    ignored = set()
    for code, raw in _status_paths(status):
        if code != "!":
            dirty.add(raw)
            continue
        relative = pathlib.Path(raw)
        if any(relative.is_relative_to(root) for root in roots):
            continue
        below = [root for root in roots if root.is_relative_to(relative)]
        if below:
            ignored.update(path.as_posix() for path in prepare_outputs.siblings(worktree, relative, below))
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
                result.contents.append(f"無視対象を確認できない: {raw}: {error}")
    if dirty:
        result.contents.append(f"未コミットまたは未追跡の変更がある: {', '.join(sorted(dirty))}")
    if ignored:
        result.contents.append(f"Gitの無視対象または新たな変更がある: {', '.join(sorted(ignored))}")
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
    if data.submodules:
        _remove_with_submodules(repo, worktree)
        return
    force = ("--force",) if data.force else ()
    _lane_records.git(repo, "worktree", "remove", *force, str(worktree))


def _aside(worktree: pathlib.Path) -> pathlib.Path:
    return worktree.with_name(f".{worktree.name}.removing")


def _require_closed(aside: pathlib.Path) -> None:
    # 移動前に開かれたファイルは移動後も書き込める。閉じた後の内容をGitで調べる。 pyfltr: allow-comment(判断の理由)
    username = psutil.Process().username()
    for process in psutil.process_iter(["username"]):
        if process.info["username"] != username:
            continue
        try:
            for opened in process.open_files():
                if pathlib.Path(opened.path).is_relative_to(aside):
                    raise ValueError(f"回収対象のファイルが使用中: pid={process.pid}: {opened.path}")
        except psutil.NoSuchProcess, psutil.AccessDenied:
            # 常駐プロセスの照会が制限された環境でも、ほかのプロセスを調べる。 pyfltr: allow-comment(外部制約)
            continue


def _remove_with_submodules(repo: pathlib.Path, worktree: pathlib.Path) -> None:
    # 元のパスへの保存と検査を切り離す。Gitの登録は元のパスのまま残す。 pyfltr: allow-comment(判断の理由)
    aside = _aside(worktree)
    worktree.rename(aside)
    try:
        _require_closed(aside)
        _require_clean_checkout(aside)
        admin = pathlib.Path(_lane_records.git(aside, "rev-parse", "--absolute-git-dir"))
        if reason := _unsaved_module(admin):
            raise ValueError(reason)
        if os.path.lexists(worktree):
            raise ValueError(f"回収中に作業ツリーが作り直された: {worktree}")
        _lane_records.git(repo, "worktree", "remove", str(worktree))
    except BaseException as error:
        if os.path.lexists(worktree):
            raise ValueError(f"元の場所に別の作業がある。退避先と中身を比べてから再実行する: {aside}") from error
        aside.rename(worktree)
        raise
    removal.remove_directory(aside)


def _require_clean_checkout(path: pathlib.Path) -> None:
    # 移動前を指す子のcore.worktreeを使わず、各作業ツリーを個別に検査する。 pyfltr: allow-comment(外部制約)
    def git(*args: str) -> str:
        return _lane_records.git(path, f"--work-tree={path}", "--no-optional-locks", *args)

    status = git("status", "--porcelain=v2", "-z", "--untracked-files=all", "--ignore-submodules=all")
    if any(_status_paths(status.split("\0"))) or git("diff", "--cached", "--name-only", "--ignore-submodules=none", "HEAD"):
        raise ValueError(f"回収直前に未保存の変更がある: {path}")
    for entry in git("ls-files", "-v", "--stage", "-z").split("\0"):
        if not entry:
            continue
        if not entry.startswith("H "):
            raise ValueError(f"Gitの索引の印により変更の有無を確認できない: {entry}")
        if entry.startswith("H 160000 "):
            metadata, name = entry.split("\t", 1)
            child = path / name
            if child.is_symlink() or child.is_junction():
                raise ValueError(f"サブモジュールがリンクに変わった: {child}")
            if child.is_dir() and not any(child.iterdir()):
                continue
            if not (child / ".git").is_file():
                raise ValueError(f"サブモジュールの作業ツリーを確認できない: {child}")
            if _lane_records.git(child, f"--work-tree={child}", "rev-parse", "HEAD") != metadata.split()[2]:
                raise ValueError(f"サブモジュールの先端が変わった: {child}")
            _require_clean_checkout(child)


def _unsaved_module(admin: pathlib.Path) -> str | None:
    modules = admin / "modules"
    if not os.path.lexists(modules):
        return None
    for directory, dirs, files in modules.walk(on_error=_raise):
        if "HEAD" not in files:
            continue
        dirs[:] = [name for name in dirs if name == "modules"]
        if os.path.lexists(directory / "worktrees"):
            return f"サブモジュールに別のworktreeの管理先がある: {directory}"
        lost = _lane_records.git(
            directory, "--git-dir=.", "--work-tree=.", "rev-list", "--all", "--reflog", "--not", "--remotes", "--max-count=1"
        )
        if lost:
            return f"サブモジュールの取得元にないコミットがある: {directory}: {lost}。保存してから再実行する"
    return None


def require_saved_commits(repo: pathlib.Path, record: dict[str, typing.Any]) -> None:
    common = pathlib.Path(record["common_dir"])
    name = trial_git.registered_name(common, pathlib.Path(record["worktree"]))
    if reason := _unsaved_module(common / "worktrees" / name):
        raise ActionableError(reason, next_action="サブモジュールの作業を保存してから再実行する")
    if lost := trial_git.unbranched_commits(common, name):
        kept = shlex.join(["git", "-C", str(repo), "branch", f"{record['branch']}-detached-{lost[0][:12]}", lost[0]])
        raise ActionableError(
            f"作業ツリーが消えたレーンのHEADかその履歴に、どのブランチにも含まれないコミットがある: {', '.join(lost)}",
            next_action=f"`{kept}`でコミットを残してから、同じ引数で再実行する。"
            f"作業ツリーは{record['branch']}の成果から作り直すため、要る変更は残したブランチから取り込む",
        )
    for directory, relative, commits in trial_git.local_submodules(
        common, record["initial_head"], common / "worktrees" / name, {}
    ):
        raise ActionableError(
            f"サブモジュール{relative}の取得元にないコミットがある: {', '.join(commits)}",
            next_action=f"管理ディレクトリ{directory}のコミットを取得元へ保存してから、同じ引数で再実行する",
        )


def protected_worktree(repo: pathlib.Path, worktree: pathlib.Path) -> bool:
    path = worktree.resolve()
    return path == git_worktrees.list_worktrees(repo, timeout=_lane_records.TIMEOUT)[
        0
    ].path.resolve() or pathlib.Path.cwd().is_relative_to(path)


def _structure_reasons(worktree: pathlib.Path, trees: dict[str, str], listed: dict[str, typing.Any]) -> list[str]:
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


def _has_submodules(worktree: pathlib.Path) -> bool:
    entries = _lane_records.git(worktree, "ls-files", "--stage", "-z").split("\0")
    return any(entry.startswith("160000 ") for entry in entries)


def _busy_wis(record: dict[str, typing.Any], *, handed_off: bool) -> list[str]:
    if not handed_off:
        return _lane_records.processing_wis(record)
    here = place.current()
    return sorted(
        path.name
        for path, _, text, state, _ in lane_stage.returned_entries(record)
        if path.name in record["wis"]
        and state == WI_STATE_PROCESSING
        and (holder := lease.holder_of((frontmatter.parse_frontmatter(text) or ({}, ""))[0]))
        and holder.place.same(here)
    )


def eligibility(
    record: dict[str, typing.Any],
    repo: pathlib.Path,
    state: _lane_records.ResourceState,
    *,
    record_path: pathlib.Path,
    callers: frozenset[str],
    discard: bool = False,
    force: bool = False,
    read_only: bool = False,
    results: registry_index.CollectedResults | None = None,
) -> WorktreeData:
    """登録済みレーンの回収の可否を返す。

    割当のWIが処理中（所有のあるprocessing）の間は保持し、不要の明示（discard）は所有する会話だけが行える。
    稼働中の利用、主・統合先のworktree、upstreamのブランチ、ロック、別のworktreeの内包は常に保持する。
    同じworktreeかブランチを別の登録が指すときは保持し、不要の明示では登録だけを外して資源には触れない。
    終了済みの委譲先だけが使った作業ツリーに残るCLIは、止めてから利用を判定する。
    ブランチのコミットは、統合先から辿れるか、引き渡しの記録の先端と一致するときだけ回収する（`lane_retirement.prove`）。
    ブランチで渡した割当は、列から戻って同じ場所で着手し直したWIの処理中だけ保持する。
    割当の全WIの処置は、取り込みの記録か、最終化後の今の採否か、返却の後に着手し直していないことで確かめる。
    処置を終えた割当も、未コミット・未追跡の変更か中断中のGit操作があれば保持する。取り込みで入らない中身は、採否では不要と決まらないためである。
    Gitの無視対象は保持の理由にしない。作業ツリーを除去するGitに検査をやり直させるため、除去の直前に増えた変更も失わない
    （処置済みでサブモジュールがある時は、別名へ移して親子の変更と子の履歴を調べる）。
    処置を確かめられない割当は、Gitの状態（部分取り込み、最終化の未完了、ブランチの切替、開始HEADのまま）に依らず、
    準備を終えていれば保持する。担当が所有を取る前の再開と回収の競合で作業を失わないためである。
    準備未完了の割当は、未コミット・未追跡の変更がないときだけ回収する。
    force=Trueのときは、主・呼出元・統合先worktree、共有・upstream付きブランチ、他会話の所有中（foreign_leases）などの
    取り返しのつかない害を防ぐチェックを維持したまま、うっかり対策や誤検出（稼働プロセス・未処置WI・作業ツリーのブランチの不一致）を警告にして通過させる。
    pyfltr: allow-comment(判断の理由)
    """
    data = WorktreeData()
    origin = pathlib.Path(record["repo"])
    worktree = pathlib.Path(record["worktree"])
    aside = _aside(worktree)
    if os.path.lexists(aside):
        action = (
            f"Gitの登録が残っています。元の場所に別の作業がないことを確認し、{worktree}へ戻してください"
            if state.worktree_registered
            else "Gitの登録は解除済みです。元の場所へ戻さず、退避先を別の場所へ移してください"
        )
        return WorktreeData(
            [f"回収の退避先が残っています: {aside}。中身を確認して保全してください。{action}。回収を再実行してください"]
        )
    if state.absent:
        return data
    handed_off = (
        not discard
        and state.branch
        and lane_retirement.handed_off(
            record, _lane_records.git(repo, "rev-parse", "--verify", f"refs/heads/{record['branch']}")
        )
    )
    active = {**record, "wis": sorted(lane_claims.active(record))}
    if discard:
        if foreign := _lane_records.foreign_leases(active, callers):
            return WorktreeData([f"割当のWIは、別の会話が所有して処理中: {', '.join(foreign)}"])
    elif busy := _busy_wis(active, handed_off=handed_off):
        reason = (
            f"割当のWIが処理中: {', '.join(busy)}。採否を確定するか、所有が外れた後に回収する"
            "（担当を起動せずにやめる時は、`--discard`で自分が所有するWIをinboxへ戻して回収する）"
        )
        if force:
            if foreign := _lane_records.foreign_leases(active, callers):
                return WorktreeData([f"割当のWIは、別の会話が所有して処理中: {', '.join(foreign)}"])
            data.bypass_warnings.append(f"割当のWIが処理中（{', '.join(busy)}）だが--forceにより続行した")
        else:
            return WorktreeData([reason])
    listed = _lane_records.list_resources()
    if sharing := sharing_records(record, record_path, listed, ignore_errors=force):
        if not discard and not force:
            return WorktreeData(
                [
                    f"同じworktreeかブランチを別の登録が指す: {', '.join(sharing)}。"
                    "使い終えた方を`atk lane delete --lane <割当識別子> --repo <統合先worktree> --discard`で外す"
                ]
            )
        return WorktreeData(force=True, detached=True, bypass_warnings=list(data.bypass_warnings))
    if repo != origin and record["base_branch"] not in _lane_records.branches(repo):
        return WorktreeData(["登録の統合先ブランチを確認できない"])
    if state.worktree_path:
        try:
            activity = _lane_activity.worktree_activity(
                worktree,
                wait_release=not read_only,
                stop_released_delegates=not read_only,
                read_only=read_only,
                results=results,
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
        return WorktreeData(["統合先またはupstreamを設定したブランチを回収しない"])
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
                procedure = "WorktreeRemoveフックの確認" if record.get("project_hook") else "delete手順"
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
                            f"作業ツリーのブランチが登録と異なり（{checked_out or 'detached'}）、"
                            f"{error}（--forceにより続行した）"
                        )
                    else:
                        data.reasons.append(f"作業ツリーのブランチが登録と異なり（{checked_out or 'detached'}）、{error}")
                else:
                    data.switched = {"branch": checked_out or None, "head": head}
        elif not discard:
            try:
                require_saved_commits(repo, record)
            except ActionableError as error:
                return WorktreeData([error.message])
    elif state.worktree_path:
        return WorktreeData(["登録の無いworktreeが残っている"])
    if discard:
        data.discard_contents()
        return data
    if state.branch:
        try:
            lane_retirement.prove(record, repo)
        except _lane_records.record_errors() as error:
            data.reasons.insert(0, str(error))
            return data
    remaining = set(_lane_records.allocation(dict(record))["remaining_wis"])
    stage = None if handed_off else lane_stage.stage(record)
    settled = handed_off or stage is lane_stage.Stage.INTEGRATED
    returned_with_handoff = (
        stage is lane_stage.Stage.WORKING and record.get("handoff") and remaining & _lane_records.returned_at(record).keys()
    )
    if not settled and remaining and (lane_stage.finalized(record) or returned_with_handoff):
        # 統合入力で採否を省いたWIを後から採否したか、成果を残さずに返した割当を処置済みとして扱う。
        # pyfltr: allow-comment(判断の理由)
        remaining -= _lane_records.settled_wis(record, remaining)
        settled = not remaining
    if not settled:
        pending = f"割当のWIに未処置が残る（{', '.join(sorted(remaining)) or '処置の記録なし'}）"
        if force:
            data.bypass_warnings.append(f"{pending}が--forceにより続行した")
        elif record.get("ready"):
            data.reasons.append(
                f"{pending}。再開は同じ割当識別子で`atk lane create`、不要と確定したら"
                f"`atk lane delete --lane {record['lane']} --discard`で回収する"
            )
            return data
    if state.worktree_path:
        checked = inspect_worktree(worktree, trees, inspect_ignored=False, read_only=read_only)
        data.reasons.extend(reason for reason in checked.reasons if reason not in data.reasons)
        data.contents.extend(checked.contents)
        if data.reason is None:
            admin = pathlib.Path(_lane_records.git(worktree, "rev-parse", "--absolute-git-dir"))
            if reason := _unsaved_module(admin):
                data.contents.append(reason)
                return data
            data.submodules = settled and (_has_submodules(worktree) or os.path.lexists(admin / "modules"))
    return data
