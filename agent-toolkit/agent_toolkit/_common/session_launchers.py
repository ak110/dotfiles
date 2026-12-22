from __future__ import annotations

import contextvars
import json
import os
import pathlib
import re
import typing

lazy from agent_toolkit._common import agents_db, state_paths

LAUNCHER_KEY = "launcher_session_id"
"""sessionを作成した時点の委譲元sessionの識別子を保持する、登録簿のレコードの項目名。"""

START_OBSERVATION = contextvars.ContextVar[str | None]("start_observation", default=None)
START_OBSERVATION_KEY = "start_observation"


def valid_start_observation(value: object) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) else None


_SESSION_ID_PATTERN = re.compile(r"[0-9A-Za-z_-]+")


def registry_directory(state_root: pathlib.Path) -> pathlib.Path:
    return state_root / "agents-server" / "sessions"


def valid_launcher(value: object) -> str | None:
    return value if isinstance(value, str) and _SESSION_ID_PATTERN.fullmatch(value) else None


def read_launcher(path: pathlib.Path, *, load: typing.Callable[[pathlib.Path], typing.Any] | None = None) -> str | None:
    """`load`を渡すと、記録の読取をそれへ任せる（待機の周回で読み直しを省くコピーなど）。  pyfltr: allow-comment"""
    try:
        payload: typing.Any = json.loads(path.read_text(encoding="utf-8")) if load is None else load(path)
    except OSError, UnicodeError, json.JSONDecodeError:
        return None
    return valid_launcher(payload.get(LAUNCHER_KEY)) if isinstance(payload, dict) else None


def launcher_of(session_id: str, *, state_root: pathlib.Path | None = None) -> str | None:
    """どちらの側の担当でも、起動した会話を返す。  pyfltr: allow-comment"""
    root = state_paths.state_dir() if state_root is None else state_root
    if (launcher := read_launcher(registry_directory(root) / f"{session_id}.json")) is not None:
        return launcher
    if (agent_id := agents_db.seat(session_id, root)) is None or not agents_db.exists(root):
        return None
    with agents_db.connect(root) as connection:
        selected = agents_db.agent(connection, agent_id)
        return None if selected is None else valid_launcher(selected["launcher"])


def read_start_observation(path: pathlib.Path, launcher: str, cwd: str) -> str | None:
    """起動元と作業場所が一致する永続登録から起動識別子を読む。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeError, json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or data.get(LAUNCHER_KEY) != launcher or data.get("cwd") != cwd:
        return None
    return valid_start_observation(data.get(START_OBSERVATION_KEY))


def launcher_reader(state_root: pathlib.Path | None) -> typing.Callable[[str], str | None]:
    if state_root is None:
        return lambda _session_id: None
    # runnerで動く担当の会話は、登録簿でなくDBが起動元を持つ。  # pyfltr: allow-comment
    runner = {conversation: agent.launcher for agent in agents_db.launched(state_root) for conversation in agent.conversations}
    directory = registry_directory(state_root)
    try:
        # 列挙の途中で失敗しても、ディレクトリのハンドルをその場で閉じる。
        with os.scandir(directory) as entries:
            names = {entry.name for entry in entries}
    except OSError:
        names = set()

    def read(session_id: str) -> str | None:
        name = f"{session_id}.json"
        if not _SESSION_ID_PATTERN.fullmatch(session_id) or name not in names:
            return valid_launcher(runner.get(session_id))
        return read_launcher(directory / name)

    return read
