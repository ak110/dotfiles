"""シェルのhookは毎回ここを通るため、記録がない時はディレクトリの有無を見るだけで終える。
消費はファイルの削除で行い、同じ記録を2つのプロセスが使えないようにする。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import contextlib
import hashlib
import pathlib
import secrets
import time
from collections.abc import Iterable, Iterator

from agent_toolkit._common import state_paths

# 確認を出した時刻から数えるため、離席したユーザーが戻って答えるまでの時間を含める。 pyfltr: allow-comment(判断の理由)
VALID_SECONDS = 24 * 3600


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


def discard(session_id: str, actor: str) -> None:
    """同じ主体の次のコマンドは、前の確認の答えが出た後に始まる。残っている記録は、断られたか使われなかったものである。
    pyfltr: allow-comment(判断の理由)
    """
    owner = [_digest(session_id), _digest(actor)]
    for path, parts, fresh in _records():
        if parts[:2] == owner or not fresh:
            path.unlink(missing_ok=True)


def record(session_id: str, actor: str, fingerprints: Iterable[str]) -> None:
    directory = _directory()
    directory.mkdir(parents=True, exist_ok=True)
    for fingerprint in fingerprints:
        (directory / f"{_digest(session_id)}.{_digest(actor)}.{fingerprint}.{secrets.token_hex(4)}").touch()


def consume(session_id: str, fingerprint: str) -> bool:
    for path, parts, fresh in _records():
        if fresh and parts[0] == _digest(session_id) and parts[2:3] == [fingerprint]:
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            return True
    return False
