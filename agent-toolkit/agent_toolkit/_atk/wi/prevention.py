import re
from collections.abc import Mapping

from agent_toolkit._atk import outcome
from agent_toolkit._common import markdown_headings
from agent_toolkit._plan.structure import REQUEST_H2_CAUSE

LINE_GUIDE = (
    "`再発防止: <今回と原因が違うのに、同じ害が起きる例1つ> → <それを止めるか気付かせる変更>`の行"
    "（書き方は`agent-basics:bugfix/references/prevention-and-ci.md`「`再発防止:`の行」）"
)
_PREVENTION_LINE = re.compile(r"^[ \t*+`-]*再発防止[*`]*[:：][ \t*`]*(?:\n[ \t]+[-*+` \t]*)?[^\s*`]", re.MULTILINE)


def has_prevention(body: str) -> bool:
    return _PREVENTION_LINE.search(body) is not None


def missing(data: Mapping[str, object], body: str) -> bool:
    return data.get("kind") == "bug" and data.get("source") != "revert" and not has_prevention(body)


def warn(name: str, data: Mapping[str, object], body: str, *, starting: bool = False) -> None:
    if missing(data, body) and (starting or REQUEST_H2_CAUSE in dict(markdown_headings.h2_section_bodies(body))):
        outcome.report_warning(
            f"{name}: 提出に必要な再発防止の行がないか、中身が空",
            next_action=f"提出までに本文へ{LINE_GUIDE}を足す",
        )
