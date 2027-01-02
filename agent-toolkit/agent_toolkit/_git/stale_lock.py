"""強制終了などで残ったロックは、待っても消えない。
一方で、経過時間だけを根拠にした削除は、生存中の操作のロックを壊しうる。
Gitの標準ロックの中身はGitの読み取りと衝突しうるため、所有情報は別ファイルへ書く。
pyfltr: allow-comment(判断の理由)
"""

import contextlib
import dataclasses
import json
import math
import os
import pathlib
import re
import socket
import subprocess
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from typing import Any, Literal

import psutil

from agent_toolkit._common import atomic_file, display_time, file_lock, process_scan
from agent_toolkit._common.git_options import GLOBAL_OPTIONS_WITH_VALUE
from agent_toolkit._git import command

RECORD_NAME = "update-dotfiles-index-lock.json"

RECLAIM_NAME = "update-dotfiles-index-reclaim.lock"

RECORD_FORMAT = 1
DEFAULT_WAIT_SECONDS = 120.0

POLL_INITIAL_SECONDS = 0.5
POLL_MAX_SECONDS = 2.0

_GIT_NAMES = frozenset({"git", "git.exe"})
_CREDENTIAL_DAEMON = "credential-cache--daemon"
"""リポジトリを使わず、認証の後に15分ほど残る。起動元の相対パスの`GIT_DIR`を受け継いで別の場所へ移るため、照会では見分けられない。
pyfltr: allow-comment(外部制約)
"""
_LOCATION_ENVS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")
_MOVED_INFIX = ".reclaim-"
_UPDATER_STEMS = frozenset({"update_dotfiles", "update-dotfiles", "update_dotfiles_job"})
_UPDATER_EXECUTABLE_PREFIXES = ("python", "uv", "update-dotfiles", "update_dotfiles")
# Gitのエラー文はロケールで翻訳されるため、「File exists」には依存せず、引用された`.lock`のパスで検出する。
# pyfltr: allow-comment(外部制約)
_LOCK_PATH_PATTERN = re.compile(r"'([^'\n]+\.lock)'")

type _ProcessState = Literal["alive", "dead", "unknown"]
type _Key = tuple[int, int, int]


def _basename(value: str) -> str:
    r"""実行中のOSと異なるOSのコマンドライン（Windowsの`C:\...\git.exe`など）も判定できるよう、`pathlib`を使わない。
    pyfltr: allow-comment(判断の理由)
    """
    return re.split(r"[\\/]", value)[-1]


def _stem(value: str) -> str:
    return _basename(value).rsplit(".", 1)[0].lower()


@dataclasses.dataclass(frozen=True)
class ProcessInfo:
    pid: int
    name: str
    argv: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class ProcessScan:
    processes: tuple[ProcessInfo, ...] = ()
    indeterminate: bool = False


@dataclasses.dataclass(frozen=True)
class Target:
    git_dir: pathlib.Path
    common_dir: pathlib.Path | None = None


@dataclasses.dataclass(frozen=True)
class Record:
    pid: int
    create_time: float
    host: str
    index: str
    lock_dev: int
    lock_ino: int


def _owned_by_other(process: psutil.Process) -> bool:
    """各ユーザーのリポジトリは別々なので、他者のプロセスは数えない。他者の作業場所は読めず、関係の有無も見分けられない。
    Windowsは、他者のプロセスの所有者の照会を拒否する。
    pyfltr: allow-comment(外部制約)
    """
    own = psutil.Process().username()
    try:
        return process.username() != own
    except psutil.AccessDenied:
        return True


def _readable_ancestors(process: psutil.Process) -> Generator[psutil.Process]:
    """他者の`/proc/<pid>`を読めないLinux（`hidepid=1`）では、他者の祖先で照会が拒否される。その先は除かなくても、回収を控える側に倒れる。
    pyfltr: allow-comment(外部制約)
    """
    with contextlib.suppress(psutil.AccessDenied):
        while (parent := process.parent()) is not None:
            yield parent
            process = parent


def scan_update_dotfiles_processes() -> ProcessScan:
    excluded: set[tuple[int, float]] = set()
    indeterminate = False
    try:
        current = psutil.Process()
        for related in (current, *_readable_ancestors(current), *process_scan.descendants_of(current)):
            try:
                excluded.add((related.pid, related.create_time()))
            except psutil.NoSuchProcess:
                continue
    except psutil.Error:
        indeterminate = True
    found: list[ProcessInfo] = []
    for process in psutil.process_iter(["name", "cmdline", "create_time"]):
        try:
            info = process.info
            name = info.get("name")
            if (process.pid, info.get("create_time")) in excluded:
                continue
            if (name and not name.lower().startswith(_UPDATER_EXECUTABLE_PREFIXES)) or _owned_by_other(process):
                continue
            if not name:
                indeterminate = True
                continue
            cmdline = info.get("cmdline")
            if cmdline is None:
                indeterminate = True
                continue
            if any(_stem(argument) in _UPDATER_STEMS for argument in cmdline):
                found.append(ProcessInfo(process.pid, name))
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied:
            indeterminate = True
    return ProcessScan(tuple(found), indeterminate)


@dataclasses.dataclass(frozen=True)
class LockContext:
    git_operation: Callable[[], str | bool]

    scan_git: Callable[[], ProcessScan]
    scan_updaters: Callable[[], ProcessScan] = scan_update_dotfiles_processes


@dataclasses.dataclass(frozen=True)
class Assessment:
    verdict: Literal[
        "gone",
        "owner-alive",
        "owner-unknown",
        "owner-gone",
        "git-active",
        "updater-active",
        "scan-unknown",
        "orphan",
        "reclaim-busy",
    ]
    reclaimable: bool
    immediate: bool = False
    key: _Key | None = None
    candidates: tuple[ProcessInfo, ...] = ()


_REASONS = {
    "owner-alive": "ロックを作成した更新プロセスが生存中",
    "owner-unknown": "ロックを作成した更新プロセスの生死が不明",
    "git-active": "対象を操作中のGitプロセスが生存中か、確認不能",
    "updater-active": "他のupdate-dotfilesが生存中",
    "scan-unknown": "プロセスを確認できず、更新主体の不在が不明",
    "orphan": "所有者は見つからないが、期限内の同一ロックの2回連続確認が未完了",
    "reclaim-busy": "回収の排他を取得できないか、ロックが差し替わった状態",
}


@dataclasses.dataclass(frozen=True)
class Diagnosis:
    lock: pathlib.Path
    modified_ns: int | None
    waited_seconds: float
    assessment: Assessment
    alternates: tuple[str, ...]

    @property
    def reason(self) -> str:
        return _REASONS.get(self.assessment.verdict, "ロックの状態が判定不能")

    def text(self, guidance: str = "所有者が終了していることを確かめ、ロックを削除してから再実行してください。") -> str:
        modified = display_time.format_display_time(None if self.modified_ns is None else self.modified_ns / 1e9, seconds=True)
        candidates = ", ".join(f"{item.name}(PID {item.pid})" for item in self.assessment.candidates) or "なし"
        parts = [
            f"ロック: {self.lock}（更新日時 {modified}、待機 {self.waited_seconds:.0f}秒）。",
            f"確認結果: {self.assessment.verdict}、候補プロセス: {candidates}。",
            f"{self.reason}のため回収しませんでした。",
        ]
        if self.alternates:
            parts.append(f"強制停止で残った代替インデックスがあります（削除していません）: {', '.join(self.alternates)}。")
        parts.append(guidance)
        return "".join(parts)


class LockBusy(Exception):  # noqa: N818  # 例外名は「競合が解消しなかった」状態を表す。
    def __init__(self, diagnosis: Diagnosis) -> None:
        super().__init__(diagnosis.reason)
        self.diagnosis = diagnosis


@dataclasses.dataclass(frozen=True)
class Recovery:
    retry: bool
    diagnosis: Diagnosis | None = None


def _stat_key(status: os.stat_result) -> _Key:
    return (status.st_dev, status.st_ino, status.st_mtime_ns)


def _process_state(pid: int, create_time: float) -> _ProcessState:
    try:
        actual = psutil.Process(pid).create_time()
    except psutil.ZombieProcess, psutil.AccessDenied:
        return "unknown"
    except psutil.NoSuchProcess:
        return "dead"
    except psutil.Error:
        return "unknown"

    return "alive" if math.isclose(actual, create_time, abs_tol=0.01) else "dead"


def _owner_state(record: Record) -> _ProcessState:
    if record.host != socket.gethostname():
        return "unknown"
    return _process_state(record.pid, record.create_time)


class RecordUnreadable(Exception):  # noqa: N818  # 所有記録の有無を判定できない状態を表す。
    pass


def read_record(directory: pathlib.Path) -> Record | None:
    try:
        text = (directory / RECORD_NAME).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise RecordUnreadable(str(error)) from error
    try:
        data = json.loads(text)
        if data["format"] != RECORD_FORMAT:
            raise RecordUnreadable(f"未知の形式: {data['format']!r}")
        return Record(
            pid=int(data["pid"]),
            create_time=float(data["create_time"]),
            host=str(data["host"]),
            index=str(data["index"]),
            lock_dev=int(data["lock_dev"]),
            lock_ino=int(data["lock_ino"]),
        )
    except (ValueError, KeyError, TypeError) as error:
        raise RecordUnreadable(f"不完全な記録: {error!r}") from error


def write_record(directory: pathlib.Path, index: pathlib.Path, identity: os.stat_result) -> None:
    payload: dict[str, Any] = {
        "format": RECORD_FORMAT,
        "pid": os.getpid(),
        "create_time": psutil.Process().create_time(),
        "host": socket.gethostname(),
        "index": str(index),
        "lock_dev": identity.st_dev,
        "lock_ino": identity.st_ino,
    }
    atomic_file.atomic_write(directory / RECORD_NAME, json.dumps(payload), fsync=True)


def _remove_record(directory: pathlib.Path, dev: int, ino: int) -> None:
    try:
        record = read_record(directory)
    except RecordUnreadable:
        return
    if record is not None and (record.lock_dev, record.lock_ino) == (dev, ino):
        (directory / RECORD_NAME).unlink(missing_ok=True)


def release(lock: pathlib.Path, identity: os.stat_result) -> None:
    try:
        try:
            current = lock.stat()
        except FileNotFoundError:
            return
        if (current.st_dev, current.st_ino) == (identity.st_dev, identity.st_ino):
            lock.unlink()
    finally:
        _remove_record(lock.parent, identity.st_dev, identity.st_ino)


def _options_after_chdir(argv: Sequence[str]) -> list[str]:
    """動いているGitは`-C`の先へ移った後なので、現在のディレクトリから照会する時に`-C`を渡すと二重に移動する。
    pyfltr: allow-comment(外部制約)
    """
    options: list[str] = []
    position = 1
    while position < len(argv) and argv[position].startswith("-"):
        width = 2 if argv[position] in GLOBAL_OPTIONS_WITH_VALUE else 1
        if argv[position] != "-C":
            options += argv[position : position + width]
        position += width
    return options


def _location_values(argv: Sequence[str], env: Mapping[str, str]) -> list[str]:
    values = [env[name] for name in _LOCATION_ENVS if name in env]
    for position, argument in enumerate(argv):
        name, separator, value = argument.partition("=")
        if name in ("--git-dir", "--work-tree"):
            values.append(value if separator else "".join(argv[position + 1 : position + 2]))
    return values


def _operates_on(
    target: Target, argv: Sequence[str], cwd: str, probe_cwd: pathlib.Path, env: dict[str, str], process_env: Mapping[str, str]
) -> bool:
    """Gitは作業ツリーの最上位へ移ってから動くため、起動時の相対パスは今のディレクトリからは別の場所を指しうる。
    そこで今のディレクトリのリポジトリも照会し、場所の指定を解決できない時は対象を操作中とみなす。
    pyfltr: allow-comment(外部制約)
    """

    def query(options: Sequence[str], location: Mapping[str, str]) -> bool | None:
        arguments = ["--absolute-git-dir"]
        if target.common_dir is not None:
            arguments += ["--path-format=absolute", "--git-common-dir"]
        result = command.run(
            ["-C", cwd, *options, "rev-parse", *arguments],
            probe_cwd,
            env={**env, **location},
            capture_output=True,
            text=True,
            recover_stale_lock=False,
        )
        if result.returncode != 0:
            return None
        lines = result.stdout.splitlines()
        return pathlib.Path(lines[0].strip()).resolve() == target.git_dir or (
            target.common_dir is not None and pathlib.Path(lines[1].strip()).resolve() == target.common_dir
        )

    location = {name: process_env[name] for name in _LOCATION_ENVS if name in process_env}
    values = _location_values(argv, location)
    found = query(_options_after_chdir(argv), location)
    if found or found is not None and all(os.path.isabs(value) for value in values):
        return bool(found)
    return bool(query([], {})) or found is None and bool(values)


def scan_git_processes(
    target: Target, *, probe_cwd: pathlib.Path, base_env: Callable[[], dict[str, str]] | None = None
) -> ProcessScan:
    found: list[ProcessInfo] = []
    for process in psutil.process_iter(["name", "cmdline"]):
        try:
            argv = process.info["cmdline"] or []
            if not argv or _basename(argv[0]).lower() not in _GIT_NAMES or argv[1:2] == [_CREDENTIAL_DAEMON]:
                continue
            if _owned_by_other(process):
                continue

            env = dict(base_env()) if base_env is not None else dict(os.environ)
            for name in _LOCATION_ENVS:
                env.pop(name, None)
            env["GIT_OPTIONAL_LOCKS"] = "0"
            if _operates_on(target, argv, process.cwd(), probe_cwd, env, process.environ()):
                found.append(ProcessInfo(process.pid, process.info.get("name") or "git", tuple(argv)))
        except psutil.NoSuchProcess, psutil.ZombieProcess:
            continue
        except psutil.AccessDenied:
            if not _exiting(process):
                return ProcessScan(tuple(found), True)
        except OSError, IndexError, subprocess.SubprocessError:
            return ProcessScan(tuple(found), True)
    return ProcessScan(tuple(found), False)


def _exiting(process: psutil.Process) -> bool:
    """Linuxは、終了の途中でメモリを手放したプロセスの環境変数を、権限がない時と同じ失敗で返す。
    そのプロセスはもうファイルを変えず、コマンドラインも空になる。
    pyfltr: allow-comment(外部制約)
    """
    try:
        return not process.cmdline()
    except psutil.NoSuchProcess:
        return True
    except psutil.Error, OSError:
        return False


def resolve_target(cwd: pathlib.Path | str | None) -> Target | None:
    try:
        result = command.run(
            ["rev-parse", "--absolute-git-dir", "--path-format=absolute", "--git-common-dir"],
            cwd,
            capture_output=True,
            text=True,
            recover_stale_lock=False,
        )
    except OSError, subprocess.SubprocessError:
        return None
    lines = result.stdout.splitlines()
    if result.returncode != 0 or len(lines) < 2:
        return None
    return Target(pathlib.Path(lines[0].strip()).resolve(), pathlib.Path(lines[1].strip()).resolve())


def command_context(lock: pathlib.Path, cwd: pathlib.Path | str | None) -> LockContext:
    probe_cwd = pathlib.Path(cwd) if cwd is not None else pathlib.Path.cwd()

    def scan() -> ProcessScan:
        # 待機で外側のtimeout_scopeの期限に達した後の診断でもrev-parseを実行するため独立した期限を使う。 pyfltr: allow-comment(判断の理由)
        with command.independent_timeout_scope(command.LOCAL_QUERY_TIMEOUT_SECONDS):
            target = resolve_target(probe_cwd)
            if target is None:
                return ProcessScan((), True)
            if lock.parent.resolve() == target.git_dir:
                target = Target(target.git_dir)
            return scan_git_processes(target, probe_cwd=probe_cwd)

    def blocked() -> bool:
        result = scan()
        return bool(result.processes) or result.indeterminate

    return LockContext(git_operation=blocked, scan_git=scan, scan_updaters=lambda: scan_update_dotfiles_processes())


def assess(lock: pathlib.Path, context: LockContext) -> Assessment:
    try:
        status = lock.stat()
    except FileNotFoundError:
        return Assessment("gone", False)
    except OSError:
        return Assessment("owner-unknown", False)
    key = _stat_key(status)
    try:
        record = read_record(lock.parent)
    except RecordUnreadable:
        return Assessment("owner-unknown", False, False, key)
    if record is not None and (record.lock_dev, record.lock_ino) == (status.st_dev, status.st_ino):
        if pathlib.Path(record.index).resolve() != lock.with_name(lock.name.removesuffix(".lock")).resolve():
            return Assessment("owner-unknown", False, False, key)
        state = _owner_state(record)
        if state == "dead":
            return Assessment("owner-gone", True, True, key)
        candidates = (ProcessInfo(record.pid, "update-dotfiles"),)
        return Assessment("owner-alive" if state == "alive" else "owner-unknown", False, False, key, candidates)
    if context.git_operation():
        return Assessment("git-active", False, False, key, context.scan_git().processes)
    updaters = context.scan_updaters()
    if updaters.processes:
        return Assessment("updater-active", False, False, key, updaters.processes)
    if updaters.indeterminate:
        return Assessment("scan-unknown", False, False, key)
    return Assessment("orphan", True, False, key)


@contextlib.contextmanager
def protect(directory: pathlib.Path, *locks: pathlib.Path) -> Generator[None]:
    """Gitの子プロセスの合間にも、Pythonが保持しているロックを孤児として回収させない。
    pyfltr: allow-comment(判断の理由)
    """
    with (directory / RECLAIM_NAME).open("a+b") as exclusion, contextlib.ExitStack() as stack:
        file_lock.acquire_lock(exclusion)
        stack.callback(file_lock.release_lock, exclusion)
        for lock in locks:
            lock.touch(exist_ok=False)
            stack.callback(lock.unlink, missing_ok=True)
        yield


def _reclaim(lock: pathlib.Path, expected: _Key, exclusion_dir: pathlib.Path) -> bool:
    """排他の対象ファイルは、Gitの管理ディレクトリ（`exclusion_dir`）の直下へ置く。
    ロックが`refs/`配下などにあっても、作業ツリーやref名前空間へファイルを作らないためである。
    pyfltr: allow-comment(判断の理由)
    """
    with (exclusion_dir / RECLAIM_NAME).open("a+b") as exclusion:
        try:
            file_lock.acquire_lock(exclusion, blocking=False)
        except OSError:
            return False
        try:
            _settle_interrupted_reclaims(lock)
            return _remove_if_unchanged(lock, expected)
        finally:
            file_lock.release_lock(exclusion)


def _settle_interrupted_reclaims(lock: pathlib.Path) -> None:
    for leftover in lock.parent.glob(f"{lock.name}{_MOVED_INFIX}*"):
        with contextlib.suppress(OSError):
            os.link(leftover, lock)
        leftover.unlink(missing_ok=True)


def _remove_if_unchanged(lock: pathlib.Path, expected: _Key) -> bool:
    moved = lock.with_name(f"{lock.name}{_MOVED_INFIX}{os.getpid()}-{time.time_ns()}")
    try:
        os.rename(lock, moved)
    except OSError:
        return False
    try:
        if _stat_key(moved.stat()) == expected:
            moved.unlink()
            _remove_record(lock.parent, expected[0], expected[1])
            return True
        with contextlib.suppress(OSError):
            os.link(moved, lock)
        moved.unlink(missing_ok=True)
        return False
    except OSError:
        return False


def _alternates(directory: pathlib.Path) -> tuple[str, ...]:
    try:
        names = [path.name for path in directory.glob("update-dotfiles-index-*")]
        names += [path.name for path in directory.glob(f"*{_MOVED_INFIX}*")]
    except OSError:
        return ()
    return tuple(sorted(name for name in names if name not in {RECORD_NAME, RECLAIM_NAME}))


def _diagnose(lock: pathlib.Path, assessment: Assessment, waited: float) -> Diagnosis:
    try:
        modified: int | None = lock.stat().st_mtime_ns
    except OSError:
        modified = None
    return Diagnosis(lock, modified, waited, assessment, _alternates(lock.parent))


def _settle[T](
    lock: pathlib.Path, context: LockContext, wait_seconds: float, attempt: Callable[[], T | None], exclusion_dir: pathlib.Path
) -> T:
    started = time.monotonic()
    deadline = started + max(wait_seconds, 0.0)
    interval = POLL_INITIAL_SECONDS
    observed: _Key | None = None
    while True:
        result = attempt()
        if result is not None:
            return result
        assessment = assess(lock, context)
        if assessment.verdict == "gone":
            observed = None
            continue
        if assessment.reclaimable and assessment.key is not None and (assessment.immediate or observed == assessment.key):
            if _reclaim(lock, assessment.key, exclusion_dir):
                observed = None
                continue
            assessment = dataclasses.replace(assessment, verdict="reclaim-busy", reclaimable=False)
        observed = assessment.key if assessment.reclaimable else None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LockBusy(_diagnose(lock, assessment, time.monotonic() - started))
        time.sleep(min(interval, remaining))
        interval = min(interval * 2, POLL_MAX_SECONDS)


def wait_for_release[T](
    lock: pathlib.Path,
    cwd: pathlib.Path | str | None,
    *,
    wait_seconds: float,
    attempt: Callable[[], T | None],
    context: LockContext | None = None,
) -> T:
    started = time.monotonic()
    deadline = started + max(wait_seconds, 0.0)
    interval = POLL_INITIAL_SECONDS
    while True:
        result = attempt()
        if result is not None:
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            assessment = assess(lock, context or command_context(lock, cwd))
            if assessment.verdict == "gone" and (result := attempt()) is not None:
                return result
            raise LockBusy(_diagnose(lock, assessment, time.monotonic() - started))
        time.sleep(min(interval, remaining))
        interval = min(interval * 2, POLL_MAX_SECONDS)


def acquire(lock: pathlib.Path, *, index: pathlib.Path, context: LockContext, wait_seconds: float) -> os.stat_result:
    def attempt() -> os.stat_result | None:
        try:
            with lock.open("xb") as owned:
                return os.fstat(owned.fileno())
        except FileExistsError:
            return None

    identity = _settle(lock, context, wait_seconds, attempt, lock.parent)
    try:
        write_record(lock.parent, index, identity)
    except BaseException:
        release(lock, identity)
        raise
    return identity


def lock_wait_seconds(*limits: float | None) -> float:
    return max(0.0, min([DEFAULT_WAIT_SECONDS, *(value for value in limits if value is not None)]))


def _inside(lock: pathlib.Path, target: Target) -> bool:
    resolved = lock.parent.resolve() / lock.name
    return any(resolved.is_relative_to(base) for base in (target.git_dir, target.common_dir) if base is not None)


def _released(lock: pathlib.Path) -> Callable[[], bool | None]:
    return lambda: True if not os.path.lexists(lock) else None


def _quoted_locks(stderr: str, cwd: pathlib.Path | str | None) -> list[pathlib.Path]:
    base = pathlib.Path(cwd) if cwd is not None else pathlib.Path.cwd()
    return list(dict.fromkeys(base / match for match in _LOCK_PATH_PATTERN.findall(stderr)))


def remaining_locks(stderr: str, cwd: pathlib.Path | str | None) -> list[pathlib.Path]:
    return [path for path in _quoted_locks(stderr, cwd) if os.path.lexists(path)]


def recover_after_failure(
    stderr: str, cwd: pathlib.Path | str | None, *, wait_seconds: float, context: LockContext | None = None
) -> Recovery:
    candidates = _quoted_locks(stderr, cwd)
    if not candidates:
        return Recovery(False)
    # 作業ツリー内のユーザーのファイル（例: pathspecに指定した`foo.lock`）は、Gitのロックではないため回収しない。
    # pyfltr: allow-comment(判断の理由)
    target = resolve_target(cwd)
    if target is None:
        return Recovery(False)
    locks = [lock for lock in candidates if _inside(lock, target)]
    if not locks:
        return Recovery(False)
    deadline = time.monotonic() + max(wait_seconds, 0.0)
    # 失敗を調べる前に相手が放したロックも、放すのを待ったロックと同じく、やり直してよい。
    # pyfltr: allow-comment(判断の理由)
    for lock in locks:
        try:
            _settle(
                lock,
                context or command_context(lock, cwd),
                deadline - time.monotonic(),
                _released(lock),
                target.git_dir if lock.resolve() == target.git_dir / "index.lock" else target.common_dir or target.git_dir,
            )
        except LockBusy as busy:
            return Recovery(False, busy.diagnosis)
    return Recovery(True)
