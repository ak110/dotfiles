from __future__ import annotations

import pathlib
from collections.abc import Iterable, Mapping
from typing import NamedTuple

from agent_toolkit._atk.wi import lease_owner, uwi_scan, uwi_thread
from agent_toolkit._atk.wi.constants import WI_PROCESSABLE_STATES, WI_STATE_ADOPTED, WI_STATE_PROCESSING, WI_STATE_REJECTED
from agent_toolkit._atk.wi.frontmatter import parse_frontmatter
from agent_toolkit._atk.wi.layout import entry_path, entry_state_from_metadata
from agent_toolkit._common import uwi_watch
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.session_state import read_state, update_state
from agent_toolkit._git import blobs
from agent_toolkit._git import command as git

DELIVERED_KEY = "uwi_answers_delivered"
"""届けた回答の鍵の一覧を保持するセッション状態キー。

旧形式のUWIはファイル名、スレッド形式のUWIはユーザーの投稿ごとの`<ファイル名>#<投稿ID>`を鍵とする。
鍵は重複して届けないための印であり、配送の成功やオーケストレーターの受理を表さない。
スーパーバイザーが起こしの項目を保存しただけでは受理ではなく、手元に回答があれば次の点検で再び項目になる。
pyfltr: allow-comment(判断の理由)
"""


def delivered(state: Mapping[str, object], key: str) -> bool:
    recorded = state.get(DELIVERED_KEY)
    return isinstance(recorded, list) and key in recorded


def tracked(state: Mapping[str, object], filename: str) -> bool:
    recorded = state.get(DELIVERED_KEY)
    keys = recorded if isinstance(recorded, list) else []
    return any(isinstance(key, str) and key.partition("#")[0] == filename for key in keys)


class Settled(NamedTuple):
    finished: bool
    target_repo: str | None
    keys: tuple[str, ...]


def settled(root: pathlib.Path, filename: str, state: Mapping[str, object] | None = None) -> Settled:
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


def only_choices_pending(root: pathlib.Path, filename: str) -> bool:
    try:
        return uwi_scan.only_choices_pending(entry_path(root, filename).read_text(encoding="utf-8"))
    except ActionableError, OSError, UnicodeDecodeError:
        return False


def _processing(root: pathlib.Path, filename: str) -> dict:
    try:
        parsed = parse_frontmatter(entry_path(root, filename).read_text(encoding="utf-8"))
    except ActionableError, OSError, UnicodeDecodeError:
        return {}
    return parsed[0] if parsed is not None and parsed[0].get("state") == WI_STATE_PROCESSING else {}


def handled_elsewhere(root: pathlib.Path, filename: str) -> bool:
    """処理中のUWIへの投稿は、所有者のいる場所だけが知らせる。 pyfltr: allow-comment(判断の理由)"""
    return lease_owner.held_elsewhere(_processing(root, filename))


def held_by_delegate(root: pathlib.Path, filename: str) -> bool:
    return owned_by_delegate(_processing(root, filename))


class PreviousHandler(NamedTuple):
    host: str
    session: str
    user: str | None = None
    system: str | None = None


def _delegate_handler_from_meta(meta: Mapping[str, object]) -> PreviousHandler | None:
    holder = lease_owner.holder_of(meta)
    if isinstance(holder, lease_owner.Owner) and holder.kind is lease_owner.Kind.DELEGATE and holder.host and holder.session:
        return PreviousHandler(holder.host, holder.session, holder.user, holder.system)
    return None


def delegate_history(root: pathlib.Path, filename: str, *, max_commits: int = 30) -> tuple[PreviousHandler | None, bool]:
    """UWIを最後に扱ったdelegate担当と、過去に閉じた状態を経たかを現在のfrontmatterまたはGit履歴から取得する。
    閉じたUWIではfrontmatterからownerが消えるため、履歴を新しい順にたどる。 pyfltr: allow-comment(判断の理由)
    """
    handler: PreviousHandler | None = None
    was_closed = False
    try:
        path = entry_path(root, filename)
    except ActionableError:
        return None, False
    try:
        if path.is_file():
            parsed = parse_frontmatter(path.read_text(encoding="utf-8"))
            if parsed is not None:
                if parsed[0].get("state") in (WI_STATE_ADOPTED, WI_STATE_REJECTED):
                    was_closed = True
                handler = _delegate_handler_from_meta(parsed[0])
    except OSError, UnicodeDecodeError:
        pass
    if not (root / ".git").exists():
        return handler, was_closed
    rel = f"{filename[:4]}/{filename[4:6]}/{filename}"
    commits = git.output(["log", f"-n{max_commits}", "--format=%H", "--", rel], root).splitlines()
    if not commits:
        return handler, was_closed
    texts = blobs.read(root, [f"{commit}:{rel}" for commit in commits])
    for text in texts:
        if text is None:
            continue
        parsed = parse_frontmatter(text)
        if parsed is None:
            continue
        if parsed[0].get("state") in (WI_STATE_ADOPTED, WI_STATE_REJECTED):
            was_closed = True
        if handler is None:
            handler = _delegate_handler_from_meta(parsed[0])
        if handler is not None and was_closed:
            break
    return handler, was_closed


def last_delegate_handler(root: pathlib.Path, filename: str, *, max_commits: int = 30) -> PreviousHandler | None:
    return delegate_history(root, filename, max_commits=max_commits)[0]


def last_delegate_handler_for_wi(root: pathlib.Path, wi_filename: str) -> PreviousHandler | None:
    """WIへの返事を担った報告用UWIがあれば、そのUWIを最後に扱ったdelegate担当を返す。 pyfltr: allow-comment(判断の理由)"""
    if not (root / ".git").exists():
        return None
    marker = f"発話の元: WI {wi_filename}"
    matched = git.query(["grep", "-l", "-F", marker, "HEAD", "--", "20*/*/*.md"], root, absent=(1,))
    if not matched:
        return None
    names = sorted(
        (pathlib.PurePosixPath(line.partition(":")[2]).name for line in matched.splitlines() if ":" in line), reverse=True
    )
    for name in names:
        if (found := last_delegate_handler(root, name)) is not None:
            return found
    return None


def owned_by_delegate(processing: dict) -> bool:
    holder = lease_owner.holder_of(processing)
    return isinstance(holder, lease_owner.Owner) and holder.kind is lease_owner.Kind.DELEGATE


def find_settled(
    root: pathlib.Path, awaiting: Iterable[str], state: Mapping[str, object] | None = None
) -> tuple[list[str], dict[str, list[str]], list[str]]:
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
    delivered_keys = list(keys)

    def _update(current: dict) -> dict:
        record_settled(current, finished, answered, delivered_keys)
        return current

    return update_state(session_id, _update)
