from __future__ import annotations

import pathlib

from agent_toolkit._common import storage_locations

PRIVATE_NOTES_ENV = storage_locations.PRIVATE_NOTES_ENV


def default_private_notes(home: pathlib.Path | None = None) -> pathlib.Path:
    return storage_locations.private_notes_dir(home)


def implicit_private_notes(home: pathlib.Path | None = None) -> pathlib.Path:
    return storage_locations.implicit_private_notes_dir(home)


def private_notes_override() -> str | None:
    return storage_locations.private_notes_override()
