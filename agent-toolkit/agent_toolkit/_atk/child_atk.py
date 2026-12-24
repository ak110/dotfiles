"""自分と同じ配布物のatkを、子プロセスとして呼ぶ引数を組み立てる。  pyfltr: allow-comment"""

from __future__ import annotations

import pathlib
import sys
from collections.abc import Sequence

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[2]


def argv(args: Sequence[str]) -> list[str]:
    # 子がシグナルで落ちた時、落ちた位置を標準エラーへ残す。  pyfltr: allow-comment
    return [sys.executable, "-X", "faulthandler", "-m", "agent_toolkit.atk", *args]
