"""記録の実行で子孫のPythonが読み、起動した子を試験の起動記録へ書く。  pyfltr: allow-comment

testscopeの`sitecustomize`と同じく、本ファイルが隠す次の`sitecustomize`へ続ける。
"""

import os
import sys

_here = os.path.dirname(os.path.abspath(__file__))


def _start() -> None:
    directory = os.environ.get("DOTFILES_IMPACT_LAUNCHES")
    if not directory:
        return
    # 子が後で自分の`agent_toolkit`を読めるよう、パッケージとしてではなくファイルから読む。  pyfltr: allow-comment
    import importlib.util  # noqa: PLC0415

    spec = importlib.util.spec_from_file_location(
        "_dotfiles_impact_launches", os.path.join(os.path.dirname(_here), "impact_launches.py")
    )
    if spec is None or spec.loader is None:
        return
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.start_descendant(directory)


_start()

_module = sys.modules.pop("sitecustomize", None)
_saved = list(sys.path)
sys.path[:] = [path for path in sys.path if os.path.abspath(path or ".") != _here]
try:
    import sitecustomize  # noqa: F401  # ty: ignore[import-not-found]  # pylint: disable=unused-import
except ImportError:
    if _module is not None:
        sys.modules["sitecustomize"] = _module
finally:
    sys.path[:] = _saved
