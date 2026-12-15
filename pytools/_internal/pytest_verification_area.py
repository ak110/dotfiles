import os
import pathlib
import stat
from collections.abc import Iterable

from agent_toolkit._atk import managed_temp
from agent_toolkit._atk.managed_temp import paths, sweep
from agent_toolkit._common import delegated_session

PREFIX = sweep.PYTEST_WORK_PREFIX
OPTION = "--basetemp"


def basetemps(argv: Iterable[str]) -> list[str]:
    values: list[str] = []
    tokens = iter(argv)
    for token in tokens:
        if token == "--":
            break
        name, separator, value = token.partition("=")
        if name == OPTION:
            values.append(value if separator else next(tokens, ""))
    return values


def reserved(path: str) -> bool:
    return any(part.casefold().startswith(PREFIX) for part in pathlib.Path(path).parts[-2:])


def fixtures(value: str) -> pathlib.Path:
    path = pathlib.Path(value)
    session_id = delegated_session.current_conversation_session_id(os.environ)
    session = managed_temp.find_session_temp(session_id) if session_id else None
    parent = path.parent
    if (
        session is None
        or not path.is_absolute()
        or path.name != "fixtures"
        or parent.parent != session
        or not parent.name.startswith(PREFIX)
        or parent.name == PREFIX
    ):
        raise ValueError("--basetempは現セッションに新設したpytest-verification-*直下のfixturesを指定する")
    try:
        if paths.is_link(paths.temp_root_path().lstat()):
            raise ValueError("--basetempの一時rootがリンクを経由する")
        path = paths.contained_target(path)
        metadata = parent.lstat()
    except (OSError, managed_temp.ManagedTempError) as error:
        raise ValueError(f"--basetempの親が存在しないかリンクを経由する: {path}") from error
    if not stat.S_ISDIR(metadata.st_mode) or (
        os.name == "posix" and (metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077)
    ):
        raise ValueError(f"--basetempの親が自分専用の通常ディレクトリでない: {parent}")
    return path


def require_unused(path: pathlib.Path) -> None:
    with os.scandir(path.parent) as children:
        if next(children, None) is not None:
            raise ValueError(f"--basetempの親は空の専用領域を使う: {path.parent}")


def claim(path: pathlib.Path) -> None:
    require_unused(path)
    # 同じ空の親を並行して指定しても、pytestがfixturesを初期化できるのは一方だけにする。pyfltr: allow-comment
    with (path.parent / sweep.OWNER_FILE).open("x", encoding="ascii") as stream:
        stream.write(sweep.owner_token())
