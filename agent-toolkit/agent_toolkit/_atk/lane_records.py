from __future__ import annotations

import argparse
import contextlib
import dataclasses
import hashlib
import json
import math
import os
import pathlib
import re
import shutil
import subprocess
import sys
import typing
from collections.abc import Generator, Mapping

lazy import psutil

from agent_toolkit._atk import config_repositories, config_settings, lane_prepare_outputs, managed_temp, outcome, run_command
from agent_toolkit._atk import place as _place
from agent_toolkit._atk.wi import lease as _lease
from agent_toolkit._common import atomic_file, delegated_session, file_lock, private_notes, state_paths, unused_locks
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command
from agent_toolkit._git import worktree_exclude
from agent_toolkit._git import worktrees as git_worktrees
from agent_toolkit._plan import selection

SESSION_ENV = "AGENT_TOOLKIT_LANE_SESSION_ID"

ID = re.compile(r"[A-Za-z0-9_-]+\Z")

LANE = selection.LANE_ID

LANE_SLOT = re.compile(r"lane-[0-9]{2}\Z")

TIMEOUT = 120

GIT_OPERATIONS = ("rebase-apply", "rebase-merge", "BISECT_START", "sequencer", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD")


def record_errors() -> tuple[type[BaseException], ...]:
    return (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
        psutil.Error,
        managed_temp.ManagedTempError,
    )


def current_session_id() -> str | None:
    for name in (SESSION_ENV, *delegated_session.CURRENT_CONVERSATION_ENVS):
        value = os.environ.get(name)
        if value and ID.fullmatch(value):
            return value
    return None


def hook_session() -> str:
    return current_session_id() or "atk-lane"


def caller_sessions(explicit: str | None = None) -> frozenset[str]:
    found = {*_lease.holder_sessions(os.environ), *(value for value in (explicit, current_session_id()) if value)}
    return frozenset(found)


def lanes_root(state_root: pathlib.Path | None = None) -> pathlib.Path:
    return (state_paths.state_dir() if state_root is None else state_root) / "lanes"


def record_directory(common_dir: str, base_branch: str) -> pathlib.Path:
    return lanes_root() / hashlib.sha256(f"{common_dir}\0{base_branch}".encode()).hexdigest()[:16]


def find_records(lane: str, common_dir: str | None = None, base_branch: str | None = None) -> list[pathlib.Path]:
    root = lanes_root()
    found = []
    for directory in sorted(root.iterdir()) if root.is_dir() else []:
        path = directory / f"{lane}.json"
        if not path.is_file():
            continue
        if common_dir is not None:
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except OSError, UnicodeError, ValueError:
                continue
            if not isinstance(value, dict) or value.get("common_dir") != common_dir:
                continue
            if base_branch is not None and value.get("base_branch") != base_branch:
                continue
        found.append(path)
    return found


def find_lane(lane: str, repo: pathlib.Path | None) -> pathlib.Path:
    if not LANE.fullmatch(lane):
        raise ValueError(Check.MISTAKE.explain("レーンは割当識別子（lane-NNかlane-<先頭WIのID>）で指定する"))
    if repo is None:
        found = find_records(lane)
    else:
        found = find_records(lane, common(repo), git(repo, "symbolic-ref", "--short", "HEAD"))
    if len(found) == 1:
        return found[0]
    if not found:
        raise ValueError(
            Check.MISTAKE.explain(f"割当{lane}の登録が無い。`atk lane delete --list`で割当識別子と統合先を確認する")
        )
    candidates = []
    for path in found:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            candidates.append(f"{path}（repo {value.get('repo')}、統合先 {value.get('base_branch')}）")
        except OSError, UnicodeError, ValueError, AttributeError:
            candidates.append(f"{path}（読めない）")
    raise ValueError(
        Check.DATA.explain(
            f"割当{lane}の登録が{len(found)}件あり、対象を1つに決められないため何もしない: {'、'.join(candidates)}。"
            "統合先worktreeの絶対パスを`--repo`に加えて1件に限定する"
            "（同じ統合先に複数ある時は`--record <登録の絶対パス>`で指す）"
        )
    )


def registered_path(path: pathlib.Path) -> pathlib.Path:
    resolved = path.resolve()
    if not (resolved.parent.parent == lanes_root().resolve() and LANE.fullmatch(resolved.stem) and resolved.suffix == ".json"):
        raise ValueError(Check.MISTAKE.explain(f"--recordには`atk lane delete --list`のrecord_pathを指定する: {path}"))
    if not resolved.is_file():
        raise ValueError(Check.MISTAKE.explain(f"指定した登録が無い: {path}"))
    return resolved


def record_path(common_dir: str, base_branch: str, lane: str) -> pathlib.Path:
    found = find_records(lane, common_dir, base_branch)
    if len(found) > 1:
        raise ValueError(
            Check.DATA.explain(
                f"同じ割当{lane}の登録が複数ある: {', '.join(map(str, found))}。"
                f"`atk lane delete --lane {lane}`で使い終えた登録を回収してから再実行する"
            )
        )
    return found[0] if found else record_directory(common_dir, base_branch) / f"{lane}.json"


class LaneLock:
    def __init__(self) -> None:
        self.retired = False

    def retire(self) -> None:
        self.retired = True


def _same_file(stream: typing.IO[str], path: pathlib.Path) -> bool:
    try:
        return os.path.samestat(os.fstat(stream.fileno()), path.stat())
    except FileNotFoundError:
        return False


@contextlib.contextmanager
def lane_locked(record_path: pathlib.Path, *, blocking: bool = True) -> Generator[LaneLock]:
    """回収した登録のロックは消すため、取得後にパスと開いたファイルが同じ実体かを確かめ、違えば取り直す。
    pyfltr: allow-comment(判断の理由)
    """
    lock_path = record_path.with_suffix(".lock")
    while True:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            stream = lock_path.open("a+", encoding="utf-8")
        except FileNotFoundError:
            continue
        handle = LaneLock()
        with stream:
            try:
                file_lock.acquire_lock(stream, blocking=blocking)
            except OSError as error:
                if blocking:
                    raise
                raise ValueError(
                    Check.OWNER.explain(f"{record_path.stem}の統合が実行中。統合の終了後に同じ操作を再実行する")
                ) from error
            try:
                if not _same_file(stream, lock_path):
                    continue
                yield handle
                if handle.retired and os.name != "nt":
                    lock_path.unlink(missing_ok=True)
            finally:
                file_lock.release_lock(stream)
        if handle.retired:
            if os.name == "nt":
                with contextlib.suppress(OSError):
                    lock_path.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                lock_path.parent.rmdir()
        return


def retire_record(path: pathlib.Path, lock: LaneLock, *, receipt: pathlib.Path | None = None) -> None:
    if receipt is None:
        path.unlink(missing_ok=True)
    else:
        path.replace(receipt)
    ci_fix_marker(path).unlink(missing_ok=True)
    lock.retire()


def ci_fix_marker(record_path: pathlib.Path) -> pathlib.Path:
    """統合は登録を読み込んだまま保存し直すため、登録の外のファイルに置いて統合中の起動でも失わない。
    pyfltr: allow-comment(判断の理由)
    """
    return record_path.with_suffix(".ci-fix")


def mark_ci_fix(worktree: pathlib.Path) -> pathlib.Path | None:
    resolved = worktree.resolve()
    root = lanes_root()
    for record in sorted(root.glob("*/*.json")) if root.is_dir() else []:
        try:
            value = json.loads(record.read_text(encoding="utf-8"))
        except OSError, UnicodeError, ValueError:
            continue
        if not isinstance(value, dict) or recovered(value):
            continue
        if value.get("worktree") and pathlib.Path(value["worktree"]).resolve() == resolved:
            atomic_file.atomic_write(ci_fix_marker(record), "")
            return record
    return None


def sweep(state_root: pathlib.Path | None = None) -> None:
    root = lanes_root(state_root)
    for directory in sorted(root.iterdir()) if root.is_dir() else []:
        if not directory.is_dir() or directory.is_symlink():
            continue
        for item in sorted(directory.iterdir()):
            try:
                if item.name == "cleanup-result.json":
                    item.unlink()
                elif item.name == "operation.lock":
                    unused_locks.remove_if_unused(item, unused=lambda: True)
                elif item.suffix == ".ci-fix" and not item.with_suffix(".json").exists():
                    item.unlink()
                elif item.suffix == ".lock":
                    record = item.with_suffix(".json")
                    if not record.exists():
                        unused_locks.remove_if_unused(item, unused=lambda record=record: not record.exists())
                elif item.is_dir() and item.name.endswith("-integration"):
                    if not directory.joinpath(item.name.removesuffix("-integration") + ".json").exists():
                        shutil.rmtree(item)
                elif item.is_dir() and item.name == "reports":
                    for report in sorted(item.glob("lane-*.json")):
                        owner = _REPORT_LANE.match(report.name)
                        if owner is None or not directory.joinpath(f"{owner.group(0)}.json").exists():
                            report.unlink()
                    item.rmdir()
            except OSError:
                continue
        with contextlib.suppress(OSError):
            directory.rmdir()


_REPORT_LANE = re.compile(r"lane-(?:[0-9]{8}-[0-9]{6}-[0-9]{3}|[0-9]{2})(?=-[0-9])")


def target_locked(record: dict[str, typing.Any], branch: str) -> contextlib.AbstractContextManager[None]:
    return _keyed_locked(f"{record['common_dir']}\0{branch}")


def placement_locked(common_dir: str, scope: str | None) -> contextlib.AbstractContextManager[None]:
    return _keyed_locked(f"{common_dir}\0placement:{scope or ''}")


@contextlib.contextmanager
def _keyed_locked(name: str) -> Generator[None]:
    key = hashlib.sha256(name.encode()).hexdigest()[:32]
    directory = state_paths.state_dir() / "lane-targets"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / f"{key}.lock").open("a+", encoding="utf-8") as stream:
        file_lock.acquire_lock(stream)
        try:
            yield
        finally:
            file_lock.release_lock(stream)


def save(path: pathlib.Path, record: dict[str, typing.Any]) -> None:
    lane_prepare_outputs.compact(record)
    atomic_file.atomic_write(path, json.dumps(record, ensure_ascii=False) + "\n")


def git(repo: pathlib.Path, *argv: str) -> str:
    result = git_command.run(list(argv), repo, capture_output=True, text=True, check=False, timeout=TIMEOUT)
    if result.returncode:
        name = argv[2] if argv[0] == "-c" else argv[0]
        # `git merge`などは、失敗の理由を標準出力だけに書くことがある。 pyfltr: allow-comment(外部制約)
        raise ValueError(f"git {name}が終了{result.returncode}: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout.strip()


def common(repo: pathlib.Path) -> str:
    return git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")


def branches(repo: pathlib.Path) -> list[str]:
    return [
        ref.removeprefix("refs/heads/") for ref in git(repo, "for-each-ref", "--format=%(refname)", "refs/heads").splitlines()
    ]


def worktrees(repo: pathlib.Path) -> dict[str, str]:
    return {str(entry.path.resolve()): entry.branch or "" for entry in git_worktrees.list_worktrees(repo, timeout=TIMEOUT)}


@dataclasses.dataclass(frozen=True)
class ResourceState:
    worktree_path: bool
    worktree_registered: bool
    branch: bool

    @property
    def absent(self) -> bool:
        return not (self.worktree_path or self.worktree_registered or self.branch)


def validate_repository(record: dict[str, typing.Any], repo: pathlib.Path) -> None:
    if common(repo) != record["common_dir"]:
        raise ValueError(Check.DATA.explain("repoのGit共通ディレクトリが所有記録と異なる"))


def path_absent(path: pathlib.Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def require_worktree(record: dict[str, typing.Any]) -> pathlib.Path:
    worktree = pathlib.Path(record["worktree"])
    if path_absent(worktree):
        raise ActionableError(
            f"レーンの作業ツリーが無い: {worktree}",
            next_action="レーンを作った時と同じ引数で`atk lane create`を実行し、commit済みの成果から作業ツリーを作り直す。"
            f"その後に同じ引数で再実行する（割当識別子は{record['lane']}）",
        )
    return worktree


def repository_gone(record: dict[str, typing.Any]) -> bool:
    if not all(path_absent(pathlib.Path(record[key])) for key in ("repo", "common_dir", "worktree")):
        return False
    current = allocation(dict(record))
    return not current["remaining_wis"]


def cleanup_repository(record: dict[str, typing.Any]) -> pathlib.Path:
    repo = pathlib.Path(record["repo"])
    if path_absent(repo):
        anchor = pathlib.Path(record["common_dir"])
        try:
            validate_repository(record, anchor)
            candidates = git_worktrees.list_worktrees(anchor, timeout=TIMEOUT, strict_locations=True)
            worktree = pathlib.Path(record["worktree"])
            for candidate in sorted(candidates, key=lambda item: item.path == worktree):
                if candidate.bare or not candidate.path.is_dir():
                    continue
                lookup = candidate.path.resolve()
                if (
                    common(lookup) == record["common_dir"]
                    and pathlib.Path(git(lookup, "rev-parse", "--show-toplevel")) == lookup
                ):
                    return lookup
        except (OSError, ValueError) as error:
            raise ValueError(f"統合先 {repo} がなく、同じリポジトリを照会できない: {error}") from error
        raise ValueError(f"統合先 {repo} がなく、同じリポジトリを照会できる作業ツリーがない")
    validate_repository(record, repo)
    return repo


def resource_state(record: dict[str, typing.Any], *, lookup: pathlib.Path | None = None) -> ResourceState:
    origin = pathlib.Path(record["repo"])
    repo = origin if lookup is None else lookup
    validate_repository(record, repo)
    if recovered(record):
        return ResourceState(False, False, record["branch"] in branches(repo))
    worktree = pathlib.Path(record["worktree"])
    if repo == origin:
        registered = str(worktree) in worktrees(repo)
        exists = os.path.lexists(worktree)
    else:
        trees = git_worktrees.list_worktrees(repo, timeout=TIMEOUT, strict_locations=True)
        registered = any(entry.path.resolve() == worktree for entry in trees)
        exists = not path_absent(worktree)
    return ResourceState(exists, registered, record["branch"] in branches(repo))


def is_ancestor(tree: pathlib.Path, ancestor: str, descendant: str) -> bool:
    result = git_command.run(
        ["merge-base", "--is-ancestor", ancestor, descendant],
        tree,
        capture_output=True,
        text=True,
        check=False,
        timeout=TIMEOUT,
    )
    if result.returncode in {0, 1}:
        return result.returncode == 0
    raise ValueError(
        f"{ancestor}と{descendant}の祖先判定（git merge-base --is-ancestor）が終了{result.returncode}で失敗した:"
        f" {result.stderr.strip() or '診断なし'}。両方のOIDが{tree}にあるかを`git cat-file -e <OID>`で確かめる"
    )


def main_worktree(repo: pathlib.Path) -> pathlib.Path:
    main = git_worktrees.list_worktrees(repo, timeout=TIMEOUT)[0]
    if main.bare:
        raise ValueError(Check.MISTAKE.explain("repoが主作業ツリーを持たない。--worktreeで作成先を指定する"))
    return main.path.resolve()


def exclude_placement(main: pathlib.Path) -> None:
    try:
        worktree_exclude.ensure_excluded(main)
    except worktree_exclude.ExcludeError as error:
        raise ValueError(f"固定作成先の除外を設定できない（{error}）。`git status`と`info/exclude`を確認する") from error


def resource_name(lane: str, scope: str | None = None) -> str:
    return f"process-wi-{lane}" if scope is None else f"process-wi-{scope}-{lane}"


def display_lane(record: dict[str, typing.Any]) -> str:
    return record.get("display_lane") or record["lane"]


def fixed_worktree(repo: pathlib.Path, lane: str, scope: str | None = None) -> pathlib.Path:

    return main_worktree(repo).joinpath(*worktree_exclude.WORKTREE_PARENT.parts, resource_name(lane, scope))


def branch_scope(repo: pathlib.Path, base_branch: str) -> str | None:
    try:
        settings = config_settings.repository_branch_settings()
        location = config_repositories.locate(repo) if settings else None
        registered = location is not None and location.repo_id in settings
    except OSError, UnicodeError, ValueError:
        registered = False
    return config_repositories.branch_slug(base_branch) if registered else None


def registered_branch(repo: pathlib.Path, branch: str) -> str:
    try:
        settings = config_settings.repository_branch_settings()
        location = config_repositories.locate(repo) if settings else None
        registered = settings.get(location.repo_id) if location is not None else None
        if registered is None or branch in registered.branches:
            return branch
        if git(repo, "config", "--get", f"branch.{branch}.remote") != "origin":
            return branch
        upstream = git(repo, "config", "--get", f"branch.{branch}.merge").removeprefix("refs/heads/")
    except OSError, UnicodeError, ValueError:
        return branch
    return upstream if upstream in registered.branches else branch


def lane_limit(repo: pathlib.Path, base_branch: str) -> int:
    """上限は全レーンで共有する枠なので、今回の割当ではなく対象の候補の総数から決める。
    pyfltr: allow-comment(判断の理由)
    """
    from agent_toolkit._atk.wi import listing  # noqa: PLC0415

    try:
        location = config_repositories.locate(repo)
    except ValueError:
        location = None
    if location is None:
        return 1
    target = config_settings.ConfiguredRepository(
        location.repo_id,
        location.worktree,
        location.common_dir,
        base_branch if branch_scope(repo, base_branch) is not None else None,
    )
    return listing.configured_repo_snapshot(private_notes.default_private_notes(), (target,))[0].lane_limit


SETTLED_TREATMENTS = frozenset({"adopt", "reject", "return", "done"})

FINALIZED_TREATMENTS = SETTLED_TREATMENTS - {"done"}


def allocation(record: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """処置を終えたWIは、着手し直した後に`atk lane create`で割り当て直すと扱いを外す（`lane_create._reopen`）。
    WIの状態だけでは、このレーンが着手し直したのか、別のレーンが引き取ったのかを区別できないためである。
    pyfltr: allow-comment(判断の理由)
    """
    legacy = record.pop("selection", None)
    processed = record.pop("processed_wis", [])
    if isinstance(legacy, dict) and "wis" not in record:
        record["wis"] = list(legacy.get("lane_wis", []))
        processed = [*processed, *legacy.get("processed_wis", [])]
    if processed:
        record["treatments"] = dict.fromkeys(processed, "done") | record.get("treatments", {})
    treatments = record.get("treatments", {})
    finalized = (record.get("integration") or {}).get("phase") == "finalized"
    wis = sorted(record.get("wis", []))
    remaining = [name for name in wis if treatments.get(name) not in SETTLED_TREATMENTS]
    return {"lane_wis": wis, "remaining_wis": remaining, "integrated": finalized and not remaining}


def drop_selection_file(record: dict[str, typing.Any]) -> None:
    if record.pop("selection_file", None) is not None:
        print(f"{outcome.INFO_PREFIX}{record['lane']}は選定原本で始めたレーンのため、登録の割当のWIで続ける", file=sys.stderr)


def foreign_leases(record: dict[str, typing.Any], callers: frozenset[str], *, local_only: bool = True) -> list[str]:
    return foreign_leases_for_wis(allocation(record)["lane_wis"], callers, local_only=local_only)


def foreign_leases_for_wis(wis: typing.Iterable[str], callers: frozenset[str], *, local_only: bool = True) -> list[str]:
    notes = private_notes.default_private_notes()
    leases = _lease.current_leases(notes, list(wis))
    return list(_foreign_leases(notes, leases, callers, local_only=local_only).values())


def foreign_holders(wis: typing.Iterable[str], callers: frozenset[str]) -> dict[str, str]:
    notes = private_notes.default_private_notes()
    return _foreign_leases(notes, _lease.current_leases(notes, list(wis)), callers, local_only=False)


def _foreign_leases(
    notes: pathlib.Path, leases: dict[str, _lease.Holder], callers: frozenset[str], *, local_only: bool = True
) -> dict[str, str]:
    here = _place.current()
    owned = {lease_id for session in callers for lease_id in _lease.held(session, notes).values()} if leases else set()
    return {
        name: f"{name}（会話{lease.session or '不明'}、場所{lease.place}）"
        for name, lease in sorted(leases.items())
        if lease.id not in owned
        and (
            (lease.place.same(here) and lease.session not in callers)
            if local_only
            else (not lease.place.same(here) or lease.session not in callers)
        )
        and not _lease.inherited(lease, callers)
    }


def delegate_sessions(wis: typing.Iterable[str]) -> list[str]:
    leases = _lease.current_leases(private_notes.default_private_notes(), list(wis))
    return sorted(
        {
            owner.session
            for owner in leases.values()
            if isinstance(owner, _lease.Owner) and owner.kind is _lease.Kind.DELEGATE and owner.session
        }
    )


def processing_wis(record: dict[str, typing.Any]) -> list[str]:
    return sorted(_lease.current_leases(private_notes.default_private_notes(), allocation(record)["lane_wis"]))


def lane_wi_ownership(
    record: dict[str, typing.Any], callers: frozenset[str]
) -> tuple[typing.Literal["owned", "unleased", "foreign"], list[str]]:
    notes = private_notes.default_private_notes()
    wis = list(allocation(record)["lane_wis"])
    leases = _lease.current_leases(notes, wis)
    if not leases:
        return "unleased", wis
    return ("foreign" if _foreign_leases(notes, leases, callers, local_only=True) else "owned"), wis


OBSERVATION_HANDOFF_KEY = "observation_handoff"


def handoff_observations(record_path: pathlib.Path, names: set[str]) -> list[str]:
    with lane_locked(record_path, blocking=False):
        record = json.loads(record_path.read_text(encoding="utf-8"))
        lane = record.get("lane")
        if (record.get("integration") or {}).get("phase") != "finalized":
            raise ValueError(Check.MISTAKE.explain(f"{lane}は統合を終えていない。公開後の観測は統合と最終化の後に引き取る"))
        wis = set(record.get("wis", []))
        if missing := sorted(names - wis):
            raise ValueError(Check.MISTAKE.explain(f"{lane}の割当に無いWI: {', '.join(missing)}"))
        record["wis"] = sorted(wis - names)
        record[OBSERVATION_HANDOFF_KEY] = sorted({*record.get(OBSERVATION_HANDOFF_KEY, []), *names})
        save(record_path, record)
    return sorted(names)


RETURNED_KEY = "returned_wis"
_SETTLED_STATES = frozenset({"adopted", "rejected"})


def record_returns(names: set[str], at: float) -> list[str]:
    recorded: list[str] = []
    for row in list_resources()["records"]:
        if not names & set(allocation(dict(row["record"]))["lane_wis"]):
            continue
        path = pathlib.Path(row["record_path"])
        with lane_locked(path, blocking=False):
            record = json.loads(path.read_text(encoding="utf-8"))
            returned = names & set(allocation(dict(record))["lane_wis"])
            if not returned:
                continue
            kept = [entry for entry in record.get(RETURNED_KEY, []) if entry.get("wi") not in returned]
            record[RETURNED_KEY] = [*kept, *({"wi": name, "at": at} for name in sorted(returned))]
            save(path, record)
        recorded.append(str(record.get("lane")))
    return recorded


def _returned_at(record: dict[str, typing.Any]) -> dict[str, float]:
    return {
        str(entry["wi"]): float(entry["at"])
        for entry in record.get(RETURNED_KEY, [])
        if isinstance(entry, dict) and isinstance(entry.get("wi"), str) and isinstance(entry.get("at"), (int, float))
    }


def taken_elsewhere(record: dict[str, typing.Any]) -> set[str]:
    returned = _returned_at(record)
    if not returned:
        return set()
    here = _place.current()
    leases = _lease.current_leases(private_notes.default_private_notes(), list(returned))
    return {name for name, lease in leases.items() if lease.place.host and not lease.place.same(here)}


def settled_wis(record: dict[str, typing.Any], names: set[str]) -> set[str]:
    notes = private_notes.default_private_notes()
    returned = _returned_at(record)
    settled = taken_elsewhere(record) & names
    inbox: list[pathlib.Path] = []
    for name in names:
        path = _lease.unique_dated_entry_path(notes, name)
        try:
            parsed = None if path is None else _lease.parse_frontmatter(path.read_text(encoding="utf-8"))
        except OSError:
            continue
        state = None if parsed is None else parsed[0].get("state")
        if state in _SETTLED_STATES:
            settled.add(name)
        elif state == "inbox" and name in returned and path is not None:
            inbox.append(path)
    starts = _lease.starts_since(notes, min(returned[path.name] for path in inbox)) if inbox else None
    if starts is not None:
        settled.update(path.name for path in inbox if starts.get(path.name, 0.0) <= returned[path.name])
    return settled


def require_writable(record: dict[str, typing.Any], callers: frozenset[str]) -> None:
    if foreign := foreign_leases(record, callers, local_only=True):
        raise ValueError(
            Check.OWNER.explain(
                f"割当{record['lane']}のWIは、別の会話が所有して処理中: {', '.join(foreign)}。"
                "そのWIを所有する会話から操作するか、"
                "その会話が終わるか`atk wi return-to-inbox`で返して所有が外れたことを`atk wi list`で確かめてから再実行する"
            )
        )


def require_integrable_leases(record: dict[str, typing.Any], callers: frozenset[str]) -> None:
    if foreign := foreign_leases(record, callers, local_only=False):
        raise ValueError(
            Check.OWNER.explain(
                f"割当{record['lane']}のWIは、別の会話が所有して処理中: {', '.join(foreign)}。"
                f"統合対象から外すには、`atk lane create --repo {record['repo']} --base-branch {record['base_branch']} "
                f"--lane {record['lane']} --wi <残るWI>`で割当を縮小してから再実行する"
                "（同一ホストの他の会話が所有するWIを外す場合は、作業ツリーに稼働がないことを確かめて`--force`を付ける）"
            )
        )


def recovered(record: dict[str, typing.Any]) -> bool:
    recovery = record.get("recovery")
    return isinstance(recovery, dict) and recovery.get("phase") == "done"


def integration_directory(record: dict[str, typing.Any]) -> pathlib.Path:
    return pathlib.Path(record["record_path"]).with_name(f"{record['lane']}-integration")


def persist_observed(record: dict[str, typing.Any], key: str, observed: dict[str, typing.Any]) -> dict[str, typing.Any]:
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", key) + "-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]
    directory = integration_directory(record) / name
    directory.mkdir(parents=True, exist_ok=True)
    persisted = dict(observed)
    persisted.pop("argv", None)
    for field in ("record_path", "stdout_path", "stderr_path"):
        source = observed.get(field)
        if isinstance(source, str) and pathlib.Path(source).is_file():
            destination = directory / pathlib.Path(source).parent.name / pathlib.Path(source).name
            destination.parent.mkdir(parents=True, exist_ok=True)
            if pathlib.Path(source).resolve() != destination.resolve():
                shutil.copyfile(source, destination)
            persisted[field] = str(destination)
    if isinstance(persisted.get("record_path"), str):
        atomic_file.atomic_write(pathlib.Path(persisted["record_path"]), json.dumps(persisted, ensure_ascii=False) + "\n")
    return command_receipt(persisted)


def integration_receipt(state: dict[str, typing.Any]) -> dict[str, typing.Any]:
    return {
        key: state[key] for key in ("phase", "old_head", "new_head", "integrated_head", "finalization_values") if key in state
    } | {
        "results": {key: command_receipt(value) for key, value in state.get("results", {}).items() if isinstance(value, dict)},
    }


RECEIPT_MEASUREMENTS = ("timing", "argv_digest", "failed_tests", "running")


def command_receipt(observed: Mapping[str, object]) -> dict[str, typing.Any]:
    return {
        key: observed[key]
        for key in (
            "record_path",
            "stdout_path",
            "stderr_path",
            "child_exit_code",
            "wrapper_exit_code",
            "timed_out",
            "signal",
            "failure",
            "reused_from",
            "narrowed_from",
            "wi_transition",
            *RECEIPT_MEASUREMENTS,
        )
        if key in observed
    }


def commands(path: pathlib.Path | None) -> dict[str, list[str]]:
    if path is None:
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or set(value) - {"create", "prepare", "delete", "prepare_outputs"}:
        raise ValueError(
            Check.MISTAKE.explain(
                "手順ファイルはcreate・prepare・deleteのargvと任意のprepare_outputsを持つJSON objectで指定する"
            )
        )
    for key, argv in value.items():
        if key == "prepare_outputs":
            if not isinstance(argv, list) or not all(isinstance(path, str) for path in argv):
                raise ValueError(Check.MISTAKE.explain("prepare_outputsはworktree相対パスの文字列配列で指定する"))
            for raw in argv:
                lane_prepare_outputs.relative_path(raw)
            continue
        if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
            raise ValueError(Check.MISTAKE.explain("各手順は空でない文字列のargv配列で指定する"))
    return value


def run_procedure(argv: list[str], fields: Mapping[str, str], timeout: float) -> tuple[dict[str, typing.Any], int, str | None]:
    expanded = []
    for argument in argv:
        for name, value in fields.items():
            argument = argument.replace("{" + name + "}", value)
        expanded.append(argument)
    observed, code, failure = run_command.execute(expanded, pathlib.Path(fields["repo"]), timeout, capture_inputs=False)
    return command_receipt(observed), code, failure


def procedure(record: dict[str, typing.Any], phase: str) -> None:
    argv = record["commands"].get(phase)
    if argv is None:
        return
    fields = {name: record[name] for name in ("repo", "worktree", "branch", "lane")}
    observed, code, failure = run_procedure(argv, fields, record["procedure_timeout"])
    record.setdefault("procedure_results", {})[phase] = observed
    save(pathlib.Path(record["record_path"]), record)
    if code:
        raise ValueError(f"{phase}手順が終了{code}: {failure or observed['record_path']}。手順を直して同じ操作を再実行する")


def hook_diagnostics(record: dict[str, typing.Any], event: str) -> pathlib.Path:
    directory = managed_temp.create_managed_temp("worktree-hook")
    record.setdefault("hook_diagnostics", {})[event] = str(directory)
    save(pathlib.Path(record["record_path"]), record)
    return directory


DEFAULT_TIMEOUT = 600


def positive_timeout(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError(Check.MISTAKE.explain("上限秒数は有限の正の値で指定する"))
    return seconds


def list_resources() -> dict[str, typing.Any]:
    root = lanes_root()
    records: list[dict[str, typing.Any]] = []
    errors: list[dict[str, typing.Any]] = []
    for directory in sorted(root.iterdir()) if root.is_dir() else []:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("lane-*.json")):
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(value, dict):
                    raise ValueError(Check.MISTAKE.explain("登録はJSON objectである必要がある"))
                lane_prepare_outputs.compact(value)
                records.append({"record_path": str(path), "record": value})
            except FileNotFoundError:
                continue
            except (OSError, UnicodeError, ValueError) as error:
                errors.append({"record_path": str(path), "reason": str(error)})
    return {"records": records, "errors": errors}
