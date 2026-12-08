import pathlib
import re

from agent_toolkit._common import message_format

CODEX_NOTICE_REFERENCE_PREFIX = "PreToolUse通知の詳細を保存した。保存先: "
PERSISTED_OUTPUT_PREFIX = "<persisted-output>"

_CODEX_REFERENCE_ELEMENT = re.compile(
    rf'<(?P<name>{message_format.AUTO_ELEMENT_NAME_PATTERN})\b(?=[^>]*\bsource="pretooluse")'
    rf'(?=[^>]*\bkind="warn")[^>]*>\r?\n{re.escape(CODEX_NOTICE_REFERENCE_PREFIX)}(?P<path>[^\r\n]+).*?</(?P=name)>',
    re.DOTALL,
)


def reference_path(body: str) -> pathlib.Path | None:
    body = body.lstrip()

    if body.startswith(PERSISTED_OUTPUT_PREFIX):
        match = re.match(
            rf"{re.escape(PERSISTED_OUTPUT_PREFIX)}\r?\nOutput too large[^\r\n]* Full output saved to: (?P<path>[^\r\n]+)",
            body,
        )
    else:
        match = re.match(
            rf'<(?:{message_format.AUTO_ELEMENT_NAME_PATTERN})\b(?=[^>]*\bsource="pretooluse")'
            rf'(?=[^>]*\bkind="warn")[^>]*>\r?\n{re.escape(CODEX_NOTICE_REFERENCE_PREFIX)}(?P<path>[^\r\n]+)',
            body,
        )
    if match is None:
        return None
    path = pathlib.Path(match["path"].strip())
    return path if path.is_absolute() else None


def codex_details_reference(body: str) -> tuple[str, pathlib.Path] | None:
    """欄に本文を残し、末尾に詳細の退避先を付けたCodexのPreToolUseの文脈を、残した本文と退避先へ分ける。

    退避先には詳細と抜粋した通知の全文だけがあり、欄の本文の代わりにはならない。  pyfltr: allow-comment
    """
    match = _CODEX_REFERENCE_ELEMENT.search(body)
    if match is None or not body[: match.start()].strip():
        return None
    path = pathlib.Path(match["path"].strip())
    if not path.is_absolute():
        return None
    return (body[: match.start()] + body[match.end() :]).strip(), path
