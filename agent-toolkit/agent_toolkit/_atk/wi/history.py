import datetime
import pathlib

from agent_toolkit._atk.wi import attachments, frontmatter, observation_record, sync
from agent_toolkit._atk.wi.constants import OBSERVATION_RESUME_HEADING
from agent_toolkit._common.markdown_headings import top_level_atx_headings
from agent_toolkit._common.quotation_heading import QUOTATION_HEADING

RELEASE_HEADING = "着手の解放"
HISTORY_HEADING_PREFIX = "経緯:"
_REQUIREMENT_PREFIXES = ("反映内容", "完成条件", QUOTATION_HEADING)
"""要求を足す小見出しの始まり。これを含む節は、経緯の名前でも本文に残す。  pyfltr: allow-comment"""


def is_history(heading: str) -> bool:
    return heading == RELEASE_HEADING or heading.startswith((HISTORY_HEADING_PREFIX, "見送り", "実測と見送り", "延期"))


def split(text: str, *, reviewed: frozenset[int] | None = None, superseded: bool = False) -> tuple[str, list[str]]:
    """経緯に移す節だけを抜き出す。既存の節は原本と照合した開始行だけを移す。

    新しい再開記録が届けば前の再開記録をすべて、届かなければ最新の1件を除いて移す。
    終端を明示した再開記録の後ろにある本文は移さない。  pyfltr: allow-comment
    """
    sections = observation_record.sections(text)
    latest = next((s for s in reversed(sections) if s.heading == OBSERVATION_RESUME_HEADING), None)
    lines = observation_record.line_segments(text)
    archived = []
    for section in reversed(sections):
        stop = section.stop
        if section.heading == OBSERVATION_RESUME_HEADING:
            if not superseded and section == latest:
                continue
            if section.boundaries:
                stop = section.boundaries[0] + 1
        elif not is_history(section.heading) or (reviewed is not None and section.start not in reviewed):
            continue
        chunk = "".join(lines[section.start : stop])
        if any(name.strip().startswith(_REQUIREMENT_PREFIXES) for _, name in top_level_atx_headings(chunk, 3)):
            continue
        archived.append(chunk)
        del lines[section.start : stop]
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
