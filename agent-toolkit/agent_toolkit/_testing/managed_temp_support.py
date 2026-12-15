from __future__ import annotations

import subprocess
import sys
import types

import pytest

from agent_toolkit._atk import managed_temp as subject
from agent_toolkit._atk.managed_temp import creation as managed_temp_creation
from agent_toolkit._atk.managed_temp import ownership as managed_temp_ownership
from agent_toolkit._atk.managed_temp import paths as managed_temp_paths
from agent_toolkit._atk.managed_temp import removal as managed_temp_removal
from agent_toolkit._atk.managed_temp import sweep as managed_temp_sweep

MANAGED_TEMP_MODULES = (managed_temp_paths, managed_temp_creation, managed_temp_removal, managed_temp_sweep)
"""managed-tempのサブモジュール。差し替える名前を束縛しうる全モジュール。"""


def setattr_in_managed_temp_modules(monkeypatch: pytest.MonkeyPatch, name: str, value: object) -> None:
    targets: list[types.ModuleType] = [module for module in MANAGED_TEMP_MODULES if name in vars(module)]
    if hasattr(subject, name):
        targets.append(subject)
    assert targets, f"managed-tempのどのモジュールも{name}を持たない"
    for module in targets:
        monkeypatch.setattr(module, name, value)


def ended_owner_token(monkeypatch: pytest.MonkeyPatch) -> str:
    """終了したプロセスを所有者とするトークンを返し、その所有者を試験の間は死亡と判定させる。  pyfltr: allow-comment

    OSはPIDを再利用し、開始識別子はWindowsでは得られない（`process_identity.start_id`が`None`）。
    終了したプロセスのPIDだけでは、同じPIDの別プロセスが動くと所有者が生存と判定される
    （2026-12-15、Windowsの並列実行で所有者の終了した領域が回収されずに残った）。
    このトークンに限って`ownership.owner_alive`を死亡と答えさせ、他のトークンの判定は変えない。
    """
    with subprocess.Popen([sys.executable, "-c", "pass"]) as owner:
        owner.wait(timeout=10)
    token = f"{owner.pid} "
    judged = managed_temp_ownership.owner_alive

    def owner_alive(value: str) -> bool:
        return False if value.strip() == token.strip() else judged(value)

    monkeypatch.setattr(managed_temp_ownership, "owner_alive", owner_alive)
    return token
