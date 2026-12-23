"""共有の管理サービスと担当を、process-loopの停止対象から分け、担当のCPUの重みを下げる。  pyfltr: allow-comment"""

import pathlib
import sys

UNIT = "atk-process-loop.service"
SCOPE = ("systemd-run", "--user", "--scope", "--collect", "--quiet", "--")
AGENT_WEIGHT = "CPUWeight=20"
AGENT_SLICE = "app-atkagents.slice"
AGENT_SCOPE = (*SCOPE[:-1], f"--slice={AGENT_SLICE}", f"--property={AGENT_WEIGHT}", "--")
"""担当1人を動かすscope。オーケストレーターには使わない。  pyfltr: allow-comment

全員を1つのsliceに入れるのは、人数が増えても、担当の合計の重みをサービス1つ分（100）に収めるためである。
"""
SCOPE_FAILURE = "agents-server-scope-failed"


def in_service(pid: int) -> bool:
    return _inside(pid, UNIT)


def in_agent_scope(pid: int) -> bool:
    return _inside(pid, AGENT_SLICE)


def _inside(pid: int, unit: str) -> bool:
    if not sys.platform.startswith("linux"):
        return False
    try:
        text = pathlib.Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8")
    except OSError:
        return False
    return any(unit in line.split("/") for line in text.splitlines())


def members(group: str) -> set[int]:
    """旧世代の子が親から離れていても、所属が残る間は停止の範囲を広げない。  pyfltr: allow-comment"""
    path = pathlib.PurePosixPath(group)
    if not path.is_absolute() or path.name != UNIT or ".." in path.parts:
        raise ValueError("サービスのcgroupを確認できません")
    directory = pathlib.Path("/sys/fs/cgroup").joinpath(*path.parts[1:])
    try:
        children = list(directory.iterdir())
    except FileNotFoundError:
        if not directory.parent.is_dir():
            raise
        return set()
    if any(child.is_dir() for child in children):
        raise ValueError("サービスの下に別のcgroupがあります")
    return {int(pid) for pid in (directory / "cgroup.procs").read_text(encoding="ascii").split()}
