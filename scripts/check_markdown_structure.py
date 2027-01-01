"""Markdownの文単位の改行、全角丸括弧の入れ子、READMEと利用ガイドの長い段落を検査する。

表記の回帰をCIで拒否する明示要件に従い、通常の体裁の`warning`と異なり`error`を返す。
--fixは原文へ改行・リスト継続字下げだけを追加する。
"""

from __future__ import annotations

import argparse
import bisect
import dataclasses
import io
import pathlib
import re
import sys

import markdown_it
import markdown_it.rules_inline
from check_rejection import Check

_COMMENT = re.compile(r"<!--[\s\S]*?(?:-->|$)")
_LIST = re.compile(r"^(\s*)(?:[-+*]|\d+[.)])(\s+)")
_LONG_PARAGRAPH_SENTENCES = 8
_LONG_PARAGRAPH_CHARACTERS = 500
_EXTERNAL = ".chezmoi-source/dot_gemini/antigravity-cli/skills/japanese-tech-writing/SKILL.md"


@dataclasses.dataclass(frozen=True)
class _Issue:
    offset: int
    message: str
    warning: bool = False


def _record_code(state: markdown_it.rules_inline.StateInline, silent: bool) -> bool:
    start, count = state.pos, len(state.tokens)
    accepted = markdown_it.rules_inline.backtick(state, silent)
    if not silent and len(state.tokens) > count and state.tokens[-1].type == "code_inline" and state.src == state.env["text"]:
        state.env["spans"].append((start, state.pos))
    return accepted


_BLOCKS = markdown_it.MarkdownIt("commonmark").enable("table")
_INLINE = markdown_it.MarkdownIt("commonmark")
_INLINE.inline.ruler.at("backticks", _record_code)


def _mask(text: str) -> str:
    if "`" in text:
        spans: list[tuple[int, int]] = []
        _INLINE.inline.parse(text, _INLINE, {"text": text, "spans": spans}, [])
        masked = list(text)
        for start, stop in spans:
            masked[start:stop] = re.sub(r"[^\r\n]", " ", text[start:stop])
        text = "".join(masked)
    for pattern in (_COMMENT, re.compile(r"<[^>\n]+>")):
        text = pattern.sub(lambda m: re.sub(r"[^\r\n]", " ", m[0]), text)
    return text


def _excluded_source(text: str) -> str:
    lines = text.splitlines(keepends=True)
    if lines and lines[0].strip("\ufeff\r\n") == "---":
        for end in range(1, len(lines)):
            if lines[end].strip() in {"---", "..."}:
                lines[: end + 1] = [re.sub(r"[^\r\n]", " ", line) for line in lines[: end + 1]]
                break
    source = "".join(lines)
    if source.startswith("\ufeff"):
        source = " " + source[1:]
    return _COMMENT.sub(lambda m: re.sub(r"[^\r\n]", " ", m[0]), source)


def _sentence_ends(masked: str) -> list[int]:
    stack: list[str] = []
    pairs = {"（": "）", "(": ")", "「": "」", "『": "』"}
    ends = []
    for index, char in enumerate(masked):
        if char in pairs:
            stack.append(pairs[char])
        elif stack and char == stack[-1]:
            stack.pop()
        elif char == "。" and not stack:
            ends.append(index + 1)
    return ends


def _sentence_breaks(text: str, ends: list[int]) -> list[int]:
    breaks = []
    for end in ends:
        while end < len(text):
            closing = re.match(r"\*\*|__|~~|\*|_", text[end:])
            if closing and text[:end].count(closing[0]) % 2:
                end += len(closing[0])
                continue
            if text[end:].startswith("]("):
                link_end = text.find(")", end + 2)
                if link_end >= 0:
                    end = link_end + 1
                    continue
            break
        line_end = text.find("\n", end)
        if line_end < 0:
            line_end = len(text)
        if text[end:line_end].strip():
            breaks.append(end)
    return breaks


def _is_reader_guide(path: pathlib.Path, root: pathlib.Path) -> bool:
    relative = path.relative_to(root) if path.is_relative_to(root) else path
    return path.name == "README.md" or relative.parts[:2] == ("docs", "guide")


def _inspect(
    text: str, *, sentences: bool, python_examples: bool = False, long_paragraphs: bool = False
) -> tuple[list[_Issue], dict[int, str]]:
    source = _excluded_source(text)
    lines = source.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    tokens = _BLOCKS.parse(source)
    issues: list[_Issue] = []
    insertions: dict[int, str] = {}
    quote_depth = 0
    paragraph = False
    in_table = False
    lists: list[str] = []
    depth = 0
    for token_index, token in enumerate(tokens):
        if token.type == "blockquote_open":
            quote_depth += 1
        elif token.type == "blockquote_close":
            quote_depth -= 1
        elif token.type == "list_item_open":
            assert token.map is not None
            first = lines[token.map[0]].rstrip("\r\n")
            match = _LIST.match(first)
            lists.append(" " * match.end() if match else "")
        elif token.type == "list_item_close":
            lists.pop()
        elif token.type == "paragraph_open":
            paragraph = True
        elif token.type == "paragraph_close":
            paragraph = False
        elif token.type == "table_open":
            in_table = True
        elif token.type == "table_close":
            in_table = False
        elif token.type == "heading_open" and not quote_depth and token.map is not None and sentences:
            inline = tokens[token_index + 1]
            title = "".join(child.content for child in inline.children or [] if child.type == "text")
            if title.strip().endswith("について") or "ではなく" in title:
                issues.append(
                    _Issue(offsets[token.map[0]], "見出しの候補: 主題が分かる短い項目名になっているかを確認する", True)
                )
        elif (
            token.type == "fence"
            and python_examples
            and not quote_depth
            and token.map is not None
            and (info := token.info.strip().split(maxsplit=1))
            and info[0] in {"bash", "sh", "shell", "console"}
        ):
            for number, line in enumerate(token.content.splitlines(), token.map[0] + 1):
                if re.match(r"^\s*(?:\$\s+)?python(?:\s|$)", line):
                    issues.append(_Issue(offsets[number], "Python起動の候補: python3かuv run --frozen pythonを選ぶ", True))

        if token.type == "inline" and in_table:
            continue
        if token.type not in {"inline", "table_open"} or token.map is None or quote_depth:
            continue
        start, stop = token.map
        raw = "".join(lines[start:stop])
        masked = _mask(raw)
        for index, char in enumerate(masked):
            if char == "（":
                if depth:
                    issues.append(_Issue(offsets[start] + index, "全角丸括弧の入れ子を解消する"))
                depth += 1
            elif char == "）":
                depth = max(0, depth - 1)
        if token.type != "inline" or not paragraph:
            continue
        check_breaks = sentences and not token.content.lstrip().startswith("逐語引用:")
        if not (long_paragraphs or check_breaks):
            continue
        ends = _sentence_ends(masked)
        if long_paragraphs:
            count = len(ends)
            shown = "".join(child.content for child in token.children or [] if child.type in {"text", "code_inline"})
            if count >= _LONG_PARAGRAPH_SENTENCES or len(shown) >= _LONG_PARAGRAPH_CHARACTERS:
                issues.append(
                    _Issue(
                        offsets[start],
                        f"1つの段落が{count}文・{len(shown)}字ある。画面では改行が消えて1つの塊になるため、"
                        "並列は箇条書き、比較は表、順番のある操作は手順にし、話題ごとに段落を分ける"
                        f"（{_LONG_PARAGRAPH_SENTENCES}文以上か{_LONG_PARAGRAPH_CHARACTERS}字以上で失敗する）",
                    )
                )
        if not check_breaks:
            continue
        first_content = token.content.split("\n", maxsplit=1)[0]
        content_column = lines[start].find(first_content)
        indent = " " * content_column if lists and content_column >= 0 else (lists[-1] if lists else "")
        for end in _sentence_breaks(raw, ends):
            position = offsets[start] + end
            issues.append(_Issue(position - 1, "1文1行へ改行する（--fixで修正可能）"))

            insertions[position] = indent
    return sorted(issues, key=lambda issue: issue.offset), insertions


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fix", action="store_true", help="文境界の改行とリスト継続字下げを追加する")
    parser.add_argument("files", nargs="*", type=pathlib.Path)
    args = parser.parse_args(argv)
    result = 0
    prepared: list[tuple[pathlib.Path, str, list[_Issue]]] = []
    changes: dict[pathlib.Path, bytes] = {}
    root = pathlib.Path.cwd().resolve()
    for path in args.files:
        try:
            text = path.read_bytes().decode("utf-8")
            resolved = path.resolve()

            if resolved.is_relative_to(root) and "fixtures" in resolved.relative_to(root).parts:
                continue
            sentences = not path.as_posix().endswith(_EXTERNAL)
            options = {
                "sentences": sentences,
                "python_examples": path.name == "AGENTS.md",
                "long_paragraphs": _is_reader_guide(resolved, root),
            }
            issues, insertions = _inspect(text, **options)
            if args.fix and insertions:
                newline = "\r\n" if "\r\n" in text else "\n"
                for position, indent in sorted(insertions.items(), reverse=True):
                    text = text[:position] + newline + indent + text[position:]
                changes[path] = text.encode("utf-8")
                issues, _ = _inspect(text, **options)
            prepared.append((path, text, issues))
            result = max(result, int(any(not issue.warning for issue in issues)))
        except (OSError, UnicodeError) as exc:
            print(f"{path}: 入力エラー: {exc}。UTF-8の読書き可能なファイルを指定する", file=sys.stderr)
            result = 2
    if args.fix and result == 2:
        return result
    for path, content in changes.items():
        try:
            path.write_bytes(content)
        except OSError as exc:
            print(f"{path}: 入力エラー: {exc}。UTF-8の読書き可能なファイルを指定する", file=sys.stderr)
            result = 2
    for path, text, issues in prepared:
        starts = [0, *(m.end() for m in re.finditer("\n", text))]
        for issue in issues:
            line = bisect.bisect_right(starts, issue.offset)
            column = issue.offset - starts[line - 1] + 1
            severity = "warning" if issue.warning else "error"
            print(f"{path}:{line}:{column}: {severity}: {issue.message}", file=sys.stderr)
    if result == 1:
        print(Check.MISTAKE, file=sys.stderr)
    return result


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
