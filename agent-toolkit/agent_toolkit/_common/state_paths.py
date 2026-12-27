from __future__ import annotations

import pathlib

from agent_toolkit._common import storage_locations


def state_dir(*, os_name: str | None = None) -> pathlib.Path:
    return storage_locations.state_dir(os_name=os_name)


def lock_dir() -> pathlib.Path:
    """agents_serverの待機のロック（`agents-server/wait-locks/`）は共有状態の登録と組で働くため、本ディレクトリ
    を使わない。 pyfltr: allow-comment(判断の理由)
    """
    return state_dir() / "locks"


def nested_launch_cache_directory() -> pathlib.Path:
    return state_dir() / "nested-agent-launches"
