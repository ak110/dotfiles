from __future__ import annotations

import json
import os
import pathlib

from agent_toolkit._common import state_paths


def forget_own_use(root: pathlib.Path) -> None:
    """配布物を使った別のプロセスが終わった状態を、試験のプロセスが残した使用記録を消して作る。
    pyfltr: allow-comment(判断の理由)
    """
    for record in (state_paths.state_dir() / "plugin-root-leases").glob(f"*-{os.getpid()}.json"):
        if json.loads(record.read_text(encoding="utf-8"))["path"] == str(root.parent):
            record.unlink()
