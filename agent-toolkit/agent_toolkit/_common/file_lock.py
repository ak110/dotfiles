"""Claude Code agent-toolkit: ファイルロック・ログローテーションの共通ヘルパー。

`_common/session_state.py`のセッション状態排他ロックと`_hooks/stop_session.py`の常時ログローテーションが
同一実装を個別に持っていたため、本モジュールへ集約する。
POSIX/NT両対応のロック取得・解放と、サイズ超過時の1世代ローテーションを提供する。
"""

from __future__ import annotations

import contextlib
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO

PLAN_LOCK_IGNORE_PATTERN = "/plans/**/*.lock"
"""計画保存先リポジトリでagent-toolkitの管理ロックを除外するパターン。

`ensure_plan_lock_ignored`が受理するロックはリポジトリroot直下の`plans/`配下に限るため、
除外範囲も同じ範囲へ合わせる。書き込み先はGit common directory配下の`info/exclude`であり、
Gitの版管理の対象外にある。除外設定はユーザーのcloneごとに閉じ、他のcloneとは共有されない。
"""

_GITIGNORE_UPDATE_LOCK = "agent-toolkit-plan-lock-gitignore.lock"

_WINDOWS_LOCK_TIMEOUT_SECONDS = 60.0
"""Windows向けのブロッキングロック取得を打ち切る待機時間（秒）。

待機ありの取得を使う消費側は、セッション状態の更新、ログの追記、計画ファイルの作成、
レビュー指摘管理表の更新など、いずれも単一のファイル操作の区間だけロックを保持する。
正常な競合で取得できる時間を上回る値を選び、保持側が終了しない状態だけを打ち切る。
"""

_WINDOWS_LOCK_POLL_INTERVAL_SECONDS = 0.1
"""Windows向けのブロッキングロック取得で、失敗した取得の後に待つ時間（秒）。

`msvcrt.locking`の`LK_LOCK`は取得できない場合に内部で再試行してから`OSError`を送出するため、
この値は再試行の間隔を支配しない。取得が即座に失敗する場合の密な再試行だけを避ける。
"""


def ensure_plan_lock_ignored(lock_path: Path) -> bool:
    """`plans/`配下の管理ロックをリポジトリの`info/exclude`へ追加する。

    Gitリポジトリ外または`plans/`外のロックは変更しない。
    変更した場合だけ真を返す。
    版管理の対象外である`info/exclude`へ書くため、除外の保証が
    commitとpushを伴わない。既に`.gitignore`へ同じパターンを持つcloneでも、
    その行は除去せずそのまま残す。
    """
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
    """計画ロックを含むGitリポジトリrootと管理ディレクトリを返す。"""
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
    """ファイルハンドル`fh`へ排他ロックを取得する。

    POSIXは`fcntl.flock`、Windowsは`msvcrt.locking`を使う。
    `blocking`を省略するか`True`にすると、ロックを取得できるまで待機する。
    Windowsでは待機に上限があり、上限を超えた場合はロック対象と経過時間を持つ`OSError`を送出する。
    `blocking=False`時は即時取得できない場合に`OSError`を送出する。
    いずれの`OSError`も送出時点でロックを取得していないため、呼び出し側は`release_lock`を呼ばない。
    """
    _acquire_lock_impl(fh, blocking=blocking)


def release_lock(fh: IO) -> None:
    """`acquire_lock`で取得したロックを解放する。解放失敗はベストエフォートで無視する。"""
    _release_lock_impl(fh)


def still_at(fh: IO, path: Path) -> bool:
    """開いたロックファイルが、今も`path`にあるかを返す。  pyfltr: allow-comment

    ディレクトリごと消された後に取ったロックは、同じパスを開く他のプロセスと排他にならない。
    取得後に偽なら、ロックを解放して開き直す。
    """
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
    """`attempt`が成功するまで再試行し、`timeout`を超えた時点で`OSError`を送出する。

    送出する`OSError`のメッセージへ`target`と経過秒数を加える。
    待機している主体が、どの対象をどれだけ待って打ち切ったかを例外だけから観測できるようにする。
    `attempt`は取得に成功した場合に戻り、取得できない場合に`OSError`を送出する呼び出しとする。
    `monotonic`と`sleep`は、実時間の経過を待たずに上限の動作を検証するための差し替え点とする。
    """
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
    """`fh`のロックの取得を`deadline`（`time.monotonic`の時刻）まで試み、取れなければ`OSError`を送出する。

    競合がなければ時刻を読まずに取得する。  pyfltr: allow-comment
    """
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
    """待機の上限を超えた取得の`OSError`へ、対象と経過時間を加えたものを返す。"""
    context = f"lock target={target or 'unknown'}, elapsed={elapsed:.1f}s"
    if error.errno is None:
        return OSError(f"{error}; {context}")
    return OSError(error.errno, f"{error.strerror or error}; {context}")


def lock_target(fh: IO) -> str:
    """ロック対象を識別できる表現を返す。

    ファイル名を持たないハンドルでは、そのハンドルを識別できる代替の表現を返す。
    """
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
    """兄弟ロックファイルの排他下で1世代ローテーションと1行追記を行う。

    ロックファイルはログ本体とinodeを分離するため削除しない。
    ディレクトリ作成・ローテーション・追記の失敗は、ログ利用側の処理を妨げないよう無視する。
    """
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
        """Windows: バイト範囲ロックを取得する。

        `blocking=True`時、空ファイルでも`LK_LOCK`はブロッキング取得可能。
        `LK_LOCK`は最大10秒で再試行する仕様のため、長時間の競合に備えてOSError時は再試行する。
        再試行は`_WINDOWS_LOCK_TIMEOUT_SECONDS`を上限とし、超えた場合は`OSError`を呼び出し側へ返す。
        この`OSError`はロック対象と経過時間を持つ。
        `blocking=False`時は`LK_NBLCK`で即時判定し、取得不能なら`OSError`を送出する。
        """
        fh.seek(0)
        if not blocking:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
            return

        def _lock_once() -> None:
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)  # type: ignore[attr-defined]

        acquire_with_deadline(
            _lock_once,
            timeout=_WINDOWS_LOCK_TIMEOUT_SECONDS,
            poll_interval=_WINDOWS_LOCK_POLL_INTERVAL_SECONDS,
            target=lock_target(fh),
        )

    def _release_lock_impl(fh: IO) -> None:
        """Windows: バイト範囲ロックを解放する。"""
        fh.seek(0)
        with contextlib.suppress(OSError):
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]

else:
    import fcntl

    def _acquire_lock_impl(fh: IO, *, blocking: bool) -> None:
        """POSIX: ファイル全体への排他ロックを取得する。"""
        flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        fcntl.flock(fh.fileno(), flags)

    def _release_lock_impl(fh: IO) -> None:
        """POSIX: ファイル全体への排他ロックを解放する。"""
        with contextlib.suppress(OSError):
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
