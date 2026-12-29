"""シェルのフックは毎回ここを通るため、記録がない時はディレクトリの有無を見るだけで終える。
消費はファイルの削除で行い、同じ記録を2つのプロセスが使えないようにする。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import pathlib
import secrets
import time
from collections.abc import Iterable, Iterator

from agent_toolkit._common import state_paths

# 確認を出した時刻から数えるため、離席したユーザーが戻って答えるまでの時間を含める。 pyfltr: allow-comment(判断の理由)
VALID_SECONDS = 24 * 3600
CONFIRMATION_ENV = "AGENT_TOOLKIT_CHANGE_ID"


def _directory() -> pathlib.Path:
    return state_paths.state_dir() / "config-confirmations"


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def _records() -> Iterator[tuple[pathlib.Path, list[str], bool]]:
    try:
        paths = list(_directory().iterdir())
    except FileNotFoundError:
        return
    for path in paths:
        with contextlib.suppress(FileNotFoundError):
            yield path, path.name.split("."), time.time() - path.stat().st_mtime <= VALID_SECONDS


def discard(session_id: str, actor: str, tool_use_id: str) -> None:
    owner = [_digest(session_id), _digest(actor), _digest(tool_use_id)]
    for path, parts, fresh in _records():
        if not fresh or parts[:3] == owner:
            path.unlink(missing_ok=True)


def record(session_id: str, actor: str, tool_use_id: str, fingerprints: Iterable[str]) -> str:
    directory = _directory()
    directory.mkdir(parents=True, exist_ok=True)
    # 手動拒否では終了イベントが届かない。許可されたシェルだけが受け取る値で照合する。 pyfltr: allow-comment(外部制約)
    confirmation = secrets.token_hex(16)
    for index, fingerprint in enumerate(fingerprints):
        name = f"{_digest(session_id)}.{_digest(actor)}.{_digest(tool_use_id)}.{_digest(confirmation)}.{fingerprint}.{index}"
        (directory / name).touch()
    return confirmation


def consume(session_id: str, fingerprint: str) -> bool:
    if not (confirmation := os.environ.get(CONFIRMATION_ENV)):
        return False
    for path, parts, fresh in _records():
        if fresh and parts[0] == _digest(session_id) and parts[3:5] == [_digest(confirmation), fingerprint]:
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            return True
    return False
