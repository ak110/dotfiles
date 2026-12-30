from pathlib import Path

from agent_toolkit._atk.serve.wi_presentation import MARKDOWN
from agent_toolkit._atk.wi import archive, attachments, constants, frontmatter, layout, origins, section_ranges
from agent_toolkit._common import quotation_heading, wi_archive
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.wi_layout import DATED_NAME


def read(notes: Path, names: list[str]) -> dict[str, object]:
    pending = list(names)
    visited: set[str] = set()
    sections = []
    missing = []
    for name in pending:
        if name in visited:
            continue
        visited.add(name)
        try:
            text = _local_text(notes, name)
            data, body = frontmatter.parse_frontmatter(text) or ({}, "")
            kind = constants.normalized_wi_type(data.get("type"))
            if parents := origins.parents(data):
                pending.extend(parents)
            elif kind == constants.WI_TYPE_AWI:
                html = MARKDOWN.render(_request(body))
                files = _attachments(notes, name) if "attachment:" in html else []
                sections.append({"filename": name, "html": html, "attachments": files})
            elif kind != constants.WI_TYPE_UWI:
                missing.append(name)
        except OSError, UnicodeError, ActionableError:
            missing.append(name)
    return {"sections": sections, "incomplete": bool(missing), "missing": missing}


def _attachments(notes: Path, name: str) -> list[dict[str, str | bool]]:
    try:
        paths = attachments.paths(notes, name)
    except FileNotFoundError:
        return []
    files = []
    for path in paths:
        try:
            image = (
                path.stat().st_size <= attachments.SCREEN_LIMITS["file"]
                and attachments.raster_type(path.read_bytes()) is not None
            )
        except FileNotFoundError:
            continue
        files.append({"name": path.name, "image": image})
    return files


def _local_text(notes: Path, name: str) -> str:
    if not DATED_NAME.fullmatch(name):
        raise FileNotFoundError(name)
    path = layout.unique_dated_entry_path(notes, name)
    if path:
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            # 探した直後にGitの履歴へ移された時も台帳から読む。 pyfltr: allow-comment(判断の理由)
            pass
    records = wi_archive.records(notes, [name])
    if name not in records:
        raise FileNotFoundError(name)
    return archive.bodies(notes, records, local_only=True)[name]


def _request(body: str) -> str:
    lines = section_ranges.line_segments(body)
    stop = len(lines)
    quotes = []
    for section in section_ranges.sections(body):
        title = quotation_heading.current_heading(section.heading)
        if title == "処理結果" or title.startswith("追記:"):
            stop = min(stop, section.start)
            continue
        if section.start < stop and title.startswith(quotation_heading.QUOTATION_HEADING):
            quotes.append("".join(lines[section.body_start : section.stop]))
    return "\n\n".join(quotes) if quotes else "".join(lines[:stop])
