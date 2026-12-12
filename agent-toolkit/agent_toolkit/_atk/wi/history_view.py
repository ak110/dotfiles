import pathlib
import re

from agent_toolkit._atk.wi import attachments

FILENAME = "history.md"
_MARKER = re.compile(r"^<!-- atk:history:([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\+00:00) -->\r?\n", re.MULTILINE)


def read(private_notes: pathlib.Path, filename: str) -> list[tuple[str, str]]:
    try:
        data, _ = attachments.read_attachment(private_notes, filename, FILENAME)
        text = data.decode("utf-8")
    except FileNotFoundError, UnicodeDecodeError:
        return []
    if not _MARKER.match(text):
        return []
    parts = iter(_MARKER.split(text)[1:])
    return list(zip(parts, parts, strict=True))
