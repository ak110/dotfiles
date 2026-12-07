"""agent-toolkitの状態ディレクトリと、その配下に置くロックファイルのディレクトリの解決。  pyfltr: allow-comment

状態ファイルを書く処理と読む処理（hook、`atk`、agents_server、`atk serve`のSSH先のヘルパー）が同じ位置を得るため、
解決の規則と、実ユーザーの位置への解決を拒否する条件は`storage_locations.state_dir`に置く。
"""

from __future__ import annotations

import pathlib

from agent_toolkit._common import storage_locations


def state_dir(*, os_name: str | None = None) -> pathlib.Path:
    return storage_locations.state_dir(os_name=os_name)


def lock_dir() -> pathlib.Path:
    """複数のプロセスが排他に使うロックファイルを置くディレクトリ（状態ディレクトリ配下の`locks/`）を返す。

    agents_serverの待機のロック（`agents-server/wait-locks/`）は共有状態の登録と組で働くため、本ディレクトリを使わない。
    """
    return state_dir() / "locks"
