"""単独実行のスクリプトをimportしただけでは、試験のプロセスの`sys.path`を変えないことを検証する。  pyfltr: allow-comment

探索パスの追加は直接実行時（`__main__`）だけに限り、importした試験の後続へ探索パスを残さない。
"""

import json
import pathlib
import subprocess
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent
_TARGETS = (
    "libexec/update_dotfiles.py",
    "libexec/update_dotfiles_job.py",
    "libexec/update_dotfiles_stash.py",
    "scripts/check_update_dotfiles_diagnostics.py",
    "scripts/check_update_dotfiles_upgrade.py",
    "scripts/gen_completions.py",
    "scripts/sync_codex_agents.py",
)
_PROBE = """
import importlib.util, json, pathlib, sys
target = pathlib.Path(sys.argv[1])
root = pathlib.Path(sys.argv[2])
sys.path[:0] = [str(target.parent), str(root), str(root / "agent-toolkit")]
before = list(sys.path)
spec = importlib.util.spec_from_file_location(target.stem, target)
module = importlib.util.module_from_spec(spec)
sys.modules[target.stem] = module
spec.loader.exec_module(module)
print(json.dumps([item for item in sys.path if item not in before or sys.path.count(item) > before.count(item)]))
"""


@pytest.mark.parametrize("target", _TARGETS)
def test_import_does_not_extend_sys_path(target: str) -> None:
    # importの解決に要る探索パスを先に足し、importが同じ要素を重ねて足す場合も検出する。  pyfltr: allow-comment
    result = subprocess.run(
        [sys.executable, "-c", _PROBE, str(_ROOT / target), str(_ROOT)],
        cwd=_ROOT,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.splitlines()[-1]) == []
