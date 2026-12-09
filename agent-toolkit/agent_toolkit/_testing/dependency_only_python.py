"""依存だけを読め、`agent_toolkit`を読めないPython（配布物の共有依存環境と同じ形）を試験用に作る。  pyfltr: allow-comment

開発用の環境は編集可能インストールの`.pth`で`agent_toolkit`を読めるため、そのPythonで子を起動すると
配布rootを`sys.path`へ入れ忘れた失敗が隠れる。
"""

from __future__ import annotations

import pathlib
import sys
import venv

from agent_toolkit._common import plugin_environment


def create(directory: pathlib.Path) -> pathlib.Path:
    """`directory`へ仮想環境を作り、そのPythonのパスを返す。  pyfltr: allow-comment

    `.pth`に並べたディレクトリの中の`.pth`は処理されないので、開発用の環境の依存のディレクトリだけを読める。
    """
    venv.EnvBuilder(with_pip=False).create(directory)
    sites = [entry for entry in sys.path if pathlib.Path(entry).name == "site-packages"]
    (site,) = [path for path in directory.rglob("site-packages") if path.is_dir()]
    (site / "dependencies.pth").write_text("\n".join(sites) + "\n", encoding="utf-8")
    return plugin_environment.python_path(directory)
