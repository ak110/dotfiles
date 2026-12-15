from __future__ import annotations

import contextlib
import itertools
import os
import re
import subprocess
import sys
from collections.abc import Generator
from pathlib import Path

import psutil

from agent_toolkit._common import process_identity, process_tree, windows_job

_RECOVERY_SECONDS = 40
_JANITOR_ENTRY = (
    "import pathlib, sys; sys.stdin.buffer.read(); "
    "from agent_toolkit._testing import service_lifetime; "
    "service_lifetime._recover(pathlib.Path(sys.argv[1]))"
)


@contextlib.contextmanager
def guard(state_base: Path) -> Generator[None]:
    with subprocess.Popen(
        [sys.executable, "-c", _JANITOR_ENTRY, str(state_base.resolve())],
        stdin=subprocess.PIPE,
        close_fds=True,
        start_new_session=os.name != "nt",
        creationflags=windows_job.HIDDEN_DETACHED_CREATIONFLAGS if os.name == "nt" else 0,
    ) as janitor:
        assert janitor.stdin is not None
        try:
            yield
        finally:
            janitor.stdin.close()
            try:
                status = janitor.wait(timeout=_RECOVERY_SECONDS)
            except subprocess.TimeoutExpired:
                janitor.kill()
                raise
            assert status == 0, f"試験用サービスの回収に失敗: {state_base} (終了コード: {status})"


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


def _targets(state_base: Path) -> list[tuple[int, psutil.Process, process_identity.ProcessIdentity]]:
    services = state_base / "agent-toolkit" / "services"
    services_text = str(services)
    state_variable = "LOCALAPPDATA" if os.name == "nt" else "XDG_STATE_HOME"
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
            elif any(Path(arg).name == "agents_server_mcp.py" for arg in arguments[1:]) and process.environ().get(
                state_variable
            ) == str(state_base):
                priority = 0
            if priority is not None and process.status() not in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}:
                found.append((priority, process, process_identity.ProcessIdentity.capture(process)))
        except psutil.NoSuchProcess, psutil.AccessDenied:
            continue
    return sorted(found, key=lambda target: target[0])


def _recover(state_base: Path) -> None:
    initial = _targets(state_base)
    if not initial:
        return
    # pyfltr: allow-comment 転送側とランチャーを先に止め、後続の走査で直前に起動されたサービス本体も検出する。
    for priority in range(3):
        with process_tree.ProcessIdentityPins() as pins:
            owned = []
            candidates = initial if priority == 0 else _targets(state_base)
            for order, process, identity in candidates:
                if order != priority:
                    continue
                try:
                    if not identity.matches(process):
                        continue
                except psutil.NoSuchProcess:
                    continue
                if not pins.retain(process):
                    raise RuntimeError(f"試験用サービスの世代を保持できない: {identity}")
                owned.append(process)
            if owned:
                result = process_tree.stop_tree(None, known=owned, pins=pins)
                if result.residual or result.unresolved:
                    raise RuntimeError(result.descriptions())
    remaining = _targets(state_base)
    assert not remaining, f"回収後も試験用サービスが残っている: {[identity for _, _, identity in remaining]}"


if __name__ == "__main__":
    sys.stdin.buffer.read()
    _recover(Path(sys.argv[1]))
