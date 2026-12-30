import re
from collections.abc import Mapping

from agent_toolkit._atk import outcome
from agent_toolkit._common import markdown_headings
from agent_toolkit._plan.structure import REQUEST_H2_CAUSE

_PREVENTION_LINE = re.compile(r"^[ \t*+`-]*再発防止[*`]*[:：][ \t*`]*(?:\n[ \t]+[-*+` \t]*)?[^\s*`]", re.MULTILINE)


def has_prevention(body: str) -> bool:
    return _PREVENTION_LINE.search(body) is not None


def missing(data: Mapping[str, object], body: str) -> bool:
    return data.get("kind") == "bug" and data.get("source") != "revert" and not has_prevention(body)


def warn(name: str, data: Mapping[str, object], body: str, *, starting: bool = False) -> None:
    if missing(data, body) and (starting or REQUEST_H2_CAUSE in dict(markdown_headings.h2_section_bodies(body))):
        outcome.report_warning(
            f"{name}: 提出に必要な再発防止の行がないか、中身が空",
            next_action="提出までに本文へ`再発防止: <再び起きる条件 → 防ぐ方法>`の行を足す",
        )
