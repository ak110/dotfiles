import dataclasses
import itertools
import os
import pathlib
import stat
import subprocess
from collections.abc import Iterable

from agent_toolkit._git import command as git_command

_SYMBOLIC_REF_PREFIX = "ref: "
_BRANCH_PREFIX = "refs/heads/"
_REFTABLE_HEAD_PLACEHOLDER = "refs/heads/.invalid"


class WorktreeListError(ValueError):
    pass


@dataclasses.dataclass(frozen=True)
class Worktree:
    path: pathlib.Path
    branch: str | None
    head_ref: str | None
    detached: bool
    bare: bool
    locked: bool
    prunable: bool


def first_unchecked_path(worktree: pathlib.Path, *, timeout: float) -> str | None:
    # git status は assume-unchanged や skip-worktree の編集を見落とす。 pyfltr: allow-comment(外部制約)
    index = git_command.run(
        ["ls-files", "-v", "-z"],
        worktree,
        capture_output=True,
        text=True,
        check=True,
        timeout=timeout,
        recover_stale_lock=False,
    ).stdout
    return next((entry[2:] for entry in index.split("\0") if entry and not entry.startswith("H ")), None)


def owning_worktree(path: pathlib.Path, entries: Iterable[Worktree]) -> Worktree | None:
    return owning_resolved_worktree(path, resolve_worktrees(entries))


def resolve_worktrees(entries: Iterable[Worktree]) -> dict[pathlib.Path, Worktree]:
    return {entry.path.resolve(): entry for entry in entries}


def owning_resolved_worktree(path: pathlib.Path, resolved: dict[pathlib.Path, Worktree]) -> Worktree | None:
    return owning_canonical_worktree(path.resolve(), resolved)


def owning_canonical_worktree(canonical: pathlib.Path, resolved: dict[pathlib.Path, Worktree]) -> Worktree | None:
    for candidate in itertools.chain((canonical,), canonical.parents):
        if (owner := resolved.get(candidate)) is not None:
            return owner
    return None


def _git(repo: pathlib.Path, args: list[str], timeout: float | None) -> str:
    try:
        result = git_command.run(args, repo, capture_output=True, text=True, check=False, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise WorktreeListError(f"git {args[0]}を実行できない: {error}") from error
    if result.returncode:
        raise WorktreeListError(f"git {args[0]}が終了{result.returncode}: {result.stderr.strip()}")
    return result.stdout


def _git_bytes(repo: pathlib.Path, args: list[str], timeout: float | None) -> bytes:
    try:
        result = git_command.run(args, repo, capture_output=True, text=False, check=False, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise WorktreeListError(f"git {args[0]} could not run: {error}") from error
    if result.returncode:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        raise WorktreeListError(f"git {args[0]} exited {result.returncode}: {stderr}")
    return result.stdout


def _read_text(path: pathlib.Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return None


def _strip_git_suffix(value: str) -> str:

    for suffix in ("/.git", "/."):
        if value.endswith(suffix):
            return value[: -len(suffix)]
    return value


def main_worktree_path(common_dir: str) -> pathlib.Path:
    r"""接尾辞の`/.git`はGit形式（区切り文字`/`）の文字列から除く。
    WindowsでPathへ変換してから文字列へ戻すと区切り文字が`\`になり、`/.git`と一致しなくなって`.git`が残るためである。
    pyfltr: allow-comment(外部制約)
    """
    return pathlib.Path(_strip_git_suffix(common_dir))


def _head(gitdir: pathlib.Path) -> tuple[str | None, bool]:
    content = _read_text(gitdir / "HEAD")
    if content is None:
        return None, False
    value = content.strip()
    if value.startswith(_SYMBOLIC_REF_PREFIX):
        return value.removeprefix(_SYMBOLIC_REF_PREFIX).strip(), False
    return None, bool(value)


def _entry(path: pathlib.Path, gitdir: pathlib.Path, *, bare: bool, locked: bool, prunable: bool) -> Worktree:
    head_ref, detached = (None, False) if bare else _head(gitdir)
    branch = head_ref.removeprefix(_BRANCH_PREFIX) if head_ref and head_ref.startswith(_BRANCH_PREFIX) else None
    return Worktree(path=path, branch=branch, head_ref=head_ref, detached=detached, bare=bare, locked=locked, prunable=prunable)


def _resolve_reftable_heads(entries: list[Worktree], repo: pathlib.Path, timeout: float | None) -> list[Worktree]:
    unresolved_paths = [entry.path.resolve() for entry in entries if entry.head_ref == _REFTABLE_HEAD_PLACEHOLDER]
    if not unresolved_paths:
        return entries
    unresolved = set(unresolved_paths)
    if len(unresolved) != len(unresolved_paths):
        raise WorktreeListError("Duplicate registered reftable worktree location")

    storage = _git(repo, ["config", "--local", "--default", "files", "extensions.refStorage"], timeout).strip()
    if storage != "reftable":
        raise WorktreeListError("Unexpected reftable HEAD placeholder")
    listing = _git_bytes(repo, ["worktree", "list", "--porcelain", "-z"], timeout)
    heads: dict[pathlib.Path, tuple[str | None, bool]] = {}
    for record in listing.rstrip(b"\0").split(b"\0\0"):
        location, *fields = record.split(b"\0")
        prefix, separator, filename = location.partition(b" ")
        if prefix != b"worktree" or not separator or not pathlib.Path(os.fsdecode(filename)).is_absolute():
            raise WorktreeListError("Invalid Git worktree location")
        path = pathlib.Path(os.fsdecode(filename)).resolve()
        if path not in unresolved:
            continue
        refs = [os.fsdecode(field.removeprefix(b"branch ")) for field in fields if field.startswith(b"branch ")]
        detached = fields.count(b"detached")
        if (
            path in heads
            or len(refs) + detached != 1
            or (refs and (not refs[0].startswith(_BRANCH_PREFIX) or refs[0] == _REFTABLE_HEAD_PLACEHOLDER))
        ):
            raise WorktreeListError(f"Invalid Git worktree HEAD: {path}")
        heads[path] = (refs[0] if refs else None, bool(detached))
    if heads.keys() != unresolved:
        raise WorktreeListError("Git worktree listing did not identify all registered reftable HEADs")

    result = []
    for entry in entries:
        if entry.head_ref == _REFTABLE_HEAD_PLACEHOLDER:
            ref, detached = heads[entry.path.resolve()]
            branch = ref.removeprefix(_BRANCH_PREFIX) if ref else None
            entry = dataclasses.replace(entry, branch=branch, head_ref=ref, detached=detached)
        result.append(entry)
    return result


def list_worktrees(repo: pathlib.Path, *, timeout: float | None = None, strict_locations: bool = False) -> list[Worktree]:
    common_value = os.fsdecode(
        _git_bytes(repo, ["rev-parse", "--path-format=absolute", "--git-common-dir"], timeout).removesuffix(b"\n")
    )
    common = pathlib.Path(common_value)
    bare = _git(repo, ["config", "--bool", "--default", "false", "core.bare"], timeout).strip() == "true"
    main_path = main_worktree_path(common_value)
    if not bare:
        configured = os.fsdecode(
            _git_bytes(repo, ["config", "--local", "--default", "", "core.worktree"], timeout).removesuffix(b"\n")
        )
        if configured:
            main_path = (common / configured).resolve()
    entries = [_entry(main_path, common, bare=bare, locked=False, prunable=False)]
    registry = common / "worktrees"
    try:
        if strict_locations:
            try:
                registry.lstat()
            except FileNotFoundError:
                identifiers = []
            else:
                identifiers = sorted(child for child in registry.iterdir() if stat.S_ISDIR(child.stat().st_mode))
        else:
            identifiers = sorted(child for child in registry.iterdir() if child.is_dir()) if registry.is_dir() else []
    except OSError as error:
        raise WorktreeListError(f"worktree登録を読めない: {registry}: {error}") from error
    for gitdir in identifiers:
        try:
            pointer = (gitdir / "gitdir").read_bytes()
            terminator = b"\r\n" if pointer.endswith((b"/.git\r\n", b"\\.git\r\n", b"/.\r\n")) else b"\n"
            location = os.fsdecode(pointer.removesuffix(terminator))
        except OSError as error:
            if strict_locations:
                raise WorktreeListError(f"worktreeの場所を読めない: {gitdir}: {error}") from error
            location = ""
        if not location:
            if strict_locations:
                raise WorktreeListError(f"worktreeの場所が空: {gitdir}")
            continue
        if strict_locations and not pathlib.Path(location).is_absolute():
            location = (gitdir / location).resolve().as_posix()
        locked = (gitdir / "locked").exists()

        prunable = not locked and not pathlib.Path(location).exists()
        entries.append(_entry(pathlib.Path(_strip_git_suffix(location)), gitdir, bare=False, locked=locked, prunable=prunable))
    return _resolve_reftable_heads(entries, repo, timeout)
