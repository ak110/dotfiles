from __future__ import annotations

import argparse
import os
import pathlib
import stat

import psutil

from agent_toolkit._atk.managed_temp import creation, paths, sweep
from agent_toolkit._atk.managed_temp.errors import ManagedTempError
from agent_toolkit._common import delegated_session, process_identity, session_activity
from agent_toolkit._common.next_action import for_error, with_next_action
from agent_toolkit._common.rejection import Check


def _owner(owner_pid: int | None) -> process_identity.ProcessIdentity:
    if owner_pid is None:
        # atk自身と起動用のシェルは直後に終わるため、作業を使い続ける対話CLI本体を所有者にする。
        # pyfltr: allow-comment(判断の理由)
        host = session_activity.host_process()
        if host is None:
            raise ValueError(
                Check.MISTAKE.explain("対話CLI本体を確認できない。作業を使い続けるプロセスを--owner-pidで指定する")
            )
        return host.identity
    if owner_pid <= 0 or owner_pid == os.getpid():
        raise ValueError(Check.MISTAKE.explain("このコマンドとは別に作業を実際に利用するプロセスのPIDを指定する"))
    process = psutil.Process(owner_pid)
    if process.username() != psutil.Process().username():
        raise ValueError(Check.MISTAKE.explain("同じOSアカウントで生存している作業プロセスのPIDを指定する"))
    return process_identity.ProcessIdentity.capture(process)


def _mark(directory: pathlib.Path, owner_pid: int | None) -> None:
    session_id = delegated_session.current_conversation_session_id(os.environ)
    session = creation.find_session_temp(session_id) if session_id else None
    if (
        session is None
        or not directory.is_absolute()
        or directory.parent != session
        or directory.name in {".", ".."}
        or sweep.pressure_reserved(directory.name)
        or directory.name.casefold().startswith(sweep.PYTEST_WORK_PREFIX)
    ):
        raise ValueError(
            Check.MISTAKE.explain("現会話のmanaged-temp直下に新設した、保存資料・pytest用ではない作業ディレクトリを指定する")
        )
    directory = paths.contained_target(directory)
    metadata = directory.lstat()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or paths.is_link(metadata)
        or (os.name == "posix" and (metadata.st_uid != os.geteuid() or metadata.st_mode & 0o077))
    ):
        raise ValueError(Check.MISTAKE.explain(f"自分専用の通常ディレクトリを指定する: {directory}"))
    with os.scandir(directory) as children:
        if next(children, None) is not None:
            raise ValueError(Check.MISTAKE.explain(f"作成直後の空の作業ディレクトリを指定する: {directory}"))
    owner = _owner(owner_pid)
    if not owner.exists():
        raise ValueError(Check.MISTAKE.explain("生存している作業プロセスを所有者に指定する"))
    if not os.path.samestat(metadata, directory.lstat()):
        raise ValueError(Check.OWNER.explain(f"作業ディレクトリが置き換わった: {directory}"))
    with (directory / sweep.WORK_OWNER_FILE).open("x", encoding="ascii") as marker:
        marker.write(sweep.owner_token(owner))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="atk run-script work-dir",
        description="現在のセッションで作った作業用ディレクトリに、利用するプロセスを所有者として記録する。",
    )
    parser.add_argument(
        "directory", type=pathlib.Path, metavar="DIR", help="印を付ける、現在のセッションで作った作業用ディレクトリの絶対パス。"
    )
    parser.add_argument(
        "--owner-pid", type=int, help="作業の利用期間を通して生きる実プロセスのPID。省略すると祖先の対話CLI本体。"
    )
    args = parser.parse_args(argv)
    try:
        _mark(args.directory, args.owner_pid)
    except (ManagedTempError, OSError, psutil.Error, ValueError) as error:
        parser.exit(
            2,
            with_next_action(
                f"作業用ディレクトリをマークできない: {error}", for_error(error, hint="パスと作業の所有プロセスも確かめる")
            )
            + "\n",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
