from __future__ import annotations

import functools
import shlex
from collections import Counter
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING

from agent_toolkit._atk import config_settings, publisher
from agent_toolkit._atk.wi import constants
lazy from agent_toolkit._atk import publisher_gate
lazy from agent_toolkit._git import remote

if TYPE_CHECKING:
    from agent_toolkit._atk.loop_state import place_status
    from agent_toolkit._atk.wi.entry_index import IndexedEntry


def notices(read: Callable[[], Iterable[IndexedEntry] | None], remotes: list[place_status.RemoteState]) -> list[str]:
    try:
        repos = config_settings.repository_settings(check_paths=False, read_only=True)
    except OSError, ValueError:
        return ["公開担当を確認できません。atk config repos listで登録を確認してください。"]
    messages = []
    states: dict[publisher.Publisher, str] = {}

    @functools.cache
    def counts() -> Counter[str] | None:
        entries = read()
        if entries is None:
            return None
        targets: dict[str, str | None] = {}
        return Counter(
            remote.canonical_repo(target, targets) or target
            for row in entries
            if row.kind == constants.WI_TYPE_AWI
            and row.state == "inbox"
            and row.metadata.get("merge_branch")
            and isinstance(target := row.metadata.get("target_repo"), str)
        )

    grouped: dict[tuple[publisher.Publisher, str], list[tuple[str, str]]] = {}
    for repo in sorted(repos):
        try:
            owner = publisher.get_publisher(repo)
            if owner is None:
                continue
            if owner not in states:
                states[owner] = publisher_gate.publisher_state(owner, remotes)
        except OSError, ValueError:
            messages.append(f"{repo}: 公開担当を確認できません。atk config repos listで登録を確認してください。")
            continue
        if states[owner] == "running":
            continue
        waiting = counts()
        count = f"{waiting[repo]}件" if waiting is not None else "不明"
        grouped.setdefault((owner, states[owner]), []).append((repo, count))
    for (owner, state), items in grouped.items():
        label = "停止" if state == "stopped" else "応答なし（稼働は不明）"
        if len(items) == 1:
            repo, count = items[0]
            messages.append(
                f"{repo}: publisher {owner} {label}、取り込み待ち {count}。"
                f"ユーザーの指示で担当を移す場合は移転先で atk config repos set {shlex.quote(repo)} --publisher here"
            )
            continue
        targets = "、".join(f"{repo}（取り込み待ち {count}）" for repo, count in items)
        commands = " / ".join(f"atk config repos set {shlex.quote(repo)} --publisher here" for repo, _ in items)
        messages.append(
            f"publisher {owner} {label}（{len(items)}件）: {targets}。ユーザーの指示で担当を移す場合は移転先で実行: {commands}"
        )
    return messages
