from __future__ import annotations

import os
import pathlib
import re
import shlex
import subprocess
from collections.abc import Iterator

import psutil

from agent_toolkit._atk.managed_temp import paths
from agent_toolkit._atk.managed_temp import trial_registry as registry
from agent_toolkit._atk.managed_temp.errors import ManagedTempError
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command, worktrees
from agent_toolkit._git.environment import REPOSITORY_NAMES

ARCHIVE_PREFIX = "refs/atk-trial-archive/"
RECOVERY_ERRORS = (ManagedTempError, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, psutil.Error)

_HARMLESS_KEYS = frozenset({"safe.directory", "grep.patterntype"})


class Retained(ValueError):
    pass


def _only_hooks_path(parameters: str | None) -> bool:
    if parameters is None:
        return True
    try:
        settings = shlex.split(parameters)
    except ValueError:
        return False
    return all(setting.partition("=")[0].lower() == "core.hookspath" and "=" in setting for setting in settings)


def git(
    repo: pathlib.Path,
    *args: str,
    index: pathlib.Path | None = None,
    allowed: tuple[int, ...] = (0,),
    stdin: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    count = os.environ.get("GIT_CONFIG_COUNT", "0")
    if (
        REPOSITORY_NAMES.intersection(os.environ)
        or not _only_hooks_path(os.environ.get("GIT_CONFIG_PARAMETERS"))
        or (
            not re.fullmatch(r"[0-9]{1,3}", count)
            or any(os.environ.get(f"GIT_CONFIG_KEY_{index}", "").lower() not in _HARMLESS_KEYS for index in range(int(count)))
        )
    ):
        raise ValueError(Check.MISTAKE.explain("Gitのリポジトリ選択を上書きする環境変数を解除してから再実行する"))
    result = command.run(
        ["--no-optional-locks", "-c", "core.longpaths=true", *args],
        repo,
        capture_output=True,
        input=stdin,
        recover_stale_lock=False,
        env=command.repository_environment(GIT_INDEX_FILE=str(index)) if index else None,
    )
    if result.returncode not in allowed:
        raise ValueError(f"git {args[0]}が終了{result.returncode}: {os.fsdecode(result.stderr).strip()}")
    return result


def line(repo: pathlib.Path, *args: str) -> str:
    return os.fsdecode(git(repo, *args).stdout).removesuffix("\n")


def common(repo: pathlib.Path) -> pathlib.Path:
    return pathlib.Path(line(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve(strict=True)


def ref_oid(repo: pathlib.Path, ref: str) -> str | None:
    raw = git(repo, "for-each-ref", "--format=%(refname)%00%(symref)%00%(objectname)", ref).stdout.splitlines()
    for line in raw:
        name, symref, value = line.split(b"\0")
        if name == ref.encode("ascii"):
            if symref:
                raise ValueError(Check.DATA.explain("専用refがシンボリックrefになっている"))
            return registry.oid(value.decode("ascii"))
    return None


def admin_directory(record: registry.Record) -> pathlib.Path:
    path = paths.contained_target(record.trial.path)
    marker = path / ".git"
    if not registry.regular(marker):
        raise ValueError(Check.DATA.explain("試行のGit参照が通常ファイルではない"))
    locations = line(path, "rev-parse", "--path-format=absolute", "--absolute-git-dir", "--git-common-dir").split("\n")
    if len(locations) == 2:
        admin, common_directory = (pathlib.Path(location).resolve(strict=True) for location in locations)
    else:
        admin = pathlib.Path(line(path, "rev-parse", "--absolute-git-dir")).resolve(strict=True)
        common_directory = common(path)
    if common_directory != record.common or admin.parent != record.common / "worktrees":
        raise ValueError(Check.DATA.explain("試行のGit共通ディレクトリまたは登録が一致しない"))
    reference = admin / "gitdir"
    if not registry.regular(reference):
        raise ValueError(Check.DATA.explain("試行の逆参照が通常ファイルではない"))
    backlink = pathlib.Path(reference.read_text(encoding="utf-8", errors="surrogateescape").rstrip("\n"))
    if not backlink.is_absolute():
        backlink = admin / backlink
    if backlink.resolve(strict=True) != marker.resolve(strict=True):
        raise ValueError(Check.DATA.explain("Git登録から試行への逆参照が一致しない"))
    return admin


def _integrated_branch_refs(repo: pathlib.Path) -> list[str]:
    refs: list[str] = []
    origin_head = git(repo, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD", allowed=(0, 1))
    if origin_head.returncode == 0:
        ref = origin_head.stdout.decode("utf-8", errors="surrogateescape").strip()
        if ref:
            refs.append(ref)
    remotes = git(repo, "for-each-ref", "--format=%(refname)", "refs/remotes/origin", allowed=(0, 1))
    if remotes.returncode == 0:
        for line in remotes.stdout.decode("utf-8", errors="surrogateescape").splitlines():
            if line and line != "refs/remotes/origin/HEAD" and line not in refs:
                refs.append(line)
    entries = worktrees.list_worktrees(repo, timeout=command.LOCAL_QUERY_TIMEOUT_SECONDS)
    if entries and not entries[0].bare and entries[0].head_ref:
        main_ref = entries[0].head_ref
        if main_ref.startswith("refs/heads/") and not main_ref.startswith(registry.REF_PREFIX) and main_ref not in refs:
            refs.append(main_ref)
    return refs


def is_integrated(repo: pathlib.Path, head: str) -> bool:
    for ref in _integrated_branch_refs(repo):
        if git(repo, "merge-base", "--is-ancestor", head, ref, allowed=(0, 1)).returncode == 0:
            return True
    return False


def _operates_on(admin: pathlib.Path, ref: str) -> bool:
    for name in ("rebase-merge/head-name", "rebase-apply/head-name", "BISECT_START"):
        entry = admin / name
        if not registry.exists(entry):
            continue
        if not registry.regular(entry):
            return True
        if entry.read_text(encoding="utf-8", errors="surrogateescape").strip() in (ref, ref.removeprefix("refs/heads/")):
            return True
    return False


def require_private_ref(
    repo: pathlib.Path, ref: str, *, own_admin: pathlib.Path | None = None, expected_oid: str | None = None
) -> None:
    administration = repo / "worktrees"
    admins = [repo, *administration.iterdir()] if registry.exists(administration) else [repo]
    for admin in admins[1:]:
        for name in ("HEAD", "gitdir"):
            entry = admin / name
            if not registry.regular(entry) or not entry.read_bytes().strip():
                raise ValueError(Check.DATA.explain("別のworktreeのGit登録が不明なため専用refを回収しない"))
    if any(_operates_on(admin, ref) for admin in admins if admin != own_admin):
        raise ValueError(Check.DATA.explain("別のworktreeで専用refを対象とするGit操作中のため専用refを回収しない"))
    references = git(repo, "for-each-ref", "--format=%(refname)%00%(symref)%00%(upstream)%00%(objectname)").stdout
    target = ref.encode("ascii")
    actual = None
    for line in references.splitlines():
        name, symref, upstream, oid = line.split(b"\0")
        if target in (symref, upstream):
            raise Retained(Check.DATA.explain("別のrefまたはupstreamが専用refを参照している"))
        if expected_oid is not None and name == target:
            if symref:
                raise ValueError(Check.DATA.explain("専用refがシンボリックrefになっている"))
            actual = registry.oid(oid.decode("ascii"))
    if expected_oid is not None and actual != expected_oid:
        raise ValueError(Check.DATA.explain("専用refが試行のHEADと一致しない"))
    branch = ref.removeprefix("refs/heads/")
    if git(repo, "config", "--get-regexp", rf"^branch\.{re.escape(branch)}\.", allowed=(0, 1)).returncode == 0:
        raise ValueError(Check.DATA.explain("専用refにブランチ設定があるため回収しない"))


def delete_ref(repo: pathlib.Path, ref: str, expected: str) -> None:
    actual = ref_oid(repo, ref)
    if actual is None:
        return
    if actual != expected:
        raise Retained(Check.DATA.explain("専用refが記録したOIDから変化した"))
    require_private_ref(repo, ref)
    uses = line(repo, "for-each-ref", "--format=%(refname) %(worktreepath)", ref)
    if any(line.startswith(ref + " ") and line != ref + " " for line in uses.splitlines()):
        raise ValueError(Check.DATA.explain("専用refが別のworktreeで使用中"))
    git(repo, "update-ref", "--no-deref", "-d", ref, expected)


def registered_head(repo: pathlib.Path, path: pathlib.Path) -> str:
    for block in line(repo, "worktree", "list", "--porcelain").split("\n\n"):
        fields = dict(line.partition(" ")[::2] for line in block.splitlines())
        if pathlib.Path(fields["worktree"]).resolve() == path.resolve():
            return registry.oid(fields["HEAD"])
    raise ValueError(Check.DATA.explain("試行のGit登録のHEADを確認できない"))


def registered_name(repo: pathlib.Path, path: pathlib.Path) -> str:
    for admin in (repo / "worktrees").iterdir():
        backlink = (admin / "gitdir").read_text(encoding="utf-8", errors="surrogateescape").rstrip("\n")
        if (admin / backlink).parent.resolve() == path.resolve():
            return admin.name
    raise ValueError(Check.DATA.explain("試行のGit登録を確認できない"))


def _lost(repo: pathlib.Path, head_ref: str, *selection: str, options: tuple[str, ...] = ()) -> tuple[str, ...]:
    # HEADの履歴は、refの保存形式によってはファイルに無いため、Gitに尋ねる。 pyfltr: allow-comment(外部制約)
    history = git(repo, *options, "rev-list", "--walk-reflogs", head_ref, "--").stdout
    return _uncovered(repo, history, *selection, options=options)


def _uncovered(repo: pathlib.Path, history: bytes, *selection: str, options: tuple[str, ...] = ()) -> tuple[str, ...]:
    raw = git(repo, *options, "rev-list", "--parents", "--stdin", *selection, stdin=history).stdout.decode("ascii")
    commits = [entry.split() for entry in raw.splitlines()]
    covered = {parent for _oid, *parents in commits for parent in parents}
    return tuple(sorted(registry.oid(oid) for oid, *_parents in commits if oid not in covered))


def detached_commits(record: registry.Record, name: str, head: str) -> tuple[str, ...]:
    own_archive = f"--exclude={ARCHIVE_PREFIX}{record.trial.id}"
    return _lost(record.common, f"worktrees/{name}/HEAD", "--not", own_archive, "--all", head, record.initial)


def unbranched_commits(common_directory: pathlib.Path, name: str) -> tuple[str, ...]:
    ref = f"worktrees/{name}/HEAD"
    exclude = ("--not", "--branches", "--remotes")
    if git(common_directory, "rev-parse", "--verify", "--quiet", ref, allowed=(0, 1)).returncode == 0:
        return _lost(common_directory, ref, ref, *exclude)

    # ブランチが消えると--walk-reflogsはHEADを辿れない。--reflogは共有refの履歴も含むため、
    # ファイル形式ではこの登録だけに絞る。 pyfltr: allow-comment(外部制約)
    git(common_directory, "symbolic-ref", ref)
    admin = common_directory / "worktrees" / name
    if line(common_directory, "rev-parse", "--show-ref-format") == "reftable":
        return _uncovered(admin, b"", "--single-worktree", "--reflog", *exclude, options=("--git-dir=.", "--work-tree=."))
    history = bytearray()
    log = admin / "logs" / "HEAD"
    if registry.exists(log):
        for entry in log.read_bytes().split(b"\n"):
            if entry:
                old, new, _message = entry.split(b" ", 2)
                for oid in (old, new):
                    if registry.oid(oid.decode("ascii")).strip("0"):
                        history.extend(oid + b"\n")
    return _uncovered(common_directory, bytes(history), *exclude)


def _fail_walk(error: OSError) -> None:
    raise error


def submodule_directories(admin: pathlib.Path) -> Iterator[pathlib.Path]:
    modules = admin / "modules"
    if registry.exists(modules):
        for parent, dirs, files in modules.walk(on_error=_fail_walk):
            if "HEAD" in files:
                dirs[:] = [name for name in dirs if name == "modules"]
                yield parent


def local_submodules(
    common_directory: pathlib.Path, initial_head: str, admin: pathlib.Path, repositories: dict[pathlib.Path, str]
) -> list[tuple[pathlib.Path, str, tuple[str, ...]]]:
    for directory in submodule_directories(admin):
        if directory not in repositories:
            name = directory.relative_to(admin / "modules").as_posix()
            initial = git(
                common_directory,
                "config",
                "--blob",
                initial_head + ":.gitmodules",
                "--get",
                f"submodule.{name}.path",
                allowed=(0, 1),
            )
            repositories[directory] = os.fsdecode(initial.stdout).removesuffix("\n") or name
    return [
        (directory, relative, lost)
        for directory, relative in repositories.items()
        if (lost := _submodule_commits(common_directory, initial_head, directory, relative))
    ]


def _submodule_commits(
    common_directory: pathlib.Path, initial_head: str, admin: pathlib.Path, relative: str
) -> tuple[str, ...]:
    # サブモジュールのブランチとstashは、worktreeの削除と一緒に消える。 pyfltr: allow-comment(外部制約)
    local = ("--exclude=refs/remotes/*", "--exclude=refs/tags/*", "--all")
    entry = (
        git(common_directory, "--literal-pathspecs", "ls-tree", "-z", initial_head, "--", relative)
        .stdout.split(b"\t")[0]
        .split()
    )
    initial = (entry[2].decode("ascii"),) if entry and entry[0] == b"160000" else ()
    return _lost(
        admin, "HEAD", *local, "--ignore-missing", "--not", "--remotes", *initial, options=("--git-dir=.", "--work-tree=.")
    )
