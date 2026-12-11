"""エージェントのcommitの開始前に、同じ作業ツリーで稼働中の自分の委譲先を検出する。  pyfltr: allow-comment

commitのpre-commit hook（prekなど）は未stageの変更を退避し、hookの間だけ作業ツリーをindexの内容へ戻す。
同じ作業ツリーで稼働中の委譲先は、その間に古い内容で試験やアプリを動かし、偽の失敗になる。
止めるのは、commitする会話の子孫だと共有状態の親子関係で確かめられた、稼働中（turnの実行中）の委譲先だけとする。
共有状態の全体か一部を読めない時と、commitする会話を識別できないか親子関係へ対応付けられないときは止めずに警告する。
止めると、委譲先であるレーン担当の自分のcommitまで止まり、元の害より重くなるためである。

2026-12-10、レーン担当が実装担当の稼働中に同じ作業ツリーでcommitし、実装担当の試験と配備が古い内容を読んだ。
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
from collections.abc import Mapping

from agent_toolkit._common import session_layout, session_registry

_SESSION_ENVS = ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID")
_CHAIN_LIMIT = 32


@dataclasses.dataclass(frozen=True)
class Finding:
    blocking: tuple[tuple[str, str], ...] = ()
    warning: str | None = None


def _parent(session_id: str, directory: pathlib.Path) -> str | None:
    try:
        payload = json.loads((directory / f"{session_id}.json").read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    parent = payload.get("launcher_session_id") if isinstance(payload, dict) else None
    return parent if isinstance(parent, str) and parent else None


def _chain(session_id: str, directory: pathlib.Path) -> list[str]:
    chain = [session_id]
    while len(chain) < _CHAIN_LIMIT and (parent := _parent(chain[-1], directory)) is not None and parent not in chain:
        chain.append(parent)
    return chain


def _inside(cwd: pathlib.Path, top: pathlib.Path) -> bool:
    """作業場所が作業ツリーの中にあり、入れ子の別の作業ツリー（下位の`.git`）に属さないかを返す。  pyfltr: allow-comment"""
    if not cwd.is_relative_to(top):
        return False
    return not any(
        (directory / ".git").exists() for directory in (cwd, *cwd.parents) if directory != top and directory.is_relative_to(top)
    )


def _own_state(own: str, directory: pathlib.Path) -> session_registry.Resolution | None:
    """commitする会話の記録がなければNone、あれば読めたかを含む解決の状態を返す。  pyfltr: allow-comment"""
    if not (directory / f"{own}.json").exists():
        return None
    try:
        return session_registry.resolve(own).state
    except OSError:
        return session_registry.Resolution.UNREADABLE


def inspect(worktree: pathlib.Path, environment: Mapping[str, str]) -> Finding:
    """作業ツリー`worktree`で稼働中の、commitする会話の委譲先（子孫）を返す。  pyfltr: allow-comment"""
    own = next((value for name in _SESSION_ENVS if (value := environment.get(name))), None)
    top = worktree.resolve()
    try:
        directory = session_registry.registry_directory()
        candidates = []
        unreadable = []
        for path in directory.glob("*.json"):
            if path.stem == own or not session_layout.valid_session_id(path.stem):
                continue
            resolution = session_registry.resolve(path.stem)
            if resolution.state is session_registry.Resolution.UNREADABLE:
                unreadable.append(path.stem)
                continue
            info = resolution.resume_info
            if resolution.state is not session_registry.Resolution.RUNNING or info is None or not info.cwd:
                continue
            if _inside(pathlib.Path(info.cwd).resolve(), top):
                candidates.append((path.stem, info.launch_info.label or ""))
    except OSError as error:
        return Finding(warning=f"委譲先の共有状態を読めないため、同じ作業ツリーで稼働中の委譲先を確かめていません: {error}")
    unreadable_warning = (
        "委譲先の共有状態の一部を読めないため、その会話が同じ作業ツリーで稼働中の委譲先かを確かめていません: "
        + ", ".join(sorted(unreadable))
        if unreadable
        else None
    )
    if not candidates:
        return Finding(warning=unreadable_warning)
    if own is None:
        return Finding(
            warning="commitする会話を識別できないため、同じ作業ツリーで稼働中の委譲先が自分の委譲先かを確かめていません: "
            + ", ".join(session for session, _label in candidates)
        )
    chains = {session: _chain(session, directory) for session, _label in candidates}
    blocking = tuple((session, label) for session, label in candidates if own in chains[session][1:])
    if blocking or any(own in chain for chain in chains.values()):
        return Finding(blocking=blocking, warning=unreadable_warning)
    own_state = _own_state(own, directory)
    if own_state is session_registry.Resolution.UNREADABLE:
        return Finding(
            warning=f"commitする会話（{own}）の共有状態を読めないため、"
            "同じ作業ツリーで稼働中の次の会話が自分の委譲先かを確かめていません: "
            + ", ".join(session for session, _label in candidates)
        )
    if own_state is not None:
        return Finding(warning=unreadable_warning)
    return Finding(
        warning=f"commitする会話（{own}）を共有状態の親子関係へ対応付けられないため、"
        "同じ作業ツリーで稼働中の次の会話が自分の委譲先かを確かめていません: "
        + ", ".join(session for session, _label in candidates)
    )
