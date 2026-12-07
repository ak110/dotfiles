"""managed-tempの領域とその直下に置く所有の印（作成したプロセスの識別）の記録と判定。  pyfltr: allow-comment"""

from __future__ import annotations

import os
import pathlib
import stat

import psutil

from agent_toolkit._atk.managed_temp import paths
from agent_toolkit._common import process_identity

OWNER_FILE = ".owner-process"
"""作成プロセスの識別を記録するファイル名。

長時間書き込まない実行中の領域を、最終更新の猶予だけでは使用中と区別できないため残す。
pyfltr: allow-comment
"""
WORK_OWNER_FILE = ".work-dir-owner"


def owner_token(identity: process_identity.ProcessIdentity | None = None) -> str:
    if identity is None:
        return f"{os.getpid()} {process_identity.start_id(psutil.Process()) or ''}"
    return f"{identity.pid} {identity.start_id or ''}"


def owner_alive(token: str) -> bool:
    pid_text, _, saved_id = token.strip().partition(" ")
    try:
        pid = int(pid_text)
        if not 0 < pid <= 2**31 - 1:
            return True
        if saved_id:
            process_identity.ProcessIdentity.parse({"pid": pid, "create_time": 1.0, "start_id": saved_id})
        process = psutil.Process(pid)
        observed_id = process_identity.start_id(process) if saved_id else None
        return (
            process.is_running()
            and process.status() not in {psutil.STATUS_DEAD, psutil.STATUS_ZOMBIE}
            and (not saved_id or observed_id is None or observed_id == saved_id)
        )
    except psutil.NoSuchProcess:
        return False
    except ValueError, psutil.Error, OSError:
        return True


def marked_owner_alive(area: pathlib.Path, filename: str = OWNER_FILE) -> bool | None:
    marker = area / filename
    try:
        metadata = marker.lstat()
        if not stat.S_ISREG(metadata.st_mode) or paths.is_link(metadata):
            return True
        return owner_alive(marker.read_text(encoding="ascii"))
    except FileNotFoundError:
        return None
    except OSError, UnicodeError:
        return True
