from __future__ import annotations

import pathlib

from agent_toolkit._common import storage_locations

PRIVATE_NOTES_ENV = storage_locations.PRIVATE_NOTES_ENV
"""private-notesの位置を指定する環境変数の名前。"""


def default_private_notes(home: pathlib.Path | None = None) -> pathlib.Path:
    return storage_locations.private_notes_dir(home)


def implicit_private_notes(home: pathlib.Path | None = None) -> pathlib.Path:
    return storage_locations.implicit_private_notes_dir(home)


def private_notes_override() -> str | None:
    """`AGENT_TOOLKIT_PRIVATE_NOTES`が空でなければその値を返す。"""
    return storage_locations.private_notes_override()
