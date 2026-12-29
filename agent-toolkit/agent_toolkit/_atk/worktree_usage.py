from __future__ import annotations

import contextlib
import dataclasses
import errno
import os
import pathlib
import re
import select
import subprocess
import tempfile
import time
from collections.abc import Callable, Generator, Iterable, Iterator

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
from agent_toolkit._common import session_activity as conversation_activity
from agent_toolkit._common.rejection import Check
from agent_toolkit._git import command as git_command
from agent_toolkit._git import worktrees as git_worktrees
lazy from agent_toolkit._atk import claude_bash_wrapper
lazy from agent_toolkit._common import (
    agents_db,
    bash_invocations,
    process_identity,
    process_tree,
    session_registry,
    shell_segments,
    task_documents,
)

_GIT_SECONDS = 120
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]+\Z")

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


def session_activity(worktree: pathlib.Path, own: frozenset[str] = frozenset()) -> str | None:
    running = [session for session in running_sessions(worktree) if session.session_id not in own]
    return f"担当の終了を確認できない: {running[0].session_id}" if running else None


def caller_chain() -> frozenset[str]:
    """Codexの委譲先は起動元のClaude Codeの`CLAUDE_CODE_SESSION_ID`を継承し得るため、値を持つ両方の変数を起点にする。
    pyfltr: allow-comment(外部制約)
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


def _own_processes() -> frozenset[int]:
    """この会話のCLIと、その下のプロセス。CLIの外から実行した時は、このプロセスと祖先だけを返す。
    pyfltr: allow-comment(判断の理由)
    """
    current = psutil.Process()
    found = {current.pid, *(process.pid for process in process_identity.parents(current))}
    if (host := conversation_activity.host_process()) is not None:
        with contextlib.suppress(psutil.Error):
            found.update(process.pid for process in psutil.Process(host.identity.pid).children(recursive=True))
    return frozenset(found)


def process_activity(worktree: pathlib.Path, skipped: frozenset[int] = frozenset()) -> str | None:
    entries = git_worktrees.list_worktrees(worktree, timeout=_GIT_SECONDS)
    resolved = git_worktrees.resolve_worktrees(entries)
    target = git_worktrees.owning_resolved_worktree(worktree, resolved)
    return next(
        (
            reason
            for path, reason in _external_process_paths()
            if git_worktrees.owning_canonical_worktree(path, resolved) == target and _holder_pid(reason) not in skipped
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
            f"管理サービス（pid={self.service_pid}）の子のCLIで、"
            "所有が別の管理サービスへ移っていれば`atk agents stop`では止まらない。"
            "`atk lane delete`はこのCLIを止めてから回収する"
        )


def _is_service(process: psutil.Process) -> bool:
    try:
        argv = process.cmdline()
    except psutil.Error:
        return False
    return len(argv) >= 3 and pathlib.PurePath(argv[-3]).parts[-2:] == _SERVICE_SCRIPT


def released_delegate_leftovers(worktree: pathlib.Path) -> list[LeftoverDelegate]:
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
        with contextlib.suppress(OSError, ValueError):
            yield _resolve_process_path(candidate, strict=strict, shell_body=True)


def _process_argument_paths(argument: str, *, strict: bool, shell_body: bool) -> Iterator[pathlib.Path]:
    candidate = pathlib.Path(argument.split("=", 1)[-1])
    if shell_body and not candidate.is_absolute():
        candidate = pathlib.Path(os.sep, argument)
    drive = candidate.drive.casefold()
    if not candidate.is_absolute() or (drive.startswith("\\\\") and drive.endswith("\\pipe")):
        return
    try:
        yield _resolve_process_path(candidate, strict=strict, shell_body=False)
    except OSError:
        if shell_body:
            yield from _overlong_shell_paths(argument)
        else:
            yield from _overlong_argument_paths(argument, strict=strict)


def _overlong_shell_paths(body: str) -> Iterator[pathlib.Path]:
    # シェル本文全体で失敗した要素から、後続の文や別のファイル名の参照までは否定できない。
    # pyfltr: allow-comment(判断の理由)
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
            with contextlib.suppress(OSError, ValueError):
                yield _resolve_process_path(candidate, strict=True, shell_body=True)


def _external_process_paths(*, trial: bool = False) -> Iterator[tuple[pathlib.Path, str]]:
    caller = psutil.Process()
    username = caller.username()
    deleting: set[int] | None = None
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
        try:
            argv = process.cmdline()
        except psutil.NoSuchProcess, psutil.AccessDenied:
            continue
        shell_body = _shell_body_index(argv) if trial else None
        for index, argument in enumerate(argv):
            # 起動元にも同じ回収対象が引数で残るが、作業場所や別の引数は使用中の根拠になる。 pyfltr: allow-comment(判断の理由)
            if not trial and (argument.startswith("--orphan=") or (index and argv[index - 1] == "--orphan")):
                if deleting is None:
                    deleting = {caller.pid, *(parent.pid for parent in process_identity.parents(caller))}
                if process.pid in deleting:
                    continue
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
    results: registry_index.CollectedResults | None = None,
    own: frozenset[str] | None = None,
) -> str | None:
    """`own`を渡すと、その会話と、実行者自身のプロセスを稼働に数えない（渡すのは、作業ツリーを消さない操作だけ）。
    pyfltr: allow-comment(判断の理由)
    """
    sessions = frozenset() if own is None else own | caller_chain()
    skipped = frozenset() if own is None else _own_processes()
    state_root = state_paths.state_dir()
    results = results or registry_index.CollectedResults(state_root)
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
        if path.stem in sessions:
            continue
        resolution = session_registry.resolve(path.stem, state_root=state_root)
        info = resolution.resume_info
        if info is None or not info.cwd or git_worktrees.owning_resolved_worktree(pathlib.Path(info.cwd), resolved) != target:
            continue
        retry = "同じ`atk lane delete`を再実行する"
        instruction = f"`atk agents stop {path.stem}`で破棄し、{retry}"
        if resolution.phase in session_registry.ACTIVE_PHASES:
            return (
                f"担当の終了を確認できない: session_id={path.stem}。"
                "自然終了を確認し、atk agents waitで結果を回収して再開する予定が無ければ、"
                f"`atk agents kill {path.stem} --stop`で止めて破棄し、{retry}"
            )
        if agents_db.is_agent_id(path.stem):
            continue
        if resolution.phase in session_registry.END_PHASES:
            if _exited_and_collected(path.stem, resolution, results):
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
                deadline = time.monotonic() + (_RELEASE_WAIT_SECONDS if wait_release else 0)
            reason = session_release.request_release(
                path.stem, worktree, deadline=deadline, worktree_paths=tuple(entry.path for entry in entries)
            )
            if reason:
                return f"session_id={path.stem}: {reason}。{instruction}"
            released.append(path.stem)

    if inspection is None:
        activity = session_activity(worktree, sessions)
        if activity is None and (activity := process_activity(worktree, skipped)):
            leftovers = released_delegate_leftovers(worktree)
            if leftovers and stop_released_delegates:
                stopped = _stop_leftovers(item.process for item in leftovers)
                activity = stopped or session_activity(worktree, sessions) or process_activity(worktree, skipped)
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
        commands = "、".join(f"`atk agents stop {session_id}`" for session_id in released)
        return f"{activity}。{commands}で破棄し、同じ`atk lane delete`を再実行する"
    return activity


def _exited_and_collected(
    session_id: str, resolution: session_registry.SessionResolution, results: registry_index.CollectedResults
) -> bool:
    """所有側は担当を記憶から外した後（委譲元の会話を閉じた後など）、生存したまま解放要求へ応答しない場合がある。
    この場合に残る資源は登録簿の記録だけであり、回収側は記録を書き換えない。 pyfltr: allow-comment(判断の理由)
    """
    info = resolution.resume_info
    if (
        resolution.phase not in session_registry.END_PHASES
        or info is None
        or any(process.exists() for process in resolution.executor_processes)
    ):
        return False
    try:
        return results.collected(session_id, info.turn_seq)
    except OSError:
        return False


def _tracked(worktree: pathlib.Path) -> list[str]:
    result = git_command.run(
        ["ls-files", "--cached", "-z"], worktree, capture_output=True, text=True, check=False, timeout=_GIT_SECONDS
    )
    if result.returncode:
        raise ValueError(f"git ls-filesが終了{result.returncode}: {result.stderr.strip()}")
    return result.stdout.split("\0")


@contextlib.contextmanager
def _ignore_query(worktree: pathlib.Path) -> Generator[Callable[[str], bool]]:
    """走査は権限を補いながら進むため、照会するパスを先に全部は挙げられない。1つのプロセスへ順に尋ねる。
    pyfltr: allow-comment(判断の理由)
    """
    arguments = ["check-ignore", "--stdin", "-z", "--verbose", "--non-matching", "--no-index"]
    pipe = subprocess.PIPE
    with (
        tempfile.TemporaryFile() as errors,
        process_tree.process_scope(
            git_command.command_line(arguments), cwd=worktree, stdin=pipe, stdout=pipe, stderr=errors, bufsize=0
        ) as process,
    ):
        assert process.stdin is not None and process.stdout is not None
        stdin, stdout = process.stdin, process.stdout

        def failure() -> ValueError:
            code = process.wait(timeout=_GIT_SECONDS)
            errors.seek(0)
            detail = errors.read().decode("utf-8", errors="replace").strip()
            return ValueError(
                f"git check-ignoreが終了{code}: {detail}。"
                f"{worktree}のGit設定と読取権限を確認し、表示された原因を解消して同じlane操作を再実行してください。"
            )

        def ignored(relative: str) -> bool:
            # `./`がないと、`:`で始まる名前がパスの指定の記法として読まれる。 pyfltr: allow-comment(外部制約)
            try:
                stdin.write(os.fsencode(f"./{relative}") + b"\0")
            except BrokenPipeError:
                raise failure() from None
            answer = b""
            while answer.count(b"\0") < 4:
                if not select.select([stdout], [], [], _GIT_SECONDS)[0]:
                    raise subprocess.TimeoutExpired(process.args, _GIT_SECONDS)
                if not (chunk := os.read(stdout.fileno(), 65536)):
                    raise failure()
                answer += chunk
            source, _line, pattern, *_ = answer.split(b"\0")
            return bool(source) and not pattern.startswith(b"!")

        yield ignored
        stdin.close()
        process.wait(timeout=_GIT_SECONDS)


def prepare_unignored(worktree: pathlib.Path) -> None:
    if os.name != "posix":
        return
    tracked: set[str] = set()
    for name in _tracked(worktree):
        if name:
            path = pathlib.PurePosixPath(name)
            tracked.update(item.as_posix() for item in (path, *path.parents))

    with _ignore_query(worktree) as ignored:

        def skip(path: pathlib.Path) -> bool:
            relative = path.relative_to(worktree)
            name = relative.as_posix()
            return name not in tracked and relative.parts[0] != ".git" and ignored(name)

        temp_permissions.prepare_tree(worktree, skip=skip)
