"""保存先（状態の領域）を指定して、その保存先の管理サービスと転送側だけを見つけて止める。  pyfltr: allow-comment

試験の後始末と、managed-tempの掃引が同じ判定を使う。
"""

from __future__ import annotations

import itertools
import os
import re
from collections.abc import Mapping
from pathlib import Path

import psutil

from agent_toolkit._common import process_identity, process_tree, storage_locations


def _serves(arguments: list[str], services: Path) -> bool:
    """スクリプトかサービスのモジュールが、直後の引数に`services`直下の名前空間を受け取ったか。  pyfltr: allow-comment

    旧世代を動かす試験用スクリプトも対象にし、名前空間を別の位置に持つ試験の起動元は対象にしない。
    """
    return any(
        (program.endswith(".py") or program == "agent_toolkit._agents_server.service")
        and Path(namespace).parent == services
        and re.fullmatch(r"agents-server(?:-elevated|-standard)?(?:-isolated-[0-9a-f]{64})?", Path(namespace).name)
        for program, namespace in itertools.pairwise(arguments)
    )


def _state_base(environment: Mapping[str, str]) -> str | None:
    if root := environment.get(storage_locations.STORAGE_ROOT_ENV):
        return str(Path(root) / "state")
    return environment.get("LOCALAPPDATA" if os.name == "nt" else "XDG_STATE_HOME")


def targets(state_base: Path) -> list[tuple[int, psutil.Process, process_identity.ProcessIdentity]]:
    services = state_base / "agent-toolkit" / "services"
    services_text = str(services)
    found = []
    for listed in psutil.process_iter():
        try:
            process = psutil.Process(listed.pid)
            arguments = process.cmdline()
            if not arguments or not any(services_text in arg or "agents_server_mcp.py" in arg for arg in arguments):
                continue
            priority: int | None = None
            if _serves(arguments, services):
                priority = 1 if "--agents-service" in arguments else 2
            elif any(Path(arg).name == "agents_server_mcp.py" for arg in arguments[1:]) and _state_base(
                process.environ()
            ) == str(state_base):
                priority = 0
            if priority is not None and process.status() not in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}:
                found.append((priority, process, process_identity.ProcessIdentity.capture(process)))
        except psutil.NoSuchProcess, psutil.AccessDenied:
            continue
    return sorted(found, key=lambda target: target[0])


def stop(state_base: Path) -> None:
    """`state_base`を状態の保存先にする管理サービスと転送側を、子孫ごと止める。  pyfltr: allow-comment

    止めたことを確かめられなければ`RuntimeError`を送出する。
    """
    initial = targets(state_base)
    if not initial:
        return
    # pyfltr: allow-comment 転送側とランチャーを先に止め、後続の走査で直前に起動されたサービス本体も検出する。
    for priority in range(3):
        with process_tree.ProcessIdentityPins() as pins:
            owned = []
            candidates = initial if priority == 0 else targets(state_base)
            for order, process, identity in candidates:
                if order != priority:
                    continue
                try:
                    if not identity.matches(process):
                        continue
                except psutil.NoSuchProcess:
                    continue
                if not pins.retain(process):
                    raise RuntimeError(f"管理サービスの世代を保持できない: {identity}")
                owned.append(process)
            if owned:
                result = process_tree.stop_tree(None, known=owned, pins=pins)
                if result.residual or result.unresolved:
                    raise RuntimeError(result.descriptions())
    remaining = targets(state_base)
    if remaining:
        raise RuntimeError(f"回収後も管理サービスが残っている: {[identity for _, _, identity in remaining]}")
