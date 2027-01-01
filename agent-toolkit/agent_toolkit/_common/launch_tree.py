"""担当のIDは会話のIDと別で、CLIからの起動は会話の記録に決まった形で残らないため、親子は担当のDBから引く。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import collections
import logging
import pathlib
import sqlite3
import threading
from collections.abc import Iterable, Sequence
from typing import NamedTuple

from agent_toolkit._common import agents_db_reads, agents_db_storage, session_ids

logger = logging.getLogger(__name__)


class LaunchedAgent(NamedTuple):
    agent_id: str
    created_at: str
    conversations: tuple[str, ...]
    starts: tuple[str, ...]
    """担当を作った時刻と、交代の会話が始まった時刻。 pyfltr: allow-comment(判断の理由)"""


class LaunchTree:
    def __init__(self, places: Sequence[agents_db_reads.LaunchPlace]) -> None:
        conversations = {place.agent_id: place.conversations for place in places}
        seats = {conversation: place.agent_id for place in places for conversation, _opened in place.conversations}
        self._agents = frozenset(conversations)
        self._parents: dict[str, str] = {}
        self._children: dict[str, list[LaunchedAgent]] = collections.defaultdict(list)
        for place in places:
            parent = _launching_conversation(place, seats, conversations)
            if parent is None:
                continue
            own = tuple(conversation for conversation, _opened in place.conversations)
            replaced = tuple(opened for _conversation, opened in place.conversations[1:] if opened)
            starts = (place.created_at, *replaced)
            self._children[parent].append(LaunchedAgent(place.agent_id, place.created_at, own, starts))
            self._parents.update(dict.fromkeys((place.agent_id, *own), parent))

    def decides(self, identifier: str) -> bool:
        """記録に出るIDの親がDBから決まるか。引き取られた担当は、元の起動元の記録にもIDが残る。
        pyfltr: allow-comment(判断の理由)
        """
        return identifier in self._agents or identifier in self._parents

    def parent(self, identifier: str) -> str | None:
        return self._parents.get(identifier)

    def children(self, conversation: str) -> Sequence[LaunchedAgent]:
        return self._children.get(conversation, ())


def launched_conversations(tree: LaunchTree | None, conversations: Iterable[str]) -> tuple[str, ...] | None:
    if tree is None:
        return None
    return tuple(
        sorted({child for parent in conversations for launched in tree.children(parent) for child in launched.conversations})
    )


def child_references(tree: LaunchTree | None, conversation: str, recorded: Iterable[tuple[str, int]]) -> list[tuple[str, int]]:
    """会話が起動した会話のIDと、記録に起動の結果が残る行（なければ0）。

    記録にだけ残るIDは、保持期間を過ぎた担当か、担当のIDができる前の会話で、記録のとおりに返す。
    pyfltr: allow-comment(判断の理由)
    """
    if tree is None:
        return list(recorded)
    lines: dict[str, int] = {}
    for child, line in recorded:
        lines.setdefault(child, line)
    launched = [
        (child, lines.get(agent.agent_id, lines.get(child, 0)))
        for agent in tree.children(conversation)
        for child in agent.conversations
    ]
    return [*launched, *(item for item in lines.items() if not tree.decides(item[0]))]


def may_resolve(identifier: str) -> bool:
    """未解決のIDが、会話の記録とDBの親子が変わらないまま後から解決し得るか。

    保持期間を過ぎてDBから消えた担当は戻らない。 pyfltr: allow-comment(判断の理由)
    """
    return not session_ids.is_agent_id(identifier)


def _launching_conversation(
    place: agents_db_reads.LaunchPlace,
    seats: dict[str, str],
    conversations: dict[str, tuple[tuple[str, str], ...]],
) -> str | None:
    """起動した会話を1つだけ返す。複数を返すと、子の費用が2つの家族に入る。

    オーケストレーターが起動した担当の`launcher`はスーパーバイザーのため、実際の起動元を先に見る。
    `launcher`は、起動を手伝うプログラムの会話や、引き取った後の会話のことがあり、会話が複数ある起動元では時刻で決める。
    pyfltr: allow-comment(判断の理由)
    """
    launcher = place.rerun_caller or place.launcher
    if place.rerun_caller is not None:
        owner = place.rerun_caller if session_ids.is_agent_id(place.rerun_caller) else seats.get(place.rerun_caller)
    else:
        owner = place.parent_id or seats.get(place.launcher or "")
    held = conversations.get(owner or "", ())
    if not held:
        return place.launcher if session_ids.is_agent_id(launcher) else launcher
    if started := [conversation for conversation, opened in held if opened <= place.created_at]:
        return started[-1]
    known = [conversation for conversation, _opened in held]
    return launcher if launcher in known else known[0]


class _Cached(NamedTuple):
    path: pathlib.Path
    marks: tuple[object, ...]
    tree: LaunchTree


_cached: _Cached | None = None
"""変化は、親子を決める列の中身で見分ける。

更新時刻はext3などで1秒刻みになり、読んだ直後の引き取りを見逃して、古い親子を返し続けた。
接続を開いたまま`PRAGMA data_version`で見分ければ約0.02ミリ秒で済むが、WindowsではDBを消せなくなる。
2026年12月25日のeuryaleの1,705件のDBでは、中身の照合は約5ミリ秒、毎回の読み直しは約50ミリ秒かかった。
pyfltr: allow-comment(判断の理由)
"""
_lock = threading.Lock()


def _read(path: pathlib.Path, state_root: pathlib.Path | None) -> LaunchTree | None:
    global _cached
    # 読む間のコミットを次の呼び出しで見つけるため、照合する値を先に読む。 pyfltr: allow-comment(判断の理由)
    marks = agents_db_reads.launch_marks(state_root)
    if marks is not None and _cached is not None and (_cached.path, _cached.marks) == (path, marks):
        return _cached.tree
    places = None if marks is None else agents_db_reads.launch_places(state_root)
    if marks is None or places is None:
        _cached = None
        return None
    _cached = _Cached(path, marks, LaunchTree(places))
    return _cached.tree


def current(state_root: pathlib.Path | None = None) -> LaunchTree | None:
    """DBがないか読めなければ`None`を返す。呼び出し側は、起動の記録がある会話の子を未解決として示す。

    費用の保存を会話ごとに照合するため、DBが変わらない間は読み直さない。 pyfltr: allow-comment(判断の理由)
    """
    path = agents_db_storage.database_path(state_root)
    try:
        with _lock:
            return _read(path, state_root)
    except (OSError, sqlite3.Error) as error:
        logger.warning(
            "担当のDBを読めないため、起動した担当を会話の家族に含めずに続けます: %s: %s。DBの読取・書込権限を確認してください",
            path,
            error,
        )
        return None
