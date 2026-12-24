from __future__ import annotations

import dataclasses
import errno
import os
import pathlib
import re
import time
from collections.abc import Callable, Iterable, Iterator

lazy import psutil

from agent_toolkit._atk.managed_temp import permissions as temp_permissions
from agent_toolkit._common import (
    delegated_session,
    registry_index,
    session_launchers,
    session_layout,
    session_release,
    state_paths,
)
from agent_toolkit._common.rejection import Check
from agent_toolkit._common.wait_schedule import get_wait_timeout
from agent_toolkit._git import command as git_command
from agent_toolkit._git import worktrees as git_worktrees
lazy from agent_toolkit._atk import claude_bash_wrapper
lazy from agent_toolkit._common import (
    agents_db,
    bash_invocations,
    process_tree,
    session_registry,
    shell_segments,
    task_documents,
)

_GIT_SECONDS = 120
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]+\Z")

# 所有側の解放応答は短い制御操作であり、LLMの結果待機TTLまで引き延ばさない。
_RELEASE_WAIT_SECONDS = 30.0


@dataclasses.dataclass(frozen=True)
class RunningSession:
    session_id: str
    label: str
    cwd: str
    worktree: pathlib.Path
    launch_kind: task_documents.LaunchKind

    task_document: pathlib.Path | None

    def writes_worktree(self) -> bool:
        if self.launch_kind == "explore":
            return False
        if self.task_document is None:
            return True
        declaration = task_documents.read_declaration(self.task_document)
        return isinstance(declaration, str) or declaration.writes_worktree

    def describe(self) -> str:
        document = f", 役割文書={self.task_document}" if self.task_document is not None else ""
        return (
            f"session_id={self.session_id}, label={self.label or '-'}{document}, cwd={self.cwd}, 所属worktree={self.worktree}"
        )


def unreadable_registration_message(path: pathlib.Path) -> str:
    """読めない担当登録のため作業を失いうる操作を止める理由と、回復手段を返す。

    登録の所属worktreeは`resume_info`の`cwd`にしか無く、読めない登録からは判定できない。
    稼働中の担当が対象worktreeにいた場合に未commitの作業を失わないよう、削除・統合・再利用・回収は止める。
    `lane`の失敗出力は例外の`str()`だけを理由として使うため、回復手段も本文へ含める。
    """
    return (
        f"担当登録を読めないため、作業を失いうる操作を止めた: {path.resolve()}。"
        f"`atk agents show {path.stem}`で担当が終了済みかを確かめ、終了済みと確かめた後に"
        f"{path.resolve()}を退避または削除して、同じ操作を再実行する"
    )


@dataclasses.dataclass(frozen=True)
class ReadOnlyActivityInspection:
    owners: dict[pathlib.Path, git_worktrees.Worktree]
    registry: dict[str, registry_index.Entry]
    registry_owners: dict[str, git_worktrees.Worktree | None]
    processes: dict[git_worktrees.Worktree, str]


def _owners_by_cwd(
    registry: dict[str, registry_index.Entry], owners: dict[pathlib.Path, git_worktrees.Worktree]
) -> dict[str, git_worktrees.Worktree | None]:
    candidates = {
        entry.cwd for entry in registry.values() if entry.cwd and (entry.pending or entry.claimed or not entry.released)
    }
    return {cwd: git_worktrees.owning_resolved_worktree(pathlib.Path(cwd), owners) for cwd in candidates}


def observe_read_only_activity(entries: list[git_worktrees.Worktree], *, trial: bool = False) -> ReadOnlyActivityInspection:
    owners = git_worktrees.resolve_worktrees(entries)
    registry = registry_index.all_entries(state_paths.state_dir())
    processes: dict[git_worktrees.Worktree, str] = {}
    for path, reason in _external_process_paths(trial=True) if trial else _external_process_paths():
        if (owner := git_worktrees.owning_canonical_worktree(path, owners)) is not None:
            processes.setdefault(owner, reason)
    return ReadOnlyActivityInspection(owners, registry, _owners_by_cwd(registry, owners), processes)


def running_sessions(worktree: pathlib.Path, *, inspection: ReadOnlyActivityInspection | None = None) -> list[RunningSession]:
    state_root = state_paths.state_dir()
    directory = session_launchers.registry_directory(state_root)
    resolved = (
        inspection.owners
        if inspection is not None
        else git_worktrees.resolve_worktrees(git_worktrees.list_worktrees(worktree, timeout=_GIT_SECONDS))
    )
    target = git_worktrees.owning_resolved_worktree(worktree, resolved)
    running: list[RunningSession] = []

    for path in _registered_candidates(
        directory,
        state_root,
        resolved,
        target,
        include_unreadable=True,
        relevant=lambda entry: entry.pending or entry.claimed,
        inspection=inspection,
    ):
        try:
            resolution = session_registry.resolve(path.stem, state_root=state_root)
        except ValueError as exc:
            raise ValueError(Check.OWNER.explain(unreadable_registration_message(path))) from exc
        if resolution.phase is session_registry.Phase.UNREADABLE:
            raise ValueError(Check.OWNER.explain(unreadable_registration_message(path)))
        info = resolution.resume_info
        if resolution.phase not in session_registry.ACTIVE_PHASES or info is None or not info.cwd:
            continue
        owner = git_worktrees.owning_resolved_worktree(pathlib.Path(info.cwd), resolved)
        if owner is None or owner != target:
            continue
        running.append(
            RunningSession(
                session_id=path.stem,
                label=info.launch_info.label,
                cwd=info.cwd,
                worktree=owner.path.resolve(),
                launch_kind=info.launch_kind,
                task_document=task_documents.launched_task_document(info.launch_info.prompt),
            )
        )
    return running


def _registered_candidates(
    directory: pathlib.Path,
    state_root: pathlib.Path,
    resolved: dict[pathlib.Path, git_worktrees.Worktree],
    target: git_worktrees.Worktree | None,
    *,
    include_unreadable: bool,
    relevant: Callable[[registry_index.Entry], bool],
    inspection: ReadOnlyActivityInspection | None = None,
) -> list[pathlib.Path]:
    owners = inspection.registry_owners if inspection is not None else {}
    candidates: list[pathlib.Path] = []
    entries = inspection.registry if inspection is not None else registry_index.all_entries(state_root)
    for name, entry in sorted(entries.items()):
        if not session_layout.valid_session_id(name) or include_unreadable and not entry.readable:
            candidates.append(directory / f"{name}.json")
            continue
        if not entry.cwd or not relevant(entry):
            continue
        if entry.cwd not in owners:
            owners[entry.cwd] = git_worktrees.owning_resolved_worktree(pathlib.Path(entry.cwd), resolved)
        if owners[entry.cwd] is not None and owners[entry.cwd] == target:
            candidates.append(directory / f"{name}.json")
    return candidates


def session_activity(worktree: pathlib.Path) -> str | None:
    running = running_sessions(worktree)
    return f"担当の終了を確認できない: {running[0].session_id}" if running else None


def caller_chain() -> frozenset[str]:
    """統合を呼び出した担当と、その委譲元の連鎖を登録簿と同じ識別子で返す。

    起点は呼出元のホストsessionとし、レーンを操作する会話（`SESSION_ENV`）は別の寿命を持つ識別子のため使わない。
    Codexの委譲先は起動元のClaude Codeの`CLAUDE_CODE_SESSION_ID`を継承し得るため、値を持つ両方の変数を起点にする。
    委譲元は統合中に作業ツリー全体へ作用する操作をしない契約のため、書込主体から外す。  pyfltr: allow-comment
    """
    chain: set[str] = set()
    for name in delegated_session.CURRENT_CONVERSATION_ENVS:
        current = os.environ.get(name)
        while current and _SESSION_ID.fullmatch(current) and current not in chain:
            chain.add(current)
            if (seat := agents_db.seat(current)) is not None:
                chain.add(seat)
            current = session_launchers.launcher_of(current)
    return frozenset(chain)


def unowned_writers(trees: tuple[pathlib.Path, ...], excluded: frozenset[str]) -> list[RunningSession]:
    return [
        session
        for tree in trees
        for session in running_sessions(tree)
        if session.session_id not in excluded and session.writes_worktree()
    ]


def process_activity(worktree: pathlib.Path) -> str | None:
    entries = git_worktrees.list_worktrees(worktree, timeout=_GIT_SECONDS)
    resolved = git_worktrees.resolve_worktrees(entries)
    target = git_worktrees.owning_resolved_worktree(worktree, resolved)
    return next(
        (
            reason
            for path, reason in _external_process_paths()
            if git_worktrees.owning_canonical_worktree(path, resolved) == target
        ),
        None,
    )


_SERVICE_SCRIPT = ("_agents_server", "service.py")
_ENDED = frozenset({"completed", "failed"})


@dataclasses.dataclass(frozen=True)
class LeftoverDelegate:
    process: psutil.Process
    service_pid: int
    session_ids: tuple[str, ...]
    members: frozenset[int]

    def describe(self) -> str:
        sessions = f"（完了の登録: session_id={','.join(self.session_ids)}）" if self.session_ids else ""
        return (
            f"pid={self.process.pid}は終了済みの委譲先{sessions}だけが使った作業ツリーに残った"
            f"管理サービス（pid={self.service_pid}）の子のCLIで、所有が別の管理サービスへ移っていればagents_serverのstopでは止まらない。"
            "`atk lane delete`はこのCLIを止めてから回収する"
        )


def _is_service(process: psutil.Process) -> bool:
    try:
        argv = process.cmdline()
    except psutil.Error:
        return False
    return len(argv) >= 3 and pathlib.PurePath(argv[-3]).parts[-2:] == _SERVICE_SCRIPT


def released_delegate_leftovers(worktree: pathlib.Path) -> list[LeftoverDelegate]:
    """終了済みの委譲先だけが使った作業ツリーで、管理サービスの子として残るCLIを返す。  pyfltr: allow-comment

    作業ツリーを指す登録が、解放済み（`released_reason`あり）か完了・失敗（`status`が`completed`か`failed`）だけのときに限る。
    実行中・保留・再開予約の登録や、自動で再開しうる中断の登録があれば何も返さず、実行中のturnを持つ委譲先を止めない。
    別の場所を登録した担当でも、終了を確かめられない担当の実行プロセスを含むCLIは返さない。
    解放済みの登録は索引に作業ツリーを持たず、残るCLIも登録の`processes`に載らない場合がある
    （取り込みに失敗した旧CLIを新しいCLIが置き換えた場合）ため、プロセスの親と作業ディレクトリで照合する。
    """
    state_root = state_paths.state_dir()
    resolved = git_worktrees.resolve_worktrees(git_worktrees.list_worktrees(worktree, timeout=_GIT_SECONDS))
    target = git_worktrees.owning_resolved_worktree(worktree, resolved)
    if target is None:
        return []
    ended: list[str] = []
    for name, entry in sorted(registry_index.all_entries(state_root).items()):
        if entry.released:
            continue
        if not entry.readable:
            return []
        if not entry.cwd or git_worktrees.owning_resolved_worktree(pathlib.Path(entry.cwd), resolved) != target:
            continue
        if entry.pending or entry.claimed:
            return []
        resolution = session_registry.resolve(name, state_root=state_root)
        info = resolution.resume_info
        if resolution.phase not in session_registry.END_PHASES or info is None or info.status not in _ENDED:
            return []
        ended.append(name)
    username = psutil.Process().username()
    leftovers: list[LeftoverDelegate] = []
    for process in psutil.process_iter(["username"]):
        if process.info["username"] != username or process.pid == os.getpid():
            continue
        try:
            cwd = pathlib.Path(process.cwd()).resolve()
            parent = process.parent()
        except psutil.Error:
            continue
        if git_worktrees.owning_canonical_worktree(cwd, resolved) != target or parent is None or not _is_service(parent):
            continue
        try:
            members = frozenset({process.pid, *(child.pid for child in process.children(recursive=True))})
        except psutil.Error:
            continue
        leftovers.append(LeftoverDelegate(process, parent.pid, tuple(ended), members))
    if not leftovers:
        return []
    active = _active_executor_pids(state_root)
    return [item for item in leftovers if not item.members & active]


def _active_executor_pids(state_root: pathlib.Path) -> set[int]:
    """完了・失敗と確かめられない、解放していない担当の実行プロセスを返す。  pyfltr: allow-comment"""
    pids: set[int] = set()
    for name, entry in registry_index.all_entries(state_root).items():
        if entry.released:
            continue
        resolution = session_registry.resolve(name, state_root=state_root)
        info = resolution.resume_info
        if resolution.phase in session_registry.END_PHASES and info is not None and info.status in _ENDED:
            continue
        pids.update(process.pid for process in resolution.executor_processes if process.exists())
    return pids


def _holder_pid(reason: str) -> int | None:
    _head, separator, tail = reason.rpartition("pid=")
    return int(tail) if separator and tail.isdigit() else None


def _orphaned_executors(
    session_id: str, resolution: session_registry.SessionResolution, state_root: pathlib.Path
) -> list[psutil.Process]:
    """所有する管理サービスが消えた、完了・失敗の担当に残るCLIを、登録の同一性で照合して返す。  pyfltr: allow-comment

    所有者がいないため、解放を要求しても応答が来ない。未回収の結果か再開の予定が残る担当は返さない。
    """
    info, owner = resolution.resume_info, resolution.owner_process
    if (
        info is None
        or info.status not in _ENDED
        or resolution.phase is session_registry.Phase.RESUMING
        or owner is None
        or owner.exists()
        or session_id in registry_index.pending_session_ids(state_root)
    ):
        return []
    found: list[psutil.Process] = []
    for identity in resolution.executor_processes:
        try:
            process = psutil.Process(identity.pid)
            if identity.matches(process):
                found.append(process)
        except psutil.Error:
            continue
    return found


def _holder_session(pid: int, state_root: pathlib.Path) -> str | None:
    """資源を使うプロセスか、その祖先を実行プロセスに持つ、解放していない担当を返す。  pyfltr: allow-comment"""
    try:
        process = psutil.Process(pid)
        family = {pid, *(parent.pid for parent in process.parents())}
    except psutil.Error:
        return None
    for name, entry in sorted(registry_index.all_entries(state_root).items()):
        if entry.released or not entry.readable:
            continue
        resolution = session_registry.resolve(name, state_root=state_root)
        if any(executor.pid in family and executor.exists() for executor in resolution.executor_processes):
            return name
    return None


def _stop_leftovers(processes: Iterable[psutil.Process]) -> str | None:
    unresolved: list[str] = []
    for leftover in processes:
        result = process_tree.stop_tree(leftover)
        unresolved.extend(result.describe_residual(process) for process in result.residual)
        unresolved.extend(result.unresolved)
    if unresolved:
        return (
            f"終了済みの委譲先の残ったCLIを止められない: {'; '.join(unresolved)}。"
            "プロセスの状態を確かめて同じlane deleteを再実行する"
        )
    return None


def _shell_body_index(argv: list[str]) -> int | None:
    if os.name != "posix":
        return None
    target = shell_segments.shell_execution_target_index(argv)
    return target[1] if target is not None and target[0] == "command" else None


def _resolve_process_path(candidate: pathlib.Path, *, strict: bool, shell_body: bool) -> pathlib.Path:
    if not strict:
        return candidate.resolve()
    try:
        return pathlib.Path(os.path.realpath(candidate, strict=os.path.ALLOW_MISSING))
    except OSError as error:
        if not shell_body or error.errno != errno.ENAMETOOLONG or not error.filename:
            raise
        failed = pathlib.Path(error.filename)
        if not failed.is_absolute() or not candidate.is_relative_to(failed):
            raise
        # 通れないパス要素より先は参照できない。親が試行内にあればその参照は保つ。  # pyfltr: allow-comment
        return pathlib.Path(os.path.realpath(failed.parent, strict=os.path.ALLOW_MISSING))


_OVERLONG_ARGUMENT_SPLIT = re.compile(r"[\s\"'`,;={}\[\]<>|()]+|(?<![A-Za-z]):")


def _overlong_argument_paths(argument: str, *, strict: bool) -> Iterator[pathlib.Path]:
    for token in _OVERLONG_ARGUMENT_SPLIT.split(argument):
        if not token:
            continue
        candidate = pathlib.Path(token)
        drive = candidate.drive.casefold()
        if not candidate.is_absolute() or (drive.startswith("\\\\") and drive.endswith("\\pipe")):
            continue
        try:
            yield _resolve_process_path(candidate, strict=strict, shell_body=True)
        except OSError as error:
            if error.errno != errno.ENAMETOOLONG:
                raise


def _process_argument_paths(argument: str, *, strict: bool, shell_body: bool) -> Iterator[pathlib.Path]:
    candidate = pathlib.Path(argument.split("=", 1)[-1])
    # Windowsではパスの解決がパイプを開くため、予約されたUNCの共有名を対象にしない。  # pyfltr: allow-comment
    drive = candidate.drive.casefold()
    if not candidate.is_absolute() or (drive.startswith("\\\\") and drive.endswith("\\pipe")):
        return
    try:
        yield _resolve_process_path(candidate, strict=strict, shell_body=False)
    except OSError as error:
        if error.errno != errno.ENAMETOOLONG:
            raise
        if shell_body:
            yield from _overlong_shell_paths(argument)
        else:
            yield from _overlong_argument_paths(argument, strict=strict)


def _overlong_shell_paths(body: str) -> Iterator[pathlib.Path]:
    # シェル本文全体で失敗した要素から、後続の文や別のファイル名の参照までは否定できない。  # pyfltr: allow-comment
    # Bashツールの前置きは展開を含むため、作る側と同じ形のときだけ外して静的な値と残りを走査する。  # pyfltr: allow-comment
    parts = claude_bash_wrapper.split(body)
    bodies, prefix_words = (body,), ()
    if parts is not None:
        bodies, prefix_words = parts.bodies, parts.paths
    try:
        words = (*(word for text in bodies for word in bash_invocations.bash_reference_words(text)), *prefix_words)
    except ValueError:
        return
    for word in words:
        if word is None:
            continue
        candidate = pathlib.Path(word)
        if not candidate.is_absolute():
            candidate = pathlib.Path(word.split("=", 1)[-1])
        if candidate.is_absolute():
            yield _resolve_process_path(candidate, strict=True, shell_body=True)


def _external_process_paths(*, trial: bool = False) -> Iterator[tuple[pathlib.Path, str]]:
    username = psutil.Process().username()
    for process in psutil.process_iter(["username"]):
        if process.info["username"] != username:
            continue
        try:
            cwd = pathlib.Path(process.cwd()).resolve()
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied:
            cwd = None
        if cwd is not None:
            yield cwd, f"外部プロセスが使用中: pid={process.pid}"
        # 所属の分からない別プロセスの取得失敗を、そのレーンの保持条件へ広げない。
        try:
            argv = process.cmdline()
        except psutil.NoSuchProcess, psutil.AccessDenied:
            continue
        shell_body = _shell_body_index(argv) if trial else None
        for index, argument in enumerate(argv):
            try:
                for resolved in _process_argument_paths(argument, strict=trial, shell_body=index == shell_body):
                    yield resolved, f"外部プロセスが資源を参照中: pid={process.pid}"
            except OSError, ValueError:
                continue


def worktree_activity(
    worktree: pathlib.Path,
    *,
    wait_release: bool = True,
    read_only: bool = False,
    inspection: ReadOnlyActivityInspection | None = None,
    stop_released_delegates: bool = False,
) -> str | None:
    """作業ツリーを使う担当とプロセスから、回収を止める理由を返す。  pyfltr: allow-comment

    `stop_released_delegates`（`lane delete`）では、終了済みの委譲先だけが使った作業ツリーに残るCLIを止めてから判定し直す。
    対象は、管理サービスの子として残るもの（`released_delegate_leftovers`）と、
    管理サービスが消えて親を失ったもの（`_orphaned_executors`）とする。
    指定がなければ、そのCLIが保持の理由のときに、止める操作を理由へ添える。
    他のプロセスが理由のときは、そのプロセスを持つ担当が分かれば識別子を添える。
    """
    state_root = state_paths.state_dir()
    directory = session_launchers.registry_directory(state_root)
    deadline: float | None = None
    released: list[str] = []
    if inspection is None:
        entries = git_worktrees.list_worktrees(worktree, timeout=_GIT_SECONDS)
        resolved = git_worktrees.resolve_worktrees(entries)
    else:
        assert read_only
        resolved = inspection.owners
        entries = list(resolved.values())
    target = git_worktrees.owning_resolved_worktree(worktree, resolved)

    for path in _registered_candidates(
        directory,
        state_root,
        resolved,
        target,
        include_unreadable=False,
        relevant=lambda entry: entry.claimed or not entry.released,
        inspection=inspection,
    ):
        resolution = session_registry.resolve(path.stem, state_root=state_root)
        info = resolution.resume_info
        if info is None or not info.cwd or git_worktrees.owning_resolved_worktree(pathlib.Path(info.cwd), resolved) != target:
            continue
        instruction = f"agents_serverのstopへsession_id={path.stem}を渡し、同じlane deleteを再実行する"
        if resolution.phase in session_registry.ACTIVE_PHASES:
            return (
                f"担当の終了を確認できない: session_id={path.stem}。"
                "自然終了を確認し、atk agents waitで結果を回収して再開する予定が無ければ、"
                f"{instruction}"
            )
        if agents_db.is_agent_id(path.stem):
            # runnerの担当は、終わる前にCLIを止め、結果をDBに持つため、作業ツリーを使わない。  # pyfltr: allow-comment
            continue
        if resolution.phase in session_registry.END_PHASES:
            if _exited_and_collected(path.stem, state_root):
                continue
            if read_only:
                owner = resolution.owner_process
                if (owner is not None and owner.exists()) or any(proc.exists() for proc in resolution.executor_processes):
                    return f"担当の解放を確認できない: session_id={path.stem}。{instruction}"
                continue
            if stop_released_delegates and (orphans := _orphaned_executors(path.stem, resolution, state_root)):
                if reason := _stop_leftovers(orphans):
                    return f"session_id={path.stem}: {reason}"
                continue
            if deadline is None:
                deadline = time.monotonic() + (min(get_wait_timeout("main"), _RELEASE_WAIT_SECONDS) if wait_release else 0)
            reason = session_release.request_release(
                path.stem, worktree, deadline=deadline, worktree_paths=tuple(entry.path for entry in entries)
            )
            if reason:
                return f"session_id={path.stem}: {reason}。{instruction}"
            released.append(path.stem)

    if inspection is None:
        activity = session_activity(worktree)
        if activity is None and (activity := process_activity(worktree)):
            leftovers = released_delegate_leftovers(worktree)
            if leftovers and stop_released_delegates:
                stopped = _stop_leftovers(item.process for item in leftovers)
                activity = stopped or session_activity(worktree) or process_activity(worktree)
            if activity and (holder := _holder_pid(activity)) is not None:
                if found := next((item for item in leftovers if holder in item.members), None):
                    activity = f"{activity}。{found.describe()}"
                elif session_id := _holder_session(holder, state_root):
                    activity = f"{activity}（担当 session_id={session_id}）"
    else:
        running = running_sessions(worktree, inspection=inspection)
        activity = (
            f"担当の終了を確認できない: {running[0].session_id}"
            if running
            else inspection.processes.get(target)
            if target is not None
            else None
        )
    if activity and released:
        identifiers = ",".join(released)
        return f"{activity}。session_id={identifiers}。agents_serverのstopへ各session_idを渡し、同じlane deleteを再実行する"
    return activity


def _exited_and_collected(session_id: str, state_root: pathlib.Path) -> bool:
    """終了済みの担当のうち、実行プロセスの終了と結果の回収を両方観測できるものを、解放要求なしで保持の理由から外す。

    所有側は担当を記憶から外した後（委譲元の会話を閉じた後など）、生存したまま解放要求へ応答しない場合がある。
    この場合に残る資源は登録簿の記録だけであり、回収側は記録を書き換えない。
    実行プロセスの生存、再開予約、未回収の結果・待機対象、回収を確かめられない結果のいずれかがあれば、所有側の解放を待つ。
    """
    resolution = session_registry.resolve(session_id, state_root=state_root)
    info = resolution.resume_info
    if (
        resolution.phase not in session_registry.END_PHASES
        or info is None
        or any(process.exists() for process in resolution.executor_processes)
    ):
        return False
    try:
        return registry_index.result_collected(session_id, info.turn_seq, state_root=state_root)
    except OSError:
        return False


def _tracked(worktree: pathlib.Path) -> list[str]:
    result = git_command.run(
        ["ls-files", "--cached", "-z"], worktree, capture_output=True, text=True, check=False, timeout=_GIT_SECONDS
    )
    if result.returncode:
        raise ValueError(f"git ls-filesが終了{result.returncode}: {result.stderr.strip()}")
    return result.stdout.split("\0")


def prepare_unignored(worktree: pathlib.Path) -> None:
    tracked: set[str] = set()
    for name in _tracked(worktree):
        if name:
            path = pathlib.PurePosixPath(name)
            tracked.update(item.as_posix() for item in (path, *path.parents))

    def ignored(path: pathlib.Path) -> bool:
        relative = path.relative_to(worktree).as_posix()
        if relative in tracked or relative == ".git":
            return False
        result = git_command.run(
            ["check-ignore", "--quiet", "--no-index", "--", relative],
            worktree,
            capture_output=True,
            text=True,
            check=False,
            timeout=_GIT_SECONDS,
        )
        if result.returncode not in {0, 1}:
            raise ValueError(
                f"git check-ignoreが終了{result.returncode}: {result.stderr.strip()}。"
                f"{worktree}のGit設定と読取権限を確認し、表示された原因を解消して同じlane操作を再実行してください。"
            )
        return result.returncode == 0

    temp_permissions.prepare_tree(worktree, skip=ignored)
