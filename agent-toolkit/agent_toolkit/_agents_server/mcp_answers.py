"""MCPの接続時の応答（初期化とツールの一覧）を、ツールの実装を読み込まずに返すための保存。  pyfltr: allow-comment

ホストは会話を開くたびに初期化と一覧を求めるので、応答を配布物の中身ごとに残し、中継が次から直接返す。
応答は、コード、依存の固定内容、委譲先の会話か、要求の内容だけで決まる。どれかが違えば別の鍵になり、古い応答は返らない。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import sys
from collections.abc import Iterator, Mapping
from typing import Any

from agent_toolkit._common import atomic_file, delegated_session, state_paths

METHODS = frozenset({"initialize", "server/discover", "tools/list"})
_NAME = "mcp-answers.json"
_ENTRIES = 24


class Answers:
    def __init__(self, root: pathlib.Path, environment: Mapping[str, str], path: pathlib.Path | None = None) -> None:
        self._root = root
        self._delegated = delegated_session.is_delegated(environment)
        self._path = state_paths.state_dir() / _NAME if path is None else path

    def key(self, message: Mapping[str, Any]) -> str | None:
        """保存の対象の要求なら、今の配布物での鍵を返す。配布物を読めない時はNoneを返す。  pyfltr: allow-comment"""
        if message.get("method") not in METHODS:
            return None
        try:
            code = sorted(_files(str(self._root / "agent_toolkit")))
            lock = (self._root / "scripts" / "launch.py.lock").read_text(encoding="utf-8")
        except OSError:
            return None
        parts = [str(self._root), sys.version, code, lock, self._delegated, message["method"], message.get("params")]
        return hashlib.sha256(json.dumps(parts, sort_keys=True).encode("utf-8")).hexdigest()

    def find(self, key: str) -> dict[str, Any] | None:
        found = self._read().get(key)
        return found if isinstance(found, dict) else None

    def save(self, key: str, result: Mapping[str, Any]) -> None:
        saved = self._read()
        saved.pop(key, None)
        saved[key] = dict(result)
        # 書けなければ、次の会話もツールの実装を読み込むだけである。  # pyfltr: allow-comment
        with contextlib.suppress(OSError):
            atomic_file.atomic_write(self._path, json.dumps(dict(list(saved.items())[-_ENTRIES:]), ensure_ascii=False))

    def _read(self) -> dict[str, Any]:
        try:
            saved = json.loads(self._path.read_bytes())
        except OSError, ValueError:
            return {}
        return saved if isinstance(saved, dict) else {}


def _files(directory: str) -> Iterator[tuple[str, int, int, int]]:
    with os.scandir(directory) as listed:
        for entry in listed:
            if entry.is_dir(follow_symlinks=False):
                yield from _files(entry.path)
            elif entry.name.endswith(".py") and not entry.name.endswith("_test.py"):
                metadata = entry.stat()
                yield entry.path, metadata.st_ino, metadata.st_mtime_ns, metadata.st_size
