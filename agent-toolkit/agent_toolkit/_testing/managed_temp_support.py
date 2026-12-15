from __future__ import annotations

import subprocess
import sys
import types

import psutil
import pytest

from agent_toolkit._atk import managed_temp as subject
from agent_toolkit._atk.managed_temp import creation as managed_temp_creation
from agent_toolkit._atk.managed_temp import paths as managed_temp_paths
from agent_toolkit._atk.managed_temp import removal as managed_temp_removal
from agent_toolkit._atk.managed_temp import sweep as managed_temp_sweep
from agent_toolkit._common import process_identity

MANAGED_TEMP_MODULES = (managed_temp_paths, managed_temp_creation, managed_temp_removal, managed_temp_sweep)
"""managed-tempのサブモジュール。差し替える名前を束縛しうる全モジュール。"""


def setattr_in_managed_temp_modules(monkeypatch: pytest.MonkeyPatch, name: str, value: object) -> None:
    targets: list[types.ModuleType] = [module for module in MANAGED_TEMP_MODULES if name in vars(module)]
    if hasattr(subject, name):
        targets.append(subject)
    assert targets, f"managed-tempのどのモジュールも{name}を持たない"
    for module in targets:
        monkeypatch.setattr(module, name, value)


def ended_owner_token() -> str:
    """終了したプロセスを所有者とする、開始識別子付きの所有者トークンを返す。  pyfltr: allow-comment

    開始識別子の無いトークンは、同じPIDのプロセスが動いていれば生存と判定される。
    WindowsはPIDをすぐ再利用するため、終了したプロセスのPIDだけでは「死んだ所有者」にならないことがある
    （2026-12-15、Windowsの並列実行で所有者の終了した領域が回収されずに残った）。
    """
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as owner:
        token = managed_temp_sweep.owner_token(process_identity.ProcessIdentity.capture(psutil.Process(owner.pid)))
        owner.communicate(timeout=10)
    return token
