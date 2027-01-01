import contextlib
import functools
import pathlib
import re
from collections.abc import Generator, Mapping
from typing import NamedTuple
lazy from xml.sax.saxutils import quoteattr

AUTO_INSERTED_ELEMENT = "atk-auto"
LEGACY_AUTO_INSERTED_ELEMENT = "agent-toolkit-auto-inserted"
LEGACY_HOOK_MESSAGE_ELEMENT = "agent-toolkit-hook-message"
AUTO_ELEMENTS = (AUTO_INSERTED_ELEMENT, LEGACY_AUTO_INSERTED_ELEMENT, LEGACY_HOOK_MESSAGE_ELEMENT)
AUTO_ELEMENT_NAME_PATTERN = "|".join(re.escape(element) for element in AUTO_ELEMENTS)
# 印の全体は`_atk/secret_values.py`のマーカーが作る。 pyfltr: allow-comment(連動先)
SECRET_MARKER_PREFIX = "[伏せた秘匿値: "


DELEGATE_NOTICE_HEADING = "委譲を受けた担当であることの通知"
RESUMED_TURN_KIND = "resumed-turn"
_CLOSING_AUTO = f"</{AUTO_INSERTED_ELEMENT}>"
_AUTO_OPENING = re.compile(rf"<{AUTO_INSERTED_ELEMENT}\b[^>]*>", re.ASCII)


_REQUEST_MARKER = re.compile(r"\n<!-- atk m\d+ -->\Z")


def request_marker(message_id: int) -> str:
    return f"<!-- atk m{message_id} -->"


def has_request_marker(text: str) -> bool:
    return _REQUEST_MARKER.search(text.strip().removesuffix(_CLOSING_AUTO).rstrip()) is not None


def without_request_marker(text: str) -> str:
    return _REQUEST_MARKER.sub("", text.strip()).strip()


def _auto_header(text: str) -> tuple[dict[str, str], str] | None:
    if opening := _AUTO_OPENING.match(text):
        attributes = dict(re.findall(r'([\w-]+)="([^"]*)"', opening[0]))
        return attributes, text[opening.end() :]
    return None


def _auto_kind(attributes: Mapping[str, str]) -> tuple[str | None, str | None]:
    return attributes.get("source"), attributes.get("kind")


def _startup_message(text: str, source: str, kind: str) -> str | None:
    parsed = _auto_header(text)
    if parsed is None or _auto_kind(parsed[0]) != (source, kind) or not parsed[1].endswith(_CLOSING_AUTO):
        return None
    return parsed[1].removesuffix(_CLOSING_AUTO).strip() or None


def delegation_delivery_body(text: str) -> str | None:
    text = without_request_marker(text)
    while parsed := _auto_header(text):
        source, kind = _auto_kind(parsed[0])
        if source != "agent-toolkit" or kind not in ("plugin-resources", "caller-runtime", RESUMED_TURN_KIND):
            break
        _, closing, rest = parsed[1].partition(_CLOSING_AUTO)
        if not closing:
            return None
        text = rest.lstrip()
    delivery, boundary, suffix = text.rpartition(f"{_CLOSING_AUTO}\n\n")
    if boundary and (advice := _startup_message(suffix, "agent-toolkit", "advice-request")) and _CLOSING_AUTO not in advice:
        text = delivery + _CLOSING_AUTO
    return _startup_message(text, "agents-server", "delivery")


def has_startup_goal(text: str) -> bool:
    text = without_request_marker(text)
    return any(_startup_message(text, source, "goal") is not None for source in ("process-loop", "run-skill"))


def has_delegation_launch_prompt(text: str) -> bool:
    parsed = _auto_header(text.lstrip())
    return parsed is not None and _auto_kind(parsed[0]) in {
        ("agent-toolkit", "delegate"),
        ("agent-toolkit", "explore"),
        ("agent-toolkit", "shell"),
        ("agent-toolkit", "write"),
    }


@functools.cache
def delegation_notice_text() -> str | None:
    playbook = pathlib.Path(__file__).resolve().parents[2] / "skills/delegate/references/subagent.md"
    try:
        text = playbook.read_text(encoding="utf-8")
    except OSError, UnicodeError:
        return None
    _, heading, rest = text.partition(f"\n## {DELEGATE_NOTICE_HEADING}\n")
    return rest.partition("\n## ")[0].strip() if heading else None


def opening_tag(element: str, attributes: Mapping[str, str]) -> str:
    serialized = "".join(f" {name}={quoteattr(value)}" for name, value in attributes.items())
    return f"<{element}{serialized}>"


def xml_message(element: str, body: str, attributes: Mapping[str, str]) -> str:
    return f"{opening_tag(element, attributes)}\n{body}\n</{element}>"


def starts_with_auto_element(text: str) -> bool:
    return text.lstrip().startswith(tuple(f"<{element}" for element in AUTO_ELEMENTS))


def auto_message(  # noqa: PLR0913 -- 本文の構造をキーワードで受け取る
    body: str,
    *,
    source: str,
    kind: str,
    attributes: Mapping[str, str] | None = None,
    details: str = "",
    structured: bool = False,
) -> str:
    extras = {name: value for name, value in (attributes or {}).items() if name not in {"source", "kind"}}
    details = details.strip()
    full = f"{body}\n\n{details}" if details else body
    text = xml_message(AUTO_INSERTED_ELEMENT, full, {"source": source, "kind": kind, **extras})
    if _recordings:
        _recordings[-1].append(GeneratedMessage(text, source, kind, full, body if details or structured else "", details))
    return text


class GeneratedMessage(NamedTuple):
    text: str
    source: str
    kind: str
    body: str
    lead: str = ""
    details: str = ""


_recordings: list[list[GeneratedMessage]] = []


@contextlib.contextmanager
def record_generated() -> Generator[list[GeneratedMessage]]:
    recorded: list[GeneratedMessage] = []
    _recordings.append(recorded)
    try:
        yield recorded
    finally:
        _recordings.pop()
