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
from collections.abc import Generator

lazy import psutil

from agent_toolkit._atk import config_repositories, config_settings, managed_temp, outcome
from agent_toolkit._atk import place as _place
from agent_toolkit._atk.wi import lease as _lease
from agent_toolkit._atk.wi.assignments import RETURNED_KEY as RETURNED_KEY
from agent_toolkit._atk.wi.assignments import (
    SETTLED_TREATMENTS,
    LaneLock,
    allocation,
    held_wis,
    lanes_root,
    returned_at,
    save,
)
from agent_toolkit._atk.wi.assignments import SUBMITTING as SUBMITTING
from agent_toolkit._atk.wi.assignments import lane_locked as lane_locked
from agent_toolkit._atk.wi.assignments import list_resources as list_resources
from agent_toolkit._atk.wi.assignments import record_returns as record_returns
from agent_toolkit._atk.worktree_procedures import RECEIPT_MEASUREMENTS as RECEIPT_MEASUREMENTS
from agent_toolkit._atk.worktree_procedures import command_receipt, run_procedure
from agent_toolkit._atk.worktree_procedures import commands as commands
from agent_toolkit._common import agents_db, atomic_file, delegated_session, file_lock, private_notes, state_paths, unused_locks
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command
from agent_toolkit._git import worktree_exclude
from agent_toolkit._git import worktrees as git_worktrees
from agent_toolkit._plan import selection

SESSION_ENV = "AGENT_TOOLKIT_LANE_SESSION_ID"

ID = re.compile(r"[A-Za-z0-9_-]+\Z")

LANE = selection.LANE_ID

LANE_SLOT = re.compile(r"(?:improvement-)?lane-[0-9]{2}\Z")

_SLOT_PARTS = re.compile(r"(?P<prefix>(?:improvement-)?lane)-(?P<number>[0-9]{2})\Z")


def slot_prefix(subscription_only: str | None) -> str:
    return "lane" if subscription_only is None else "improvement-lane"


def slot_parts(name: str) -> tuple[str, int] | None:
    matched = _SLOT_PARTS.fullmatch(name)
    return None if matched is None else (matched["prefix"], int(matched["number"]))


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


def _find_displayed(display: str, common_dir: str | None, base_branch: str | None) -> list[pathlib.Path]:
    matched = [
        row
        for row in list_resources()["records"]
        if (record := row["record"]).get("display_lane") == display
        and (common_dir is None or record.get("common_dir") == common_dir)
        and (base_branch is None or record.get("base_branch") == base_branch)
    ]
    using = [row for row in matched if holds_slot(row["record"], common_dir)]
    return sorted(pathlib.Path(row["record_path"]) for row in using or matched)


def find_lane(lane: str, repo: pathlib.Path | None, *, record_option: bool = False) -> pathlib.Path:
    if not LANE.fullmatch(lane):
        raise ValueError(
            Check.MISTAKE.explain("レーンは割当識別子（lane-<先頭WIのID>）か表示番号（lane-NN・improvement-lane-NN）で指定する")
        )
    scope = (None, None) if repo is None else (common(repo), git(repo, "symbolic-ref", "--short", "HEAD"))
    found = find_records(lane, *scope) or _find_displayed(lane, *scope)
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
            candidates.append(f"{path}（リポジトリ {value.get('repo')}、統合先 {value.get('base_branch')}）")
        except OSError, UnicodeError, ValueError, AttributeError:
            candidates.append(f"{path}（読めない）")
    by_record = "か、`--record <登録の絶対パス>`" if record_option else ""
    raise ValueError(
        Check.MISTAKE.explain(
            f"割当{lane}の登録が{len(found)}件あり、対象を1つに決められないため何もしない: {'、'.join(candidates)}。"
            "統合先worktreeの絶対パスを`--repo`に加えて1件に限定する"
            f"（同じ統合先に複数ある時は、登録のファイル名の割当識別子{by_record}で指す）"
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


def retire_record(path: pathlib.Path, lock: LaneLock, *, receipt: pathlib.Path | None = None) -> None:
    if receipt is None:
        path.unlink(missing_ok=True)
    else:
        path.replace(receipt)
    ci_fix_marker(path).unlink(missing_ok=True)
    lock.retire()


def ci_fix_marker(record_path: pathlib.Path) -> pathlib.Path:
    """取り込みは登録を読み込んだまま保存し直すため、登録の外のファイルに置いて取り込み中の起動でも失わない。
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
                    for report in sorted(item.glob("*lane-*.json")):
                        owner = _REPORT_LANE.match(report.name)
                        if owner is None or not directory.joinpath(f"{owner.group(0)}.json").exists():
                            report.unlink()
                    item.rmdir()
            except OSError:
                continue
        with contextlib.suppress(OSError):
            directory.rmdir()


_REPORT_LANE = re.compile(r"(?:improvement-)?lane-(?:[0-9]{8}-[0-9]{6}-[0-9]{3}|[0-9]{2})(?=-[0-9])")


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


def git(repo: pathlib.Path, *argv: str) -> str:
    result = git_command.run(list(argv), repo, capture_output=True, text=True, check=False, timeout=TIMEOUT)
    if result.returncode:
        name = argv[2] if argv[0] == "-c" else argv[0]
        # `git merge`などは、失敗の理由を標準出力だけに書くことがある。 pyfltr: allow-comment(外部制約)
        raise ValueError(f"git {name}が終了{result.returncode}: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout.strip()


def changed_while_checking(head: str, current: str) -> ValueError:
    return ValueError(
        Check.MISTAKE.explain(f"確かめている間に、レーンの先端が{head}から{current}へ変わった。同じ指定で再実行する")
    )


def require_head(worktree: pathlib.Path, head: str) -> None:
    if (current := git(worktree, "rev-parse", "HEAD")) != head:
        raise changed_while_checking(head, current)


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
        raise ValueError(Check.DATA.explain("リポジトリのGit共通ディレクトリが所有記録と異なる"))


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
            next_action="レーンを作った時と同じ引数で`atk lane create`を実行し、コミット済みの成果から作業ツリーを作り直す。"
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
        raise ValueError(Check.MISTAKE.explain("リポジトリが主作業ツリーを持たない。--worktreeで作成先を指定する"))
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


def is_named(record: typing.Mapping[str, object], name: str) -> bool:
    return name in (record.get("lane"), record.get("display_lane"))


def fixed_worktree(repo: pathlib.Path, lane: str, scope: str | None = None) -> pathlib.Path:

    return main_worktree(repo).joinpath(*worktree_exclude.WORKTREE_PARENT.parts, resource_name(lane, scope))


def branch_scope(repo: pathlib.Path, base_branch: str) -> str | None:
    try:
        settings = config_settings.repository_branch_settings()
        location = config_repositories.locate(repo) if settings else None
        registered = location is not None and location.repo_id in settings
    except subprocess.TimeoutExpired:
        raise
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
    except subprocess.TimeoutExpired:
        raise
    except OSError, UnicodeError, ValueError:
        return branch
    return upstream if upstream in registered.branches else branch


def lane_limit(repo: pathlib.Path, base_branch: str, *, surplus_wis: typing.Collection[str] | None = None) -> int:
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
    snapshot = listing.configured_repo_snapshot(private_notes.default_private_notes(), (target,))[0]
    return snapshot.lane_limit if surplus_wis is None else snapshot.surplus_lane_limit(surplus_wis)


FINALIZED_TREATMENTS = SETTLED_TREATMENTS - {"done"}


def drop_selection_file(record: dict[str, typing.Any]) -> None:
    if record.pop("selection_file", None) is not None:
        print(
            f"{outcome.INFO_PREFIX}{record['lane']}は選定の記録ファイルで始めたレーンのため、登録の割当のWIで続ける",
            file=sys.stderr,
        )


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


def require_unshared_wis(common: str, base_branch: str, path: pathlib.Path, wis: list[str]) -> None:
    """同じ統合先の他の割当が未処置のまま持つWIを、別の割当へ重ねて割り当てない。 pyfltr: allow-comment(判断の理由)"""
    shared: dict[str, list[str]] = {}
    for name, lane in sorted(held_elsewhere(common, base_branch, path, wis).items()):
        shared.setdefault(lane, []).append(name)
    if shared:
        held = "; ".join(f"{lane}: {', '.join(names)}" for lane, names in sorted(shared.items()))
        raise ValueError(
            Check.OWNER.explain(
                f"WIが他の割当に割り当て済み（{held}）。成果を引き継ぐなら元の割当識別子でatk lane createを実行し、"
                "元の割当を使わないなら`atk lane delete --lane <割当識別子>`で回収してから再実行する"
            )
        )


def held_elsewhere(common: str, base_branch: str, path: pathlib.Path, wis: typing.Iterable[str]) -> dict[str, str]:
    """同じ統合先の別のレーンが未処置のまま持つWIと、そのレーンを返す。
    同じ会話が作ったレーンのWIは、所有だけでは見分けられない。 pyfltr: allow-comment(判断の理由)
    """
    names = set(wis)
    return {
        name: str(record.get("lane"))
        for entry in list_resources()["records"]
        for record in (entry["record"],)
        if entry["record_path"] != str(path) and record.get("common_dir") == common and record.get("base_branch") == base_branch
        for name in names & held_wis(record)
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


def delegate_agents(wis: typing.Iterable[str]) -> list[str]:
    return sorted({agents_db.seat(session) or session for session in delegate_sessions(wis)})


def processing_wis(record: dict[str, typing.Any]) -> list[str]:
    return sorted(_lease.current_leases(private_notes.default_private_notes(), allocation(record)["lane_wis"]))


ASSIGNED_BY = "assigned_by"
"""最後にWIを足した会話。処理中のWIがなくなると着手の記録からは持ち主が分からないため、割当に残す。
pyfltr: allow-comment(判断の理由)
"""


def lane_wi_ownership(
    record: dict[str, typing.Any], callers: frozenset[str]
) -> tuple[typing.Literal["owned", "unleased", "foreign"], list[str]]:
    notes = private_notes.default_private_notes()
    returned = returned_at(record)
    wis = [name for name in allocation(record)["lane_wis"] if name not in returned]
    leases = _lease.current_leases(notes, wis)
    if not leases:
        return "unleased", wis
    return ("foreign" if _foreign_leases(notes, leases, callers, local_only=True) else "owned"), wis


_SETTLED_STATES = frozenset({"adopted", "rejected"})


def taken_elsewhere(record: dict[str, typing.Any]) -> set[str]:
    returned = returned_at(record)
    if not returned:
        return set()
    here = _place.current()
    leases = _lease.current_leases(private_notes.default_private_notes(), list(returned))
    return {name for name, lease in leases.items() if lease.place.host and not lease.place.same(here)}


def settled_wis(record: dict[str, typing.Any], names: set[str]) -> set[str]:
    notes = private_notes.default_private_notes()
    returned = returned_at(record)
    settled = taken_elsewhere(record) & names
    inbox: list[pathlib.Path] = []
    processing: set[str] = set()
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
        elif state == "processing" and name in returned:
            processing.add(name)
    if processing:
        settled |= held_elsewhere(
            record["common_dir"], record["base_branch"], pathlib.Path(record["record_path"]), processing
        ).keys()
    starts = _lease.starts_since(notes, min(returned[path.name] for path in inbox)) if inbox else None
    if starts is not None:
        # Gitの時刻は秒未満がなく、返却と同じ秒の着手は前後を決められないため、返却のままと見なさない。 pyfltr: allow-comment(外部制約)
        settled.update(path.name for path in inbox if starts.get(path.name, 0.0) < int(returned[path.name]))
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


def recovered(record: dict[str, typing.Any]) -> bool:
    recovery = record.get("recovery")
    return isinstance(recovery, dict) and recovery.get("phase") == "done"


def holds_slot(record: dict[str, typing.Any], common_dir: str | None) -> bool:
    """回収していない割当は、作業ツリーと番号を持ち続ける。空き番号の判定、レーン数の表示、番号での指定が同じ条件を使う。
    pyfltr: allow-comment(判断の理由)
    """
    return (common_dir is None or record.get("common_dir") == common_dir) and not recovered(record)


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
