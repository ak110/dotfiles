import re

from markdown_it.token import Token

from agent_toolkit._atk.wi import frontmatter
from agent_toolkit._atk.wi import headings as _headings
from agent_toolkit._common import markdown_headings as _markdown_headings
from agent_toolkit._common.quotation_heading import QUOTATION_HEADING

_COMMENT_HEADING = "ユーザーコメント"
_QUOTE_MARKER = re.compile(r"^ {0,3}> ?")
_AGENT_USER_COMMENT_PREFIX = "ユーザーコメントはユーザーだけが書き込みます。"
AGENT_USER_COMMENT_ADD_ERROR = (
    _AGENT_USER_COMMENT_PREFIX + "エージェント環境から起動したatkでは、ユーザーコメント節を含む本文を投入できません。"
)
AGENT_USER_COMMENT_ADD_NEXT_ACTION = "ユーザーの発言は本文中へ出所を示して引用してください。"
AGENT_USER_COMMENT_EDIT_ERROR = (
    _AGENT_USER_COMMENT_PREFIX + "エージェント環境から起動したatkでは、ユーザーコメント節を含む本文を指定できません。"
    "保存済みのユーザーコメント節は、この操作では変更されません。"
)


class UserCommentError(ValueError):
    """ユーザーコメント節の構造または入力が契約に適合しない。"""


def _body_parts(text: str) -> tuple[str, str]:
    normalized = frontmatter.normalize_newlines(text)
    parsed = frontmatter.parse_frontmatter(normalized)
    if parsed is None:
        return "", text
    normalized_body = parsed[1]
    prefix_line_count = len(_line_segments(normalized[: len(normalized) - len(normalized_body)]))
    segments = _line_segments(text)
    return "".join(segments[:prefix_line_count]), "".join(segments[prefix_line_count:])


def _line_segments(text: str) -> list[str]:
    r"""行終端を含む行の並びを返す。連結すると入力へ復元できる。

    行終端は`\r\n`・`\r`・`\n`とし、markdown-itが行番号を数える単位とそろえる。
    `str.splitlines`はこれら以外の文字も行終端として扱い、行番号がずれるため用いない。
    """
    segments: list[str] = []
    start = 0
    for match in re.finditer(r"\r\n|\r|\n", text):
        segments.append(text[start : match.end()])
        start = match.end()
    if start < len(text):
        segments.append(text[start:])
    return segments


def _lines(text: str) -> list[str]:
    return _line_segments(text)


def _is_blank_line(line: str) -> bool:
    return not line.strip()


def _normalize_comment(text: str) -> str:
    lines = _lines(text)
    start = 0
    end = len(lines)
    while start < end and _is_blank_line(lines[start]):
        start += 1
    while end > start and _is_blank_line(lines[end - 1]):
        end -= 1
    return "".join(lines[start:end]).rstrip("\r\n")


def _heading_tokens(text: str) -> list[tuple[Token, str]]:
    return _headings.parse_h2_headings(text)


def _reserved_heading(token: Token, content: str) -> bool:
    return token.level == 0 and token.markup == "##" and content == _COMMENT_HEADING


def _find_reserved_heading(body: str) -> Token | None:
    headings = _heading_tokens(body)
    reserved = [token for token, content in headings if _reserved_heading(token, content)]
    if len(reserved) > 1:
        raise UserCommentError("ユーザーコメント節が複数あります")
    if not reserved:
        return None
    target = reserved[0]
    assert target.map is not None
    target_start = target.map[0]
    if any(token.map is not None and token.map[0] > target_start for token, _content in headings):
        raise UserCommentError("ユーザーコメント節の後ろに別のH2見出しがあります")
    return target


def extract_user_comment(text: str) -> str | None:
    _prefix, body = _body_parts(text)
    heading = _find_reserved_heading(body)
    if heading is None:
        return None
    lines = _lines(body)
    assert heading.map is not None
    return _normalize_comment(frontmatter.normalize_newlines("".join(lines[heading.map[1] :])))


def has_user_comment(text: str) -> bool:
    try:
        return bool(extract_user_comment(text))
    except UserCommentError:
        return True


def _comparable_lines(lines: list[str]) -> list[str]:
    stripped = list(lines)
    while stripped and not stripped[0].strip():
        stripped.pop(0)
    while stripped and not stripped[-1].strip():
        stripped.pop()
    return stripped


def same_user_comment(left: str, right: str) -> bool:
    return _comparable_lines(frontmatter.normalize_newlines(left).split("\n")) == _comparable_lines(
        frontmatter.normalize_newlines(right).split("\n")
    )


def quotes_user_comment(text: str, comment: str) -> bool:
    _prefix, body = _body_parts(text)
    section = [
        line for name, lines in _markdown_headings.h2_section_bodies(body) if name == QUOTATION_HEADING for line in lines
    ]
    target = _comparable_lines(frontmatter.normalize_newlines(comment).split("\n"))
    if not target:
        return False
    quoted = [_QUOTE_MARKER.sub("", line, count=1) for line in section]
    width = len(target)
    return any(quoted[index : index + width] == target for index in range(len(quoted) - width + 1))


def split_before_user_comment(text: str) -> tuple[str, str]:
    """本文を予約見出しの直前までと予約見出し以降へ分けて返す。  pyfltr: allow-comment

    戻り値はいずれも入力の部分文字列であり、連結すると入力へ復元できる。追記する際はこの戻り値を
    符号化して保存bytesを組み立てるため、改行表現を変えると保存済みの内容が書き換わる。
    予約見出しの位置は改行をLFへ正規化したコピーに対して求め、得た行番号を入力の行へコピーして切り出す。
    呼び出し側は正規化していない原文を渡す。
    """
    prefix, body = _body_parts(text)
    heading = _find_reserved_heading(body)
    if heading is None:
        return text, ""
    lines = _lines(body)
    assert heading.map is not None
    return prefix + "".join(lines[: heading.map[0]]), "".join(lines[heading.map[0] :])


def has_reserved_heading(text: str) -> bool:
    _prefix, body = _body_parts(text)
    return any(_reserved_heading(token, content) for token, content in _heading_tokens(body))


def _validate_comment(text: str) -> str:
    normalized = _normalize_comment(frontmatter.normalize_newlines(text))
    if normalized and _headings.contains_h2(text):
        raise UserCommentError("ユーザーコメントにコードフェンス外のH2見出しを含められません")
    return normalized


def update_user_comment(text: str, comment: str) -> str:
    """予約節を追記または置換し、更新後の全文を返す。空白だけのコメントでは予約節を削除する。  pyfltr: allow-comment

    入力から保持する部分は部分文字列のまま用い、新たに書くコメント節だけをLFで組み立てる。
    予約見出しの位置は改行をLFへ正規化したコピーに対して求める。
    予約節がない本文へ空のコメントを渡した場合は、本文を変えずに返す。
    """
    normalized = _validate_comment(comment)
    prefix, body = _body_parts(text)
    heading = _find_reserved_heading(body)
    if not normalized:
        if heading is None:
            return text
        assert heading.map is not None
        lines = _lines(body)[: heading.map[0]]
        while lines and _is_blank_line(lines[-1]):
            lines.pop()
        before_section = prefix + "".join(lines)
        return before_section if before_section.endswith(("\n", "\r")) else f"{before_section}\n"
    if heading is None:
        base = text
        lines = _lines(base)
        end = len(lines)
        while end > 0 and _is_blank_line(lines[end - 1]):
            end -= 1
        base = "".join(lines[:end]).rstrip("\r\n")
        separator = "\n\n" if base else ""
        return f"{base}{separator}## {_COMMENT_HEADING}\n\n{normalized}\n"

    lines = _lines(body)
    assert heading.map is not None
    before_section = "".join(lines[: heading.map[1]]).rstrip("\r\n")
    return f"{prefix}{before_section}\n\n{normalized}\n"


__all__ = [
    "AGENT_USER_COMMENT_ADD_ERROR",
    "AGENT_USER_COMMENT_EDIT_ERROR",
    "UserCommentError",
    "extract_user_comment",
    "has_reserved_heading",
    "has_user_comment",
    "quotes_user_comment",
    "same_user_comment",
    "split_before_user_comment",
    "update_user_comment",
]
