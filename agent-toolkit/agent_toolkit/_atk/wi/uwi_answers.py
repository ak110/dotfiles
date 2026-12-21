"""会話が投入したUWIのうち、回答が付いたものと終了したものを判定し、会話の記録から外す。  pyfltr: allow-comment

確かめる対象は、`atk wi add`が投入時に投入元の会話のセッション状態へ記録したUWI（`_common/uwi_watch.py`）だけである。
PostToolUseのhook（`_hooks/uwi_completion.py`）と、hookが働かないprocess-loopのスーパーバイザー（投入元が
スーパーバイザーの会話IDになる）が共有する。届けた回答の鍵は記録に残し、二度届けない。
"""

from __future__ import annotations

import pathlib
from collections.abc import Iterable, Mapping
from typing import NamedTuple

from agent_toolkit._atk.wi import uwi_scan, uwi_thread
from agent_toolkit._atk.wi.constants import WI_PROCESSABLE_STATES, WI_STATE_ADOPTED, WI_STATE_REJECTED
from agent_toolkit._atk.wi.frontmatter import parse_frontmatter
from agent_toolkit._atk.wi.layout import entry_path, entry_state_from_metadata
from agent_toolkit._common import uwi_watch
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.session_state import read_state, update_state

DELIVERED_KEY = "uwi_answers_delivered"
"""届けた回答の鍵の一覧を保持するセッション状態キー。  pyfltr: allow-comment

旧形式のUWIはファイル名、スレッド形式のUWIはユーザーの投稿ごとの`<ファイル名>#<投稿ID>`を鍵とする。
鍵は重複して届けないための印であり、配送の成功やオーケストレーターの受理を表さない。
スーパーバイザーが起こしの項目を保存しただけでは受理ではなく、手元に回答があれば次の点検で再び項目になる。
"""


def delivered(state: Mapping[str, object], key: str) -> bool:
    recorded = state.get(DELIVERED_KEY)
    return isinstance(recorded, list) and key in recorded


class Settled(NamedTuple):
    finished: bool
    """確認を終えて記録から外してよいか（終了したUWIと、回答済みの旧形式のUWI）。  pyfltr: allow-comment"""
    target_repo: str | None
    """届ける回答があるときの対象リポジトリID。  pyfltr: allow-comment"""
    keys: tuple[str, ...]
    """届ける回答の鍵。  pyfltr: allow-comment"""


def settled(root: pathlib.Path, filename: str, state: Mapping[str, object] | None = None) -> Settled:
    """UWIの確認を終えてよいかと、届けていない回答を返す。

    終了したUWIは確認を終える。旧形式は回答済みで確認を終え、ファイル名を鍵として1回届ける。
    スレッド形式は終了するまで確認を続け、未処理のユーザー投稿を投稿ごとに1回届ける（聞き直し後の回答も届く）。
    同期の途中などで読めないUWIは、次の呼び出しで確かめ直す。  pyfltr: allow-comment
    """
    pending = Settled(False, None, ())
    try:
        path = entry_path(root, filename)
        text = path.read_text(encoding="utf-8")
        parsed = parse_frontmatter(text)
        if parsed is None:
            return pending
        entry_state = entry_state_from_metadata(path, parsed[0])
    except ActionableError, OSError, UnicodeDecodeError:
        return pending
    if entry_state in (WI_STATE_ADOPTED, WI_STATE_REJECTED):
        return Settled(True, None, ())
    target_repo = parsed[0].get("target_repo")
    if entry_state not in WI_PROCESSABLE_STATES or not isinstance(target_repo, str):
        return pending
    key = uwi_scan.pending_delivery_key(filename, text)
    thread = uwi_thread.is_thread(parsed[1])
    if key is None or (thread and delivered(state or {}, key)):
        return pending
    return Settled(not thread, target_repo, (key,))


def find_settled(
    root: pathlib.Path, awaiting: Iterable[str], state: Mapping[str, object] | None = None
) -> tuple[list[str], dict[str, list[str]], list[str]]:
    """記録のUWIのうち確認を終えてよいもの、届ける回答のあるものを対象リポジトリIDごとに、届ける鍵を返す。記録は変えない。

    pyfltr: allow-comment
    """
    finished: list[str] = []
    answered: dict[str, list[str]] = {}
    keys: list[str] = []
    for filename in awaiting:
        result = settled(root, filename, state)
        if result.finished:
            finished.append(filename)
        if result.target_repo is not None:
            answered.setdefault(result.target_repo, []).append(filename)
            keys.extend(result.keys)
    return finished, answered, keys


def record_settled(current: dict, finished: Iterable[str], answered: Mapping[str, list[str]], keys: Iterable[str] = ()) -> None:
    """セッション状態`current`から確認を終えたUWIを外し、届けた回答の鍵を記録へ加える。  pyfltr: allow-comment

    終えたスレッド形式のUWIの投稿の鍵は、記録が増え続けないよう外す。
    """
    removed = set(finished)
    current[uwi_watch.STATE_KEY] = [name for name in uwi_watch.awaiting(current) if name not in removed]
    previous = current.get(DELIVERED_KEY, ())
    recorded = {key for key in previous if isinstance(key, str)} if isinstance(previous, list) else set()
    added = set(keys) or {name for names in answered.values() for name in names}
    merged = {key for key in recorded | added if "#" not in key or key.partition("#")[0] not in removed}
    if merged or DELIVERED_KEY in current:
        current[DELIVERED_KEY] = sorted(merged)


def awaiting(session_id: str) -> list[str]:
    return uwi_watch.awaiting(read_state(session_id))


def forget(session_id: str, finished: list[str], answered: Mapping[str, list[str]], keys: Iterable[str] = ()) -> bool:
    """確認を終えたUWIを会話の記録から外し、届けた回答の鍵を記録する。保存できなければFalseを返し、次の確認で判定し直す。

    pyfltr: allow-comment
    """
    delivered_keys = list(keys)

    def _update(current: dict) -> dict:
        record_settled(current, finished, answered, delivered_keys)
        return current

    return update_state(session_id, _update)
