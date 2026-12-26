"""子のPythonへ`agent_toolkit`の在りかを引数で渡す。

環境変数`PYTHONPATH`は担当のシェルや検証まで受け継がれ、別のバージョンのコードを読ませるため使わない。
起動の行を呼ぶ側が持つので、別の世代の配布物も、起動の後に消えた配布物の持ち主も、同じ形で起動できる。
依存の導入前にも使うため、標準ライブラリだけに依存する。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import os
import pathlib
import sys
from collections.abc import Sequence

# `__file__`は、本体が終わった後の後始末でも、正規の起動と単発の`python -c`を見分けられるようにする。
# pyfltr: allow-comment(判断の理由)
_BOOTSTRAP = (
    "import os, runpy, sys; root, target = sys.argv.pop(1), sys.argv.pop(1); __file__ = os.path.join(root, 'agent_toolkit'); "
    "script = target.endswith('.py'); sys.path[:0] = [os.path.dirname(target), root] if script else [root]; "
    "runpy.run_path(target, run_name='__main__') if script else runpy.run_module(target, run_name='__main__', alter_sys=True)"
)
ISOLATED = ("-I",)
"""ユーザーの環境変数と作業領域のモジュールも読ませない起動の指定。 pyfltr: allow-comment(判断の理由)"""


def command(
    root: pathlib.Path,
    target: str | os.PathLike[str],
    *arguments: str,
    python: str | os.PathLike[str] | None = None,
    options: Sequence[str] = (),
) -> list[str]:
    return [
        os.fspath(python or sys.executable),
        *("-P", *options),
        *("-c", _BOOTSTRAP),
        *(str(root), os.fspath(target)),
        *arguments,
    ]


def launched_root(argv: Sequence[str], module: str) -> pathlib.Path | None:
    for index, argument in enumerate(argv):
        if argument == module and index >= 3 and argv[index - 3] == "-c":
            return pathlib.Path(argv[index - 1])
    return None
