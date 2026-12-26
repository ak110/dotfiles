from agent_toolkit._atk.wi import section_ranges
from agent_toolkit._common.markdown_headings import top_level_atx_headings
from agent_toolkit._common.quotation_heading import QUOTATION_HEADING

RELEASE_HEADING = "着手の解放"
HISTORY_HEADING_PREFIX = "経緯:"
_REQUIREMENT_PREFIXES = ("反映内容", "完成条件", QUOTATION_HEADING)


def is_history(heading: str) -> bool:
    return heading == RELEASE_HEADING or heading.startswith((HISTORY_HEADING_PREFIX, "見送り", "実測と見送り", "延期"))


def split(text: str) -> tuple[str, list[str]]:
    lines = section_ranges.line_segments(text)
    archived = []
    for section in reversed(section_ranges.sections(text)):
        if not is_history(section.heading):
            continue
        chunk = "".join(lines[section.start : section.stop])
        if any(name.strip().startswith(_REQUIREMENT_PREFIXES) for _, name in top_level_atx_headings(chunk, 3)):
            continue
        archived.append(chunk)
        del lines[section.start : section.stop]
    return "".join(lines), archived[::-1]
