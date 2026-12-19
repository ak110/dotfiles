from __future__ import annotations

import contextlib
import json
import logging
import os
import pathlib
from typing import Any

from agent_toolkit._agents_server.shared_layout import valid_session_id, wait_targets_directory
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.rejection import Check

_VALIDATED: dict[pathlib.Path, dict[str, int]] = {}
"""登録簿のディレクトリごとに、内容を検証済みの登録のファイル名とinode。

登録は`atomic_write`で置き換えるためinodeが変わり、変わった登録だけを読み直せる。  pyfltr: allow-comment
"""


def read_wait_targets(
    root_session_id: str,
    owner_status_file: str,
    state_root: pathlib.Path | None = None,
) -> tuple[set[str], str | None]:
    """未回収の待機対象を返し、破損した登録は解放して理由を返す。

    内容は前回の読み取りから置き換わった（inodeが変わった）登録だけを検証し直す。
    待機は数秒ごとに登録を読み直すため、全登録を毎回読むと仕事が対象数に比例する。  pyfltr: allow-comment
    """
    directory = wait_targets_directory(root_session_id, owner_status_file, state_root)
    try:
        with os.scandir(directory) as listing:
            entries = list(listing)
    except FileNotFoundError:
        _VALIDATED.pop(directory, None)
        return set(), None
    except OSError as exc:
        return set(), str(exc)
    known = _VALIDATED.get(directory, {})
    validated: dict[str, int] = {}
    retained: set[str] = set()
    for entry in entries:
        path = pathlib.Path(entry.path)
        if path.suffix != ".json" or not entry.is_file() or not valid_session_id(path.stem):
            continue
        inode = entry.inode()
        if known.get(entry.name) != inode:
            try:
                payload: Any = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)
                return set(), f"{path}: {exc}"
            if not isinstance(payload, dict) or payload != {"version": 1, "session_id": path.stem}:
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)
                return set(), f"{path}: 必須項目が不正です"
        validated[entry.name] = inode
        retained.add(path.stem)
    _VALIDATED[directory] = validated
    return retained, None


def retain_wait_targets(
    root_session_id: str,
    owner_status_file: str,
    session_ids: list[str],
    state_root: pathlib.Path | None = None,
) -> None:
    """待機対象を再発行後も復元できるよう書込主体の登録簿へ残す。"""
    if not session_ids:
        return
    directory = wait_targets_directory(root_session_id, owner_status_file, state_root)
    for session_id in session_ids:
        if not valid_session_id(session_id):
            raise ValueError(Check.MISTAKE.explain(f"invalid session_id: {session_id}"))
        atomic_write(
            directory / f"{session_id}.json",
            json.dumps({"version": 1, "session_id": session_id}, ensure_ascii=False) + "\n",
        )


def release_wait_target(
    root_session_id: str,
    owner_status_file: str,
    session_id: str,
    state_root: pathlib.Path | None = None,
) -> None:
    """回収または明示破棄したsessionを待機対象登録簿から除く。"""
    if not valid_session_id(session_id):
        raise ValueError(Check.MISTAKE.explain(f"invalid session_id: {session_id}"))
    directory = wait_targets_directory(root_session_id, owner_status_file, state_root)
    (directory / f"{session_id}.json").unlink(missing_ok=True)
    if directory.exists() and not any(directory.iterdir()):
        with contextlib.suppress(OSError):
            directory.rmdir()


_LOG = logging.getLogger("agent-toolkit.agents-server.status-file")


def active_targets(root_session_id: str, owner_status_file: str, state_root: pathlib.Path | None = None) -> set[str]:
    """同じ書込主体の`atk agents wait`が実行中なら、その待機対象の登録を返す。

    実行中でなければ空集合を返す。  pyfltr: allow-comment
    """
    from agent_toolkit._agents_server.shared_layout import status_directory  # noqa: PLC0415
    from agent_toolkit._common import file_lock  # noqa: PLC0415

    path = status_directory(root_session_id, state_root) / "wait-locks" / f"{owner_status_file}.lock"
    try:
        with path.open("r+b") as handle:
            try:
                file_lock.acquire_lock(handle, blocking=False)
            except OSError:
                return read_wait_targets(root_session_id, owner_status_file, state_root)[0]
            file_lock.release_lock(handle)
    except FileNotFoundError:
        pass
    return set()
