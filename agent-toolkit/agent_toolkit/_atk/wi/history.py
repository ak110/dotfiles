import datetime
import pathlib

from agent_toolkit._atk.wi import attachments, frontmatter, section_ranges, sync
from agent_toolkit._common.markdown_headings import top_level_atx_headings
from agent_toolkit._plan.review_contract import APPENDIX_SUBSECTIONS

RELEASE_HEADING = "着手の解放"
HISTORY_HEADING_PREFIX = "経緯:"


def is_history(heading: str) -> bool:
    return heading == RELEASE_HEADING or heading.startswith((HISTORY_HEADING_PREFIX, "見送り", "実測と見送り", "延期"))


def split(text: str, *, reviewed: frozenset[int] | None = None) -> tuple[str, list[str]]:
    """経緯に移す節だけを抜き出す。既存の節は原本と照合した開始行だけを移す。  pyfltr: allow-comment"""
    lines = section_ranges.line_segments(text)
    archived = []
    for section in reversed(section_ranges.sections(text)):
        if not is_history(section.heading) or (reviewed is not None and section.start not in reviewed):
            continue
        chunk = "".join(lines[section.start : section.stop])
        if any(name.strip() in APPENDIX_SUBSECTIONS for _, name in top_level_atx_headings(chunk, 3)):
            continue
        archived.append(chunk)
        del lines[section.start : section.stop]
    return "".join(lines), archived[::-1]


def migrate(
    private_notes: pathlib.Path,
    path: pathlib.Path,
    expected: bytes,
    reviewed: frozenset[int],
    *,
    storage: sync.Storage,
) -> bool:
    """内容と移す節を個別に照合した未所有のAWIだけを移す。取得後に変わった項目には触れない。  pyfltr: allow-comment"""
    with storage.mutation(private_notes) as mutation:
        if path.read_bytes() != expected:
            return False
        text = expected.decode("utf-8")
        parsed = frontmatter.parse_frontmatter(text)
        if not parsed:
            return False
        data, _ = parsed
        if data.get("type") != "awi" or data.get("state") not in {"inbox", "hold"} or data.get("owner") or data.get("lease"):
            return False
        updated, records = split(text, reviewed=reviewed)
        if not records:
            return False
        changed = attachments.write_histories(
            private_notes, {path: updated.encode("utf-8")}, {path.name: records}, datetime.datetime.now(datetime.UTC)
        )
        mutation.commit("chore: archive WI history", changed)
        return True
