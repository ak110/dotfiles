from __future__ import annotations

import json
import pathlib
import re
from collections.abc import Set

from agent_toolkit._common import wi_show_attachments
from agent_toolkit._common.frontmatter import normalize_newlines, parse_frontmatter
from agent_toolkit._common.markdown_headings import h2_sections, top_level_atx_headings
from agent_toolkit._common.next_action import NEXT_ACTION_PREFIX, WARNING_PREFIX

_SHOW_REPO = re.compile(r"## target_repo: [^\n]+")


_SHOW_WI = re.compile(
    r"### ([0-9]{8}-[0-9]{6}-[0-9]{3}\.md) \[([^]\n]+)\](?: target_branch=[^\s]+)?" + wi_show_attachments.HEADING_SUFFIX_PATTERN
)


_UNEXPECTED_FRONTMATTER = re.compile(r"(?m)^---\n(?=(?:target_repo|type|state|source):)")


_ORIGINAL_GUIDANCE = "単件の atk wi show の出力、または先頭のfrontmatterを保った保存本文を取得し直す"


def _frontmatter_after_prelude(text: str) -> bool:
    candidate = _UNEXPECTED_FRONTMATTER.search(text)
    if candidate is None:
        return False
    titles = top_level_atx_headings(text, 1)
    return not titles or titles[0][0].map is None or text.count("\n", 0, candidate.start()) < titles[0][0].map[0]


def _show_body(content: str, count: str | None, header: str) -> str:
    """単件の`atk wi show`が本文の後に付けた空行と、見出しの件数が示す添付一覧を除いた保存本文を返す。

    添付一覧は`atk wi add --batch`と同じ定義で除き、本文の末尾に著者が書いた同じ形の行は残す。
    pyfltr: allow-comment
    """
    lines = content.split("\n")
    while lines and not lines[-1]:
        lines.pop()
    if count is not None:
        remaining = wi_show_attachments.without_list(lines, int(count))
        if remaining is None:
            raise ValueError(
                f"WI原本の表示見出しの添付の件数（{count}件）と、本文の後の添付一覧の行が一致しない: {header}。"
                f"{_ORIGINAL_GUIDANCE}"
            )
        lines = remaining
        while lines and not lines[-1]:
            lines.pop()
    return "\n".join(lines) + "\n" if lines else ""


def _without_show_warnings(text: str) -> str:
    """標準エラーをまとめて受け取った`atk wi show`の出力から、表示見出しの前の警告行と次の操作の行の組を除く。

    組以外の行が見出しの前に残る場合は原本の取り違えを見逃さないよう、元の文字列を返して見出しの判定で失敗させる。
    pyfltr: allow-comment
    """
    lines = text.split("\n")
    index = 0
    while (
        index + 1 < len(lines) and lines[index].startswith(WARNING_PREFIX) and lines[index + 1].startswith(NEXT_ACTION_PREFIX)
    ):
        index += 2
    if index and index < len(lines) and lines[index].startswith("## target_repo:"):
        return "\n".join(lines[index:])
    return text


def normalize_wi_original(original: str, name: str | None = None) -> str:
    text = _without_show_warnings(normalize_newlines(original).removeprefix("\ufeff"))
    repo, _, rest = text.partition("\n")
    if repo.startswith("## target_repo:"):
        header, _, content = rest.partition("\n")
        match = _SHOW_WI.fullmatch(header)
        if (
            not _SHOW_REPO.fullmatch(repo)
            or match is None
            or (name is not None and match[1] != name)
            or any(heading.startswith("target_repo: ") for heading, _ in h2_sections(content))
        ):
            raise ValueError(f"WI原本の表示見出しが不正か対象WI名と一致しない: {header}。{_ORIGINAL_GUIDANCE}")
        text = _show_body(content, match["attachments"], header)
    if text.startswith("---\n"):
        if parse_frontmatter(text) is None:
            raise ValueError(f"WI原本の先頭のfrontmatterを読めない。{_ORIGINAL_GUIDANCE}")
    elif _frontmatter_after_prelude(text) or _SHOW_WI.fullmatch(text.partition("\n")[0]):
        raise ValueError(f"WI原本のfrontmatterが本文の先頭に無い。{_ORIGINAL_GUIDANCE}")
    return text


def check_wi_originals(path: pathlib.Path, names: Set[str]) -> None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("WI名と絶対パスのJSON辞書が必要")
        for name, value in data.items():
            if not isinstance(name, str) or re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9]{3}\.md", name) is None:
                raise ValueError(f"WI名が不正: {name!r}")
            if not isinstance(value, str) or not pathlib.Path(value).is_absolute():
                raise ValueError(f"{name}: 保存本文の絶対パスが必要")
            if pathlib.Path(value).name != name:
                raise ValueError(f"{name}: 一覧のWI名と保存本文のファイル名が一致しない: {value}")
        missing = sorted(names - data.keys())
        if missing:
            raise ValueError(f"保存本文の指定が無い: {', '.join(missing)}")
        for name in sorted(names):
            normalize_wi_original(pathlib.Path(data[name]).read_text(encoding="utf-8"), name)
    except (OSError, ValueError) as error:
        raise ValueError(f"評価用WI原本を読み込めない: {path}: {error}。一覧と保存本文を直して再準備する") from error
