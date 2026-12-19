"""managed-tempのディレクトリと、会話ごとのセッションのmanaged-tempの作成・解決。

作成した領域は登録簿や管理情報を持たず、一時root直下の実体だけで管理する。
回収は作成者の明示回収と、`sweep`の期限による自動回収が担う。
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import stat

from agent_toolkit._atk.managed_temp import paths
from agent_toolkit._atk.managed_temp.errors import ManagedTempError
from agent_toolkit._common import delegated_session, private_directory
from agent_toolkit._common.rejection import Check

SESSION_TEMP_PREFIX = "session"
"""会話ごとに再利用するセッションのmanaged-tempの接頭辞。

フックとagents_serverの双方が同じ領域を求めるため、両者が読み込む下位の層にあるこのモジュールで定義する。
"""

READER_MATERIALS_PREFIX = "reader-materials"
"""agents_serverがreader-fit-reviewの比較資料を保存するmanaged-tempの接頭辞。

保存した成果物のコピーを担当が読む操作をフックが見分けるため、両者が読み込むこのモジュールで定義する。
pyfltr: allow-comment
"""


def create_managed_temp(prefix: str) -> pathlib.Path:
    paths.require_valid_prefix(prefix)
    root = paths.temp_root()
    try:
        return private_directory.make_temporary(root, f"{prefix}-")
    except OSError as error:
        raise ManagedTempError(f"一時ディレクトリを作成できない: {root}: {error}") from error


def session_temp_path(session_id: str) -> pathlib.Path:
    digest = hashlib.sha256(session_id.encode()).hexdigest()[:16]
    return paths.temp_root_path() / f"{SESSION_TEMP_PREFIX}-{digest}"


def _usable_directory(path: pathlib.Path) -> bool:
    if path.parent != paths.temp_root_path():
        return False
    try:
        metadata = path.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(metadata.st_mode) or paths.is_link(metadata):
        return False
    return os.name != "posix" or metadata.st_uid == os.geteuid()


def _legacy_session_temp(session_id: str) -> pathlib.Path | None:
    reference = paths.state_root_path() / ".sessions" / hashlib.sha256(session_id.encode()).hexdigest()
    try:
        record = json.loads(reference.read_text(encoding="utf-8"))
    except OSError, UnicodeError, ValueError:
        return None
    if not isinstance(record, dict) or not isinstance(record.get("path"), str):
        return None
    path = pathlib.Path(record["path"])
    return path if path.is_absolute() and _usable_directory(path) else None


def find_session_temp(session_id: str) -> pathlib.Path | None:
    legacy = _legacy_session_temp(session_id)
    if legacy is not None:
        return legacy
    path = session_temp_path(session_id)
    return path if _usable_directory(path) else None


def resolve_session_temp(session_id: str) -> pathlib.Path:
    legacy = _legacy_session_temp(session_id)
    if legacy is not None:
        return legacy
    path = session_temp_path(session_id)
    paths.temp_root()
    try:
        path.mkdir(mode=private_directory.MODE, exist_ok=True)
    except OSError as error:
        raise ManagedTempError(f"セッションのmanaged-tempを作成できない: {path}: {error}") from error
    if not _usable_directory(path):
        raise ManagedTempError(
            Check.OWNER.explain(f"セッションのmanaged-tempが自分所有の通常ディレクトリではない: {path}"),
            next_action=ManagedTempError.PERMISSION_NEXT_ACTION,
        )
    return path


def create_session_temp(prefix: str, session_root: pathlib.Path | str) -> pathlib.Path:
    paths.require_valid_prefix(prefix)
    root = paths.contained_target(session_root)
    try:
        return private_directory.make_temporary(root, f"{prefix}-")
    except OSError as error:
        raise ManagedTempError(f"セッション内の作業ディレクトリを作成できない: {root}: {error}") from error


def create_output_temp(prefix: str) -> pathlib.Path:
    session_id = delegated_session.current_conversation_session_id(os.environ)
    if session_id:
        return create_session_temp(prefix, resolve_session_temp(session_id))
    return create_managed_temp(prefix)
