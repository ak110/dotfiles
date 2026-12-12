"""会話が投入したUWIのうち、回答が付いたものと終了したものを判定し、会話の記録から外す。  pyfltr: allow-comment

確かめる対象は、`atk wi add`が投入時に投入元の会話のセッション状態へ記録したUWI（`_common/uwi_watch.py`）だけである。
PostToolUseのhook（`_hooks/uwi_completion.py`）と、hookが働かないprocess-loopのスーパーバイザー（投入元が
スーパーバイザーの会話IDになる）が共有する。回答済みとして届けた名前は記録に残し、二度届けない。
"""

from __future__ import annotations

import pathlib
from collections.abc import Iterable, Mapping

from agent_toolkit._atk.wi import uwi_scan
from agent_toolkit._atk.wi.constants import WI_PROCESSABLE_STATES, WI_STATE_ADOPTED, WI_STATE_REJECTED
from agent_toolkit._atk.wi.frontmatter import parse_frontmatter
from agent_toolkit._atk.wi.layout import entry_path, entry_state_from_metadata
from agent_toolkit._common import uwi_watch
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.session_state import read_state, update_state

DELIVERED_KEY = "uwi_answers_delivered"
"""回答済みとして届けたUWIのファイル名の一覧を保持するセッション状態キー。  pyfltr: allow-comment"""


def delivered(state: Mapping[str, object], filename: str) -> bool:
    recorded = state.get(DELIVERED_KEY)
    return isinstance(recorded, list) and filename in recorded


def settled(root: pathlib.Path, filename: str) -> tuple[bool, str | None]:
    """UWIの確認を終えてよいかと、回答済みの場合の対象リポジトリIDを返す。

    終了したUWIは`(True, None)`、回答済みのUWIは`(True, 対象リポジトリID)`を返す。
    未回答・保留中のUWIと、同期の途中などで読めないUWIは`(False, None)`を返し、次の呼び出しで確かめ直す。  pyfltr: allow-comment
    """
    try:
        path = entry_path(root, filename)
        text = path.read_text(encoding="utf-8")
        parsed = parse_frontmatter(text)
        if parsed is None:
            return False, None
        state = entry_state_from_metadata(path, parsed[0])
    except ActionableError, OSError, UnicodeDecodeError:
        return False, None
    if state in (WI_STATE_ADOPTED, WI_STATE_REJECTED):
        return True, None
    target_repo = parsed[0].get("target_repo")
    if state in WI_PROCESSABLE_STATES and isinstance(target_repo, str) and uwi_scan.is_uwi_answered(text):
        return True, target_repo
    return False, None


def find_settled(root: pathlib.Path, awaiting: Iterable[str]) -> tuple[list[str], dict[str, list[str]]]:
    """記録のUWIのうち確認を終えてよいものと、そのうち回答済みのものを対象リポジトリIDごとに返す。記録は変えない。

    pyfltr: allow-comment
    """
    finished: list[str] = []
    answered: dict[str, list[str]] = {}
    for filename in awaiting:
        done, target_repo = settled(root, filename)
        if not done:
            continue
        finished.append(filename)
        if target_repo is not None:
            answered.setdefault(target_repo, []).append(filename)
    return finished, answered


def record_settled(current: dict, finished: Iterable[str], answered: Mapping[str, list[str]]) -> None:
    """セッション状態`current`から確認を終えたUWIを外し、回答済みの名前を届けた記録へ加える。  pyfltr: allow-comment"""
    removed = set(finished)
    current[uwi_watch.STATE_KEY] = [name for name in uwi_watch.awaiting(current) if name not in removed]
    if answered:
        current[DELIVERED_KEY] = sorted(
            set(current.get(DELIVERED_KEY, ())) | {name for names in answered.values() for name in names}
        )


def awaiting(session_id: str) -> list[str]:
    return uwi_watch.awaiting(read_state(session_id))


def forget(session_id: str, finished: list[str], answered: Mapping[str, list[str]]) -> bool:
    """確認を終えたUWIを会話の記録から外す。保存できなければFalseを返し、次の確認で同じUWIを判定し直す。

    pyfltr: allow-comment
    """

    def _update(current: dict) -> dict:
        record_settled(current, finished, answered)
        return current

    return update_state(session_id, _update)
