"""管理サービスの生存を、PID・ネットワークの名前空間に依存しない印で判定する。  pyfltr: allow-comment

管理サービスの受付記録は状態ディレクトリにあり、名前空間の違うプロセス（Claude CodeのBashのサンドボックスなど）とも共有される。
記録のプロセス識別子（`<pid>:<開始時刻>`）は書いたプロセスの名前空間での値で、別の名前空間の`/proc`では確かめられない。
管理サービスは状態ディレクトリの`alive/`に識別子ごとのファイルを置き、寿命の間そのファイルの排他ロックを保持する。
ロックは同じファイルを開くすべてのプロセスから確かめられるため、`/proc`で確かめられない識別子も、ロックを取れるかで生存を判定できる。

印を置かない旧版の管理サービスと、Windows（名前空間がなく、従来の判定で十分）は印を持たず、従来の判定だけに従う。
判定に使う状態ディレクトリは、管理サービスと転送側がそれぞれ`register`で登録する。

2026-12-10、別の名前空間で動いた`update-dotfiles`の起動確認が、生きている常駐を終了と判定して受付を上書きした。
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import pathlib
from collections.abc import Generator
from threading import Lock

if os.name != "nt":
    import fcntl

_DIRECTORY_NAME = "alive"
_directories: set[pathlib.Path] = set()
_directories_lock = Lock()


def marker(directory: pathlib.Path, identity: str) -> pathlib.Path:
    return directory / _DIRECTORY_NAME / f"{hashlib.sha256(identity.encode('utf-8')).hexdigest()}.lock"


def register(directory: pathlib.Path) -> None:
    """`held`が印を探す状態ディレクトリを加える。  pyfltr: allow-comment"""
    with _directories_lock:
        _directories.add(directory)


@contextlib.contextmanager
def hold(directory: pathlib.Path, identity: str) -> Generator[None]:
    """自分の識別子の印を作り、文脈の間だけ排他ロックを保持する。  pyfltr: allow-comment

    受付記録を書く前に保持を始める。記録を読んで判定する側は、印がなければ従来の判定に戻るためである。
    """
    if os.name == "nt":
        yield
        return
    path = marker(directory, identity)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        register(directory)
        try:
            yield
        finally:
            path.unlink(missing_ok=True)


def held(identity: object) -> bool:
    """登録した状態ディレクトリのどれかで、識別子の印のロックを生きたプロセスが保持しているかを返す。  pyfltr: allow-comment"""
    if os.name == "nt" or not isinstance(identity, str) or not identity:
        return False
    with _directories_lock:
        directories = tuple(_directories)
    return _held_in(directories, identity)


def held_in_namespace(directory: pathlib.Path, identity: str) -> bool:
    """指定した管理領域で、その起動単位の生存印を保持しているかを返す。  pyfltr: allow-comment"""
    return os.name != "nt" and _held_in((directory,), identity, strict=True)


def owner_held(state_root: pathlib.Path, pid: int, start_id: str | None) -> bool:
    """登録簿を読むだけのCLIでも、未登録の管理領域の生存印を確かめる。 pyfltr: allow-comment"""
    if not isinstance(start_id, str) or not start_id.startswith("linux:"):
        return False
    return _held_in(service_directories(state_root), f"{pid}:{start_id.rsplit(':', 1)[-1]}")


def service_directories(state_root: pathlib.Path) -> tuple[pathlib.Path, ...]:
    try:
        return tuple(path for path in (state_root / "services").iterdir() if path.name.startswith("agents-server"))
    except FileNotFoundError:
        return ()


def _held_in(directories: tuple[pathlib.Path, ...], identity: str, *, strict: bool = False) -> bool:
    for directory in directories:
        try:
            handle = marker(directory, identity).open("rb")
        except FileNotFoundError:
            continue
        except OSError:
            if strict:
                raise
            continue
        with handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            except OSError:
                if strict:
                    raise
                continue
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    return False
