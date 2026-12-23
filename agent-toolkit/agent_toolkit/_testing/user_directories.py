import pathlib

import pytest

from agent_toolkit._common import storage_locations


def replace_user_directories(monkeypatch: pytest.MonkeyPatch, **directories: pathlib.Path) -> None:
    original = storage_locations._platform_directory
    monkeypatch.setattr(
        storage_locations, "_platform_directory", lambda kind, app_name: directories.get(kind) or original(kind, app_name)
    )
