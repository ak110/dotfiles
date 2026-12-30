"""マージキューは1本のブランチを単位に取り込むか戻すため、関係のないWIを多く載せると、1件の不備で全件が戻る。
4件以上のブランチの戻り率は22.9%で、3件までの5.5%の4倍だった（2026年12月27〜30日）。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import pathlib
import re
from collections.abc import Mapping, Sequence

from agent_toolkit._atk import lane_records, lane_settlement
from agent_toolkit._atk.wi import frontmatter
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check

LIMIT = 3
_NAME = re.compile(r"\d{8}-\d{6}-\d{3,}\.md")


def _keys(tree: pathlib.Path, name: str, commits: set[str], text: str) -> set[str]:
    data, _ = frontmatter.parse_frontmatter(text) or ({}, "")
    listed = lane_records.git(
        tree, "-c", "core.quotePath=false", "show", "--no-renames", "--format=", "--name-only", *sorted(commits)
    )
    return {
        name,
        *_NAME.findall(str(data.get("depends_on", ""))),
        *commits,
        *(f"/{path}" for path in listed.splitlines() if path),
    }


def groups(tree: pathlib.Path, base: str, head: str, published: Sequence[str], texts: Mapping[str, str]) -> list[list[str]]:
    """依存、同じコミット、同じファイルのどれかでつながるWIは、分けて渡すと動かないか競合するため1組にする。
    pyfltr: allow-comment(判断の理由)
    """
    commits = lane_settlement.wi_commits(tree, base, head, published)
    found: list[tuple[list[str], set[str]]] = []
    for name, text in texts.items():
        names, keys = [name], _keys(tree, name, commits[name], text)
        for other in [group for group in found if group[1] & keys]:
            found.remove(other)
            names, keys = other[0] + names, other[1] | keys
        found.append((names, keys))
    return [sorted(names) for names, _ in found]


def require_small(separate: Sequence[Sequence[str]]) -> None:
    count = sum(map(len, separate))
    if count <= LIMIT or len(separate) < 2:
        return
    listed = "\n".join(f"- {'、'.join(names)}" for names in separate)
    raise ActionableError(
        Check.MISTAKE.explain(
            f"互いに関係のないWIを{count}件まとめて渡そうとしている。1件の競合か試験の失敗で、全件がマージキューから戻る。"
            f"依存も同じファイルの変更もない組:\n{listed}"
        ),
        next_action=f"先に渡す組を{LIMIT}件までレーンに残し、ほかの組のコミットは別の作業ツリーへ移して`--continue <WI>`を足す"
        "（履歴から除いた後に検証とレビューを受ける）。"
        "分けると動かないか、レビューを終えていて分ける手間の方が大きいなら、`--together <理由>`を足す",
    )
