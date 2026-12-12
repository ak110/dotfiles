import pathlib

from agent_toolkit._atk.wi import attachments


def read(private_notes: pathlib.Path, filename: str) -> list[tuple[str, str]]:
    try:
        data, _ = attachments.read_attachment(private_notes, filename, attachments.HISTORY_NAME)
        text = data.decode("utf-8")
    except FileNotFoundError, UnicodeDecodeError:
        return []
    if not attachments.HISTORY_MARKER.match(text):
        return []
    parts = iter(attachments.HISTORY_MARKER.split(text)[1:])
    return list(zip(parts, parts, strict=True))
