import pathlib
import re

from agent_toolkit._common import message_format

CODEX_NOTICE_REFERENCE_PREFIX = "PreToolUse通知の詳細を保存した。保存先: "
PERSISTED_OUTPUT_PREFIX = "<persisted-output>"

_CODEX_REFERENCE_OPENING = re.compile(
    rf'<(?P<name>{message_format.AUTO_ELEMENT_NAME_PATTERN})\b(?=[^>]*\bsource="pretooluse")'
    rf'(?=[^>]*\bkind="warn")[^>]*>\r?\n{re.escape(CODEX_NOTICE_REFERENCE_PREFIX)}(?P<path>[^\r\n]+)'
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
    openings = list(_CODEX_REFERENCE_OPENING.finditer(body))
    if not openings:
        return None
    match = openings[-1]
    closing = f"</{match['name']}>"
    rest = body[match.start() :].rstrip()
    # 本文に引用された参照を除き、末尾で閉じる最後の要素だけを実際の参照とする。  pyfltr: allow-comment
    if not rest.endswith(closing) or rest.count(closing) != 1 or not body[: match.start()].strip():
        return None
    path = pathlib.Path(match["path"].strip())
    if not path.is_absolute():
        return None
    return body[: match.start()].strip(), path
