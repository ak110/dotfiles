"""生成側と受信側が共有する、実行レビュー条件表の構造契約。"""

from __future__ import annotations

import json
import pathlib
import re
from collections.abc import Mapping, Set
from functools import partial
from typing import Literal

from markdown_it import MarkdownIt

from agent_toolkit._common import wi_show_attachments
from agent_toolkit._common.frontmatter import normalize_newlines, parse_frontmatter
from agent_toolkit._common.markdown_headings import (
    h2_section_bodies,
    h2_sections,
    last_h2_section_lines,
    top_level_atx_headings,
)
from agent_toolkit._common.next_action import NEXT_ACTION_PREFIX, WARNING_PREFIX
from agent_toolkit._common.quotation_heading import QUOTATION_HEADING
from agent_toolkit._common.wi_layout import normalized_wi_type

_REFLECTION_HEADING = "反映内容と反映先"
_CONDITION_HEADING = "完成条件"
APPENDIX_SUBSECTIONS = {
    f"{_REFLECTION_HEADING}（追加）": _REFLECTION_HEADING,
    f"{_CONDITION_HEADING}（追加）": _CONDITION_HEADING,
    f"{QUOTATION_HEADING}（追加）": QUOTATION_HEADING,
}
_APPENDIX_PREFIXES = ("反映内容", "完成条件", QUOTATION_HEADING)


def _appendix_bodies(text: str) -> list[tuple[str, list[str]]]:
    return [(heading, lines) for heading, lines in h2_section_bodies(text) if heading.startswith("追記")]


def _h3_section_bodies(lines: list[str]) -> list[tuple[str, list[str]]]:
    headings = [
        (content.strip(), token.map) for token, content in top_level_atx_headings("\n".join(lines), 3) if token.map is not None
    ]
    return [
        (name, lines[span[1] : headings[index + 1][1][0] if index + 1 < len(headings) else len(lines)])
        for index, (name, span) in enumerate(headings)
    ]


def appendix_heading_problems(text: str) -> list[str]:
    return [
        f"「## {heading}」の下の「### {name}」"
        for heading, lines in _appendix_bodies(text)
        for name, _body in _h3_section_bodies(lines)
        if name.startswith(_APPENDIX_PREFIXES) and name not in APPENDIX_SUBSECTIONS
    ]


def _appendix_label(index: int, heading: str) -> str:
    shown = heading if len(heading) <= 40 else heading[:40] + "…"
    return f"追記{index}「## {shown}」"


def _appendix_sections(original: str) -> list[tuple[int, str, dict[str, list[list[str]]], bool]]:
    appendices = []
    for index, (heading, lines) in enumerate(_appendix_bodies(original), 1):
        subsections = _h3_section_bodies(lines)
        sections: dict[str, list[list[str]]] = {}
        for name, body in subsections:
            if name in APPENDIX_SUBSECTIONS:
                sections.setdefault(APPENDIX_SUBSECTIONS[name], []).append(body)
        itemized = bool(sections) and not any(
            name.startswith(_APPENDIX_PREFIXES) and name not in APPENDIX_SUBSECTIONS for name, _body in subsections
        )
        appendices.append((index, _appendix_label(index, heading), sections, itemized))
    return appendices


def _section_items(lines: list[str], *, legacy_reflection: bool = False) -> list[tuple[int | None, str]]:
    paragraphs: list[tuple[int | None, str]] = []
    items: list[tuple[int | None, str]] = []
    number: int | None = None
    seen_list = False
    for token in MarkdownIt().parse("\n".join(lines)):
        if token.level == 0 and token.type in {"ordered_list_open", "bullet_list_open"}:
            seen_list = True
            start = token.attrGet("start")
            number = int(start if start is not None else 1) if token.type == "ordered_list_open" else None
        elif token.level == 1 and token.type == "list_item_open" and token.map is not None:
            items.append((number, "\n".join(lines[token.map[0] : token.map[1]]).strip()))
            if number is not None:
                number += 1
        elif not seen_list and token.type == "paragraph_open" and token.level == 0 and token.map is not None:
            paragraphs.append((None, "\n".join(lines[token.map[0] : token.map[1]]).strip()))
    if legacy_reflection:
        if not (paragraphs and items):
            return [(None, item) for _, item in items or paragraphs]
        items = [(None if number == 0 else number, item) for number, item in items]
    return paragraphs + items


def _continued_over_headings(lines: list[str], items: list[tuple[int | None, str]]) -> list[tuple[int | None, str]]:
    """小見出しごとに番号を振り直した項目を、文書順の通し番号にそろえる。  pyfltr: allow-comment

    同じ小見出しの中で番号が重なる項目は変えず、呼び出し元の重なりの検査に渡す。  pyfltr: allow-comment
    """
    sections = [body for _name, body in _h3_section_bodies(lines)]
    lead = lines[: len(lines) - sum(len(body) + 1 for body in sections)]
    numbers = [[number for number, _item in _section_items(part) if number is not None] for part in (lead, *sections)]
    everything = [number for part in numbers for number in part]
    if len(set(everything)) == len(everything) or any(len(set(part)) != len(part) for part in numbers):
        return items
    return [(index, item) for index, (_number, item) in enumerate(items, 1)]


def numbered_items(original: str, heading: str) -> list[tuple[int, str, str | None]]:
    """本文の節と追記の決めたH3の項目を、番号と出所（追記の項目なら追記の表示名、本文ならNone）とともに返す。

    完成条件を小見出しで分けて番号を振り直した本文は、文書順の通し番号で扱う。  pyfltr: allow-comment
    番号付きリストの表示番号を先に確保し、無番号の項目へ残る最小の番号を文書順に割り当てる。  pyfltr: allow-comment
    追記に項目があれば、番号の重なりと欠けを拒否する。  pyfltr: allow-comment
    """
    name = f"{heading}（追加）"
    appendix: list[tuple[int | None, str, str | None]] = [
        (number, item, label)
        for _index, label, sections, _itemized in _appendix_sections(original)
        for body in sections.get(heading, [])
        for number, item in _section_items(body)
    ]
    lines = last_h2_section_lines(original, heading) or []
    body_items = _section_items(lines, legacy_reflection=heading == _REFLECTION_HEADING and not appendix)
    if heading == _CONDITION_HEADING:
        body_items = _continued_over_headings(lines, body_items)
    body: list[tuple[int | None, str, str | None]] = [(number, item, None) for number, item in body_items]
    entries = body + appendix
    reserved = [number for number, _item, _label in entries if number is not None]
    if len(set(reserved)) != len(reserved):
        duplicated = sorted({number for number in reserved if reserved.count(number) > 1})
        raise ValueError(
            f"{heading}に同じ表示番号がある: {'、'.join(map(str, duplicated))}。"
            "順序付きリストの開始番号が重ならないようWIの本文を見直す"
            + ("。追記の項目は本文と前の追記の番号から続けて付ける" if appendix else "")
        )
    used = set(reserved)
    numbered: list[tuple[int, str, str | None]] = []
    next_number = 1
    for number, item, label in entries:
        if number is None:
            while next_number in used:
                next_number += 1
            number = next_number
            next_number += 1
        numbered.append((number, item, label))
    missing = sorted(set(range(1, len(numbered) + 1)) - {number for number, _item, _label in numbered})
    if appendix and missing:
        raise ValueError(
            f"{heading}と追記の### {name}の番号に欠けがある: {'、'.join(map(str, missing))}。"
            "追記の項目は本文と前の追記の番号から続けて付ける"
        )
    return numbered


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
                f"WIの本文の表示見出しの添付の件数（{count}件）と、本文の後の添付一覧の行が一致しない: {header}。"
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
            raise ValueError(f"WIの本文の表示見出しが不正か対象WI名と一致しない: {header}。{_ORIGINAL_GUIDANCE}")
        text = _show_body(content, match["attachments"], header)
    if text.startswith("---\n"):
        if parse_frontmatter(text) is None:
            raise ValueError(f"WIの本文の先頭のfrontmatterを読めない。{_ORIGINAL_GUIDANCE}")
    elif _frontmatter_after_prelude(text) or _SHOW_WI.fullmatch(text.partition("\n")[0]):
        raise ValueError(f"WIのfrontmatterが本文の先頭に無い。{_ORIGINAL_GUIDANCE}")
    return text


def required_counts(original: str) -> tuple[int, int | None] | None:
    original = normalize_wi_original(original)
    parsed = parse_frontmatter(original)
    metadata = parsed[0] if parsed is not None else {}
    sections = {name for name, _has_body in h2_sections(original)}
    kind = normalized_wi_type(metadata.get("type"))
    if kind == "awi" and metadata.get("source") and not sections & {"適用範囲", "実現性"}:
        return len(completion_conditions(original)), len(numbered_items(original, _REFLECTION_HEADING))
    if kind != "uwi" and "完成条件" in sections:
        return len(completion_conditions(original)), None
    return None


def condition_requirements(originals: Mapping[str, str]) -> dict[str, tuple[int, int | None]]:
    return {name: counts for name, original in originals.items() if (counts := required_counts(original)) is not None}


def read_wi_originals(path: pathlib.Path, names: Set[str]) -> dict[str, tuple[pathlib.Path, str]]:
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
        paths = {name: pathlib.Path(data[name]) for name in sorted(names)}
        return {
            name: (original, normalize_wi_original(original.read_text(encoding="utf-8"), name))
            for name, original in paths.items()
        }
    except (OSError, ValueError) as error:
        raise ValueError(f"評価用WIの一覧を読み込めない: {path}: {error}。一覧と保存本文を直して再準備する") from error


type _Verdict = Literal["達成", "未達", "根拠不足"]
type _QuoteVerdict = _Verdict | Literal["除外"]
type _Requirement = tuple[str, _Verdict, str]


def contract_text(input_value: str) -> str:
    value = normalize_newlines(input_value).strip()
    if "\n" in value:
        return value
    path = pathlib.Path(value)
    if path.is_file():
        return path.read_text(encoding="utf-8")
    raise ValueError("review_contractには実在する契約ファイルか、条項・内容・出典を記した3行を指定する")


def completion_conditions(original: str) -> list[tuple[int, str]]:
    return [(number, item) for number, item, _label in numbered_items(original, _CONDITION_HEADING)]


def _normalized_condition(text: str) -> str:
    return " ".join(re.sub(r"<br\s*/?>", " ", text, flags=re.IGNORECASE).split())


def excluded_reflections(original: str) -> set[int]:
    section = "\n".join(last_h2_section_lines(original, _REFLECTION_HEADING) or [])
    match = re.search(r"(?m)^採らないもの[:：]\s*$", section)
    if match is None:
        return set()
    remaining = section[match.end() :]
    return {
        number for number, item, label in numbered_items(original, _REFLECTION_HEADING) if label is None and item in remaining
    }


def _condition_reference(content: str, original_path: pathlib.Path | None, number: str) -> bool:
    if original_path is None:
        return False
    text = re.sub(r"^参照[:：]\s*", "", content).replace("`", "")
    return text == f"{original_path}「完成条件」項目{number}" or any(
        text == f"{original_path}{separator}完成条件{space}{number}{closing}"
        for separator, closing in (("#", ""), ("「", "」"))
        for space in ("", " ")
    )


def condition_rows(text: str) -> list[list[str]]:
    tokens = MarkdownIt("commonmark").enable("table").parse(text)
    rows: list[list[str]] = []
    row: list[str] | None = None
    header: list[str] = []
    columns = ["WI", "条件番号", "区分", "内容", "出典"]
    for token in tokens:
        if token.type == "table_open":
            header = []
        elif token.type == "tr_open":
            row = []
        elif token.type == "inline" and row is not None:
            row.append(token.content.strip())
        elif token.type == "tr_close" and row is not None:
            cells = list(row)
            if not header:
                header = cells
            elif set(columns).issubset(header) and len(cells) == len(header):
                fields = [cells[header.index(column)] for column in columns]
                rows.append([*(field.strip("`") for field in fields[:3]), *fields[3:]])
            row = None
    return rows


_UNESCAPED_PIPE = re.compile(r"(?<!\\)\|")
_DELIMITER_CELL = re.compile(r":?-+:?")


def _overflowing_rows(text: str) -> list[str]:
    """見出しより欄の多い条件表の行を、位置と`\\|`の書き方とともに示す。  pyfltr: allow-comment

    表の解析は見出しより多い欄を捨てるため、内容の`|`で列が崩れた行は別の理由で拒否される。
    """
    errors: list[str] = []
    width: int | None = None
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped.startswith("|"):
            width = None
            continue
        cells = [cell.strip() for cell in _UNESCAPED_PIPE.split(stripped.strip("|"))]
        if width is None:
            width = len(cells) if {"WI", "条件番号", "区分", "内容", "出典"}.issubset(cells) else 0
        elif width and len(cells) > width and not all(_DELIMITER_CELL.fullmatch(cell) for cell in cells):
            label = f"{cells[0].strip('`')} {cells[1].strip('`')}（{number}行目）"
            errors.append(f"{label}: 欄が見出しより多い（{len(cells)}/{width}）。内容の`|`は`\\|`と書く")
    return errors


def _quote_range(source: str, name: str) -> tuple[int | None, int]:
    match = re.fullmatch(rf"(?:{re.escape(name)} )?引用([1-9][0-9]*)(?:-([1-9][0-9]*))?", source)
    if match is None:
        return None, 0
    first = int(match.group(1))
    last = int(match.group(2) or first)
    return (first, last) if first <= last else (None, 0)


def _condition_number_details(rows: list[list[str]]) -> str:
    sections: dict[str, list[str]] = {}
    for _name, number, section, _content, _source in rows:
        sections.setdefault(number, []).append(section)
    return "、".join(
        f"{number or '空欄'}（{'、'.join(kinds)}）" for number, kinds in sections.items() if not number or len(kinds) > 1
    )


def _supplement_numbers(numbered: Mapping[str, str], *, appendix: bool) -> str:
    numbers = "、".join(numbered) or "なし"
    return (
        f"使用する補足条件の番号: {numbers}。"
        "## 完成条件の番号付きリストの表示番号を保ち、無番号の項目には残る番号を上から順に割り当てる"
        + ("。追記の### 完成条件（追加）の項目は本文と前の追記から続く番号を使う" if appendix else "")
    )


def _appendix_labels(original: str, heading: str) -> dict[int, str]:
    return {number: label for number, _item, label in numbered_items(original, heading) if label is not None}


def _add_appendix_missing(missing: dict[str, dict[str, list[int]]], labels: Mapping[int, str], kind: str, number: int) -> None:
    if number in labels:
        missing.setdefault(labels[number], {"反映内容": [], "完成条件": [], "引用": []})[kind].append(number)


def _appendix_missing_errors(name: str, missing: Mapping[str, dict[str, list[int]]]) -> list[str]:
    errors = []
    for label, kinds in missing.items():
        listed = "、".join(f"{kind}{'・'.join(map(str, numbers))}" for kind, numbers in kinds.items() if numbers)
        errors.append(
            f"{name}: {label}の項目に対応する行が無い: {listed}。"
            "追記の項目も本文から続く番号で出典に書く（主要完成状態は`反映内容N`、"
            "補足条件は条件番号Nと`完成条件N`、原文照合は`引用N`）"
        )
    return errors


def _unitemized_appendix_errors(name: str, original: str, rows: list[list[str]]) -> list[str]:
    errors = []
    for index, label, _sections, itemized in _appendix_sections(original):
        if itemized or any(re.search(rf"追記{index}(?![0-9])", row[4]) for row in rows):
            continue
        headings = "・".join(f"### {heading}" for heading in APPENDIX_SUBSECTIONS)
        errors.append(
            f"{name}: {label}に対応する行が無い。{headings}を持たない追記は項目ごとに数えないため、"
            f"出典を`追記{index}`とする行（追記が足した要求の主要完成状態、要求を含まなければ除外の理由を書いた行）を1行以上足す"
        )
    return errors


def validate(
    text: str,
    required: Mapping[str, tuple[int, int | None]],
    *,
    originals: Mapping[str, str] | None = None,
    original_paths: Mapping[str, pathlib.Path] | None = None,
) -> None:
    rows = condition_rows(text)
    errors: list[str] = _overflowing_rows(text)
    for name, (count, reflection_count) in required.items():
        own = [row for row in rows if row[0] == name]
        major = sum(row[2] == "主要完成状態" for row in own)
        supplements = sum(row[2] == "補足条件" for row in own)
        major_minimum = int(reflection_count is not None)
        original = (originals or {}).get(name, "")
        condition_labels = _appendix_labels(original, _CONDITION_HEADING)
        numbers_hint = partial(_supplement_numbers, appendix=bool(condition_labels))
        sections = "## 完成条件と追記の### 完成条件（追加）" if condition_labels else "## 完成条件"
        if major < major_minimum or supplements < count:
            guidance = f"。{sections}の各項目から補足条件を1行ずつ、計{count}行作る" if count else ""
            errors.append(f"{name}: 主要完成状態 {major}/{major_minimum}件、補足条件 {supplements}/{count}件{guidance}")
        if details := _condition_number_details(own):
            errors.append(
                f"{name}: 条件番号が不正または重複: {details}。原文照合・主要完成状態・補足条件の間でも条件番号を重ねない"
            )
        reflection_labels = _appendix_labels(original, _REFLECTION_HEADING)
        quote_labels = appendix_quote_labels(original)
        appendix_missing: dict[str, dict[str, list[int]]] = {}

        origin_rows = [(_quote_range(row[4], name), row[3]) for row in own if row[2] == "原文照合" and bool(row[3])]
        for (first, last), content in origin_rows:
            if first is not None and last != first and "除外" not in content:
                errors.append(f"{name}: 引用{first}-{last} の範囲の原文照合行は、同じ理由で除外する引用にだけ使う")
        for index, _ in enumerate(quoted_passages(original), 1):
            reference = f"引用{index}"
            if sum(first is not None and first <= index <= last for (first, last), _ in origin_rows) != 1:
                errors.append(f"{name}: {reference} に対応する原文照合行が無いか重複している")
                _add_appendix_missing(appendix_missing, quote_labels, "引用", index)
        numbered = {str(number): item for number, item in completion_conditions(original)}
        original_path = (original_paths or {}).get(name)
        excluded = excluded_reflections(original)
        for row in own:
            reflections = {int(number) for number in re.findall(r"反映内容([1-9][0-9]*)", row[4])}
            if (
                row[2] == "主要完成状態"
                and (
                    (reflections and reflections <= excluded)
                    or (
                        re.search(r"背景|比較候補|調査結果と判断根拠|不実施", row[4])
                        and not re.search(r"反映内容[1-9][0-9]*|完成条件|目的|原因分析", row[4])
                    )
                )
                and not re.search(r"除外|不採用|実施しない|対象外", row[3])
            ):
                errors.append(f"{name}: 条件 {row[1]} は背景・比較候補・不実施の説明だけを実装義務の出典にしている")
            if row[2] != "補足条件" or originals is None or name not in originals:
                continue
            number = row[1]
            if number not in numbered:
                errors.append(f"{name}: WIの本文にない補足条件 {number}。{numbers_hint(numbered)}")
                continue
            content = _normalized_condition(row[3])
            original_item = " ".join(numbered[number].split())
            expected = re.sub(r"^(?:[0-9]+[.)]|[-+*]) ", "", original_item)
            accepted = {
                expected,
                original_item,
                f"{number}. {expected}",
                f"{number}) {expected}",
            }
            if (
                content not in accepted
                and " ".join(row[3].split()) not in accepted
                and not _condition_reference(content, original_path, number)
            ):
                reference = f"参照: {original_path}「完成条件」項目{number}"
                hint = "内容欄にWIの本文の項目の全文を書く。折返しには空白1個か <br> を残し、縦棒は \\| とする"
                if _condition_reference(_normalized_condition(reference), original_path, number):
                    escaped_reference = reference.replace("|", r"\|")
                    hint += f"。参照で書く場合は「{escaped_reference}」を内容欄へ貼る"
                errors.append(f"{name}: 補足条件 {number} がWIの本文の項目の全文と一致しない。{hint}")
        present = {row[1] for row in own if row[2] == "補足条件"}
        for number in numbered:
            if number not in present:
                errors.append(f"{name}: WIの本文の補足条件 {number} が表にない。{numbers_hint(numbered)}")
                _add_appendix_missing(appendix_missing, condition_labels, "完成条件", int(number))
        covered = {int(number) for row in own for number in re.findall(r"反映内容([1-9][0-9]*)(?![0-9])", row[4])}
        original_reflections = numbered_items(original, _REFLECTION_HEADING) if reflection_count is not None else []
        expected_reflections = (
            [number for number, _item, _label in original_reflections]
            if original_reflections
            else list(range(1, (reflection_count or 0) + 1))
        )
        uncovered = [number for number in expected_reflections if number not in covered]
        if uncovered:
            errors.append(
                f"{name}: 出典に対応する行が無い項目: {'、'.join(f'反映内容{number}' for number in uncovered)}。"
                "各項目の主要完成状態または除外理由を記した行を追加し、出典へ`反映内容N`を記す"
            )
        for number in uncovered:
            _add_appendix_missing(appendix_missing, reflection_labels, "反映内容", number)
        errors.extend(_appendix_missing_errors(name, appendix_missing))
        if originals is not None and name in originals:
            errors.extend(_unitemized_appendix_errors(name, original, own))
    if errors:
        raise ValueError("\n".join(errors))


def _section_passages(lines: list[str], heading: str) -> list[tuple[str, bool]]:
    return [
        (token.content.rstrip("\n"), heading == QUOTATION_HEADING and token.info.strip() == "text")
        if token.type == "fence"
        else ("\n".join(lines[token.map[0] : token.map[1]]), True)
        for token in MarkdownIt().parse("\n".join(lines))
        if token.level == 0 and token.map is not None
    ]


def _appendix_quote_passages(original: str) -> list[tuple[str, bool, str]]:
    return [
        (text, parse_markdown, label)
        for _index, label, sections, _itemized in _appendix_sections(original)
        for body in sections.get(QUOTATION_HEADING, [])
        for text, parse_markdown in _section_passages(body, QUOTATION_HEADING)
    ]


def _origin_passages(original: str, heading: str) -> list[tuple[str, bool]]:
    passages = _section_passages(last_h2_section_lines(original, heading) or [], heading)
    if heading == QUOTATION_HEADING:
        passages += [(text, parse_markdown) for text, parse_markdown, _label in _appendix_quote_passages(original)]
    return passages


def appendix_quote_labels(original: str) -> dict[int, str]:
    start = len(quoted_passages(original)) - len(passages := _appendix_quote_passages(original))
    return {start + offset: label for offset, (_text, _parse, label) in enumerate(passages, 1)}


_LEGACY_QUOTE_LABEL = re.compile(r"(?:本人|ユーザー)の発話（統括会話 [^\n]+）[:：]")
_LEGACY_QUOTE_ITEM = re.compile(r"[-+*] +「(.+)」[。]?", re.DOTALL)


def _legacy_quotes(original: str) -> list[str]:
    if "の発話（統括会話 " not in original:
        return []
    original = normalize_newlines(original).lstrip("\ufeff")
    parsed = parse_frontmatter(original)
    lines = (parsed[1] if parsed is not None else original).split("\n")
    tokens = MarkdownIt().parse("\n".join(lines))
    passages = []
    for index, token in enumerate(tokens):
        if token.level == 0 and token.type == "heading_open" and token.tag == "h2":
            break
        if token.level != 0 or token.type != "paragraph_open" or token.map is None:
            continue
        start, end = token.map
        if end != start + 1 or index + 3 >= len(tokens) or not _LEGACY_QUOTE_LABEL.fullmatch(lines[start]):
            continue
        following = tokens[index + 3]
        if following.type != "bullet_list_open" or following.map is None:
            continue
        next_start = following.map[0]
        for item in tokens[index + 4 :]:
            if item.type == "bullet_list_close" and item.level == 0:
                break
            if item.level == 1 and item.type == "list_item_open" and item.map is not None:
                item_start, item_end = item.map
                if item_start != next_start:
                    break
                content = "\n".join(lines[item_start:item_end]).rstrip()
                next_start = item_start + content.count("\n") + 1
                if match := _LEGACY_QUOTE_ITEM.fullmatch(content):
                    passages.append(match[1])
    return passages


def quoted_passages(original: str) -> list[str]:
    return _legacy_quotes(original) + [text for text, _ in _origin_passages(original, QUOTATION_HEADING)]
