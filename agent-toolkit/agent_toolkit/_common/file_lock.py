from __future__ import annotations

import contextlib
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO

PLAN_LOCK_IGNORE_PATTERN = "/plans/**/*.lock"

_GITIGNORE_UPDATE_LOCK = "agent-toolkit-plan-lock-gitignore.lock"

_WINDOWS_LOCK_TIMEOUT_SECONDS = 60.0
"""待機ありの取得を使う消費側は、セッション状態の更新、ログの追記、計画ファイルの作成、レビュー指摘管理表の更新など、い
ずれも単一のファイル操作の区間だけロックを保持する。
正常な競合で取得できる時間を上回る値を選び、保持側が終了しない状態だけを打ち切る。
pyfltr: allow-comment(判断の理由)
"""

_WINDOWS_LOCK_POLL_INTERVAL_SECONDS = 0.02
"""Windows向けのブロッキングロック取得を試し直す間隔（秒）。

待つ指定の`LK_LOCK`は1秒ごとにしか試し直さず、数ミリ秒で空くロックでも約1秒待つため、使わない。
並列のhookは、共有の状態と記録のロックを毎回取る。 pyfltr: allow-comment(外部制約)
"""


def ensure_plan_lock_ignored(lock_path: Path) -> bool:
    resolved_lock = lock_path.expanduser().resolve(strict=False)
    repository = _repository_for_plan_lock(resolved_lock)
    if repository is None:
        return False
    _, git_directory = repository
    exclude_path = _git_common_directory(git_directory) / "info" / "exclude"
    pattern = PLAN_LOCK_IGNORE_PATTERN.encode("utf-8")
    update_lock = git_directory / _GITIGNORE_UPDATE_LOCK
    with update_lock.open("a+", encoding="utf-8") as lock_file:
        acquire_lock(lock_file)
        try:
            current = exclude_path.read_bytes() if exclude_path.exists() else b""
            if pattern in current.splitlines():
                return False
            separator = b"" if not current or current.endswith((b"\n", b"\r")) else b"\n"
            exclude_path.parent.mkdir(parents=True, exist_ok=True)
            exclude_path.write_bytes(current + separator + pattern + b"\n")
            return True
        finally:
            release_lock(lock_file)


def _git_common_directory(git_directory: Path) -> Path:
    try:
        raw = (git_directory / "commondir").read_text(encoding="utf-8").strip()
    except OSError, UnicodeError:
        return git_directory
    if not raw:
        return git_directory
    common = Path(raw)
    if not common.is_absolute():
        common = git_directory / common
    return common.resolve(strict=False)


def _repository_for_plan_lock(lock_path: Path) -> tuple[Path, Path] | None:
    for candidate in lock_path.parents:
        git_directory = _resolve_git_directory(candidate)
        if git_directory is None:
            continue
        relative = lock_path.relative_to(candidate)
        if relative.parts and relative.parts[0] == "plans" and lock_path.name.endswith(".lock"):
            return candidate, git_directory
        return None
    return None


def _resolve_git_directory(root: Path) -> Path | None:
    dot_git = root / ".git"
    if dot_git.is_dir():
        return dot_git
    if not dot_git.is_file():
        return None
    try:
        marker, raw_path = dot_git.read_text(encoding="utf-8").strip().split(":", maxsplit=1)
    except OSError, UnicodeError, ValueError:
        return None
    if marker != "gitdir":
        return None
    git_directory = Path(raw_path.strip())
    if not git_directory.is_absolute():
        git_directory = root / git_directory
    resolved = git_directory.resolve(strict=False)
    return resolved if resolved.is_dir() else None


def acquire_lock(fh: IO, *, blocking: bool = True) -> None:
    _acquire_lock_impl(fh, blocking=blocking)


def release_lock(fh: IO) -> None:
    _release_lock_impl(fh)


def still_at(fh: IO, path: Path) -> bool:
    try:
        return os.path.samestat(os.fstat(fh.fileno()), os.stat(path))
    except FileNotFoundError:
        return False


def acquire_with_deadline(
    attempt: Callable[[], None],
    *,
    timeout: float,
    poll_interval: float,
    target: str = "",
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    started = monotonic()
    deadline = started + timeout
    while True:
        try:
            attempt()
            return
        except OSError as error:
            now = monotonic()
            if now >= deadline:
                raise _timeout_error(error, target=target, elapsed=now - started) from error
            sleep(poll_interval)


def acquire_until(fh: IO, deadline: float, *, target: str = "", poll_interval: float = 0.05) -> None:
    try:
        acquire_lock(fh, blocking=False)
    except OSError:
        acquire_with_deadline(
            lambda: acquire_lock(fh, blocking=False),
            timeout=max(0.0, deadline - time.monotonic()),
            poll_interval=poll_interval,
            target=target,
        )


def _timeout_error(error: OSError, *, target: str, elapsed: float) -> OSError:
    context = f"lock target={target or 'unknown'}, elapsed={elapsed:.1f}s"
    if error.errno is None:
        return OSError(f"{error}; {context}")
    return OSError(error.errno, f"{error.strerror or error}; {context}")


def lock_target(fh: IO) -> str:
    name = getattr(fh, "name", None)
    if isinstance(name, str) and name:
        return name
    with contextlib.suppress(OSError, ValueError):
        return f"fd={fh.fileno()}"
    return "unknown"


def rotate_if_needed(path: Path, max_bytes: int, generations: int = 1) -> None:
    if generations != 1:
        raise NotImplementedError("generations>1は未対応")
    try:
        size = path.stat().st_size
    except OSError:
        return
    if size <= max_bytes:
        return
    path.replace(path.with_suffix(path.suffix + ".1"))


def locked_rotate_and_append(path: Path, line: str, max_bytes: int) -> None:
    """ロックファイルはログ本体とinodeを分離するため削除しない。 pyfltr: allow-comment(判断の理由)"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.with_name(path.name + ".lock")
        with lock_path.open("a+", encoding="utf-8") as lock_file:
            acquire_lock(lock_file)
            try:
                rotate_if_needed(path, max_bytes)
                with path.open("a", encoding="utf-8") as log_file:
                    log_file.write(line)
            finally:
                release_lock(lock_file)
    except OSError:
        pass


if os.name == "nt":
    import msvcrt  # type: ignore[import-not-found]

    def _acquire_lock_impl(fh: IO, *, blocking: bool) -> None:
        fh.seek(0)

        def _lock_once() -> None:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]

        if not blocking:
            _lock_once()
            return
        acquire_with_deadline(
            _lock_once,
            timeout=_WINDOWS_LOCK_TIMEOUT_SECONDS,
            poll_interval=_WINDOWS_LOCK_POLL_INTERVAL_SECONDS,
            target=lock_target(fh),
        )

    def _release_lock_impl(fh: IO) -> None:
        fh.seek(0)
        with contextlib.suppress(OSError):
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]

else:
    import fcntl

    def _acquire_lock_impl(fh: IO, *, blocking: bool) -> None:
        flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        fcntl.flock(fh.fileno(), flags)

    def _release_lock_impl(fh: IO) -> None:
        with contextlib.suppress(OSError):
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
