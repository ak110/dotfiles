"""生成側と受信側が共有する、実行レビュー条件表の構造契約。"""

from __future__ import annotations

import json
import pathlib
import re
from collections.abc import Mapping, Set

from markdown_it import MarkdownIt

from agent_toolkit._common.frontmatter import normalize_newlines, parse_frontmatter
from agent_toolkit._common.markdown_headings import h2_sections, last_h2_section_items, last_h2_section_lines
from agent_toolkit._common.wi_layout import normalized_wi_type


def required_counts(original: str) -> tuple[int, int | None] | None:
    parsed = parse_frontmatter(normalize_newlines(original).lstrip("\ufeff"))
    metadata = parsed[0] if parsed is not None else {}
    sections = {name for name, _has_body in h2_sections(original)}
    kind = normalized_wi_type(metadata.get("type"))
    if kind == "awi" and metadata.get("source") and not sections & {"適用範囲", "実現性"}:
        return len(completion_conditions(original)), len(last_h2_section_items(original, "反映内容と反映先"))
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
        missing = sorted(names - data.keys())
        if missing:
            raise ValueError(f"保存本文の指定が無い: {', '.join(missing)}")
        paths = {name: pathlib.Path(data[name]) for name in sorted(names)}
        return {name: (original, original.read_text(encoding="utf-8")) for name, original in paths.items()}
    except (OSError, ValueError) as error:
        raise ValueError(f"評価用WI原本を読み込めない: {path}: {error}。一覧と保存本文を直して再準備する") from error


def completion_conditions(original: str) -> list[tuple[int, str]]:
    lines = last_h2_section_lines(original, "完成条件") or []
    items: list[tuple[int | None, str]] = []
    number: int | None = None
    for token in MarkdownIt().parse("\n".join(lines)):
        if token.level == 0 and token.type in {"ordered_list_open", "bullet_list_open"}:
            start = token.attrGet("start")
            number = int(start if start is not None else 1) if token.type == "ordered_list_open" else None
        elif token.level == 1 and token.type == "list_item_open" and token.map is not None:
            item = "\n".join(lines[token.map[0] : token.map[1]]).strip()
            items.append((number, item))
            if number is not None:
                number += 1
    if not items:
        return list(enumerate(last_h2_section_items(original, "完成条件"), 1))

    reserved = [number for number, _ in items if number is not None]
    used = set(reserved)
    if len(used) != len(reserved):
        raise ValueError("完成条件に同じ表示番号がある。順序付きリストの開始番号が重ならないよう原本を見直す")
    conditions = []
    next_number = 1
    for number, item in items:
        if number is not None:
            conditions.append((number, item))
        else:
            while next_number in used:
                next_number += 1
            conditions.append((next_number, item))
            next_number += 1
    return conditions


def _normalized_condition(text: str) -> str:
    return " ".join(re.sub(r"<br\s*/?>", " ", text, flags=re.IGNORECASE).split())


def excluded_reflections(original: str) -> set[int]:
    section = "\n".join(last_h2_section_lines(original, "反映内容と反映先") or [])
    match = re.search(r"(?m)^採らないもの[:：]\s*$", section)
    if match is None:
        return set()
    remaining = section[match.end() :]
    return {index for index, item in enumerate(last_h2_section_items(original, "反映内容と反映先"), 1) if item in remaining}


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


def _supplement_numbers(numbered: Mapping[str, str]) -> str:
    numbers = "、".join(numbered) or "なし"
    return (
        f"使用する補足条件の番号: {numbers}。"
        "## 完成条件の番号付きリストの表示番号を保ち、無番号の項目には残る番号を上から順に割り当てる"
    )


def validate(
    text: str,
    required: Mapping[str, tuple[int, int | None]],
    *,
    originals: Mapping[str, str] | None = None,
    original_paths: Mapping[str, pathlib.Path] | None = None,
) -> None:
    rows = condition_rows(text)
    errors: list[str] = []
    for name, (count, reflection_count) in required.items():
        own = [row for row in rows if row[0] == name]
        major = sum(row[2] == "主要完成状態" for row in own)
        supplements = sum(row[2] == "補足条件" for row in own)
        major_minimum = int(reflection_count is not None)
        if major < major_minimum or supplements < count:
            guidance = f"。## 完成条件の各項目から補足条件を1行ずつ、計{count}行作る" if count else ""
            errors.append(f"{name}: 主要完成状態 {major}/{major_minimum}件、補足条件 {supplements}/{count}件{guidance}")
        if details := _condition_number_details(own):
            errors.append(
                f"{name}: 条件番号が不正または重複: {details}。原文照合・主要完成状態・補足条件の間でも条件番号を重ねない"
            )
        original = (originals or {}).get(name, "")
        origin_rows = [(_quote_range(row[4], name), row[3]) for row in own if row[2] == "原文照合" and bool(row[3])]
        for (first, last), content in origin_rows:
            if first is not None and last != first and "除外" not in content:
                errors.append(f"{name}: 引用{first}-{last} の範囲の原文照合行は、同じ理由で除外する引用にだけ使う")
        for index, _ in enumerate(quoted_passages(original), 1):
            reference = f"引用{index}"
            if sum(first is not None and first <= index <= last for (first, last), _ in origin_rows) != 1:
                errors.append(f"{name}: {reference} に対応する原文照合行が無いか重複している")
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
                errors.append(f"{name}: 原本にない補足条件 {number}。{_supplement_numbers(numbered)}")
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
                hint = "内容欄に原本の項目の全文を書く。折返しには空白1個か <br> を残し、縦棒は \\| とする"
                if _condition_reference(_normalized_condition(reference), original_path, number):
                    escaped_reference = reference.replace("|", r"\|")
                    hint += f"。参照で書く場合は「{escaped_reference}」を内容欄へ貼る"
                errors.append(f"{name}: 補足条件 {number} が原本の全文と一致しない。{hint}")
        present = {row[1] for row in own if row[2] == "補足条件"}
        for number in numbered:
            if number not in present:
                errors.append(f"{name}: 原本の補足条件 {number} が表にない。{_supplement_numbers(numbered)}")
        covered = {int(number) for row in own for number in re.findall(r"反映内容([1-9][0-9]*)(?![0-9])", row[4])}
        uncovered = [f"反映内容{number}" for number in range(1, (reflection_count or 0) + 1) if number not in covered]
        if uncovered:
            errors.append(
                f"{name}: 出典に対応する行が無い項目: {'、'.join(uncovered)}。"
                "各項目の主要完成状態または除外理由を記した行を追加し、出典へ`反映内容N`を記す"
            )
    if errors:
        raise ValueError("\n".join(errors))


_QUOTED_HEADING = "ユーザー指摘の逐語引用"


def _origin_passages(original: str, heading: str) -> list[tuple[str, bool]]:
    lines = last_h2_section_lines(original, heading) or []
    return [
        (token.content.rstrip("\n"), heading == _QUOTED_HEADING and token.info.strip() == "text")
        if token.type == "fence"
        else ("\n".join(lines[token.map[0] : token.map[1]]), True)
        for token in MarkdownIt().parse("\n".join(lines))
        if token.level == 0 and token.map is not None
    ]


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
    return _legacy_quotes(original) + [text for text, _ in _origin_passages(original, _QUOTED_HEADING)]


_SENTENCE_CLOSERS = r"[」』）】”’)\]}］｝]*"
_CODE_OR_SENTENCE_END = re.compile(
    r"(?<!`)(?P<ticks>`+)(?!`)[\s\S]*?(?<!`)(?P=ticks)(?!`)"
    rf"|[。！？]{_SENTENCE_CLOSERS}|[.!?]{_SENTENCE_CLOSERS}(?=\s|$)"
)


def _requirement_units(passage: str) -> list[str]:
    lines = [re.sub(r"^\s*(?:> *)+", "", line) for line in passage.splitlines()]
    lines = [re.sub(r"^\s*(?:[-+*]|[0-9]+[.)]) +", "\n", line) for line in lines]
    units = []
    for paragraph in re.split(r"\n\s*\n", "\n".join(lines).strip()):
        text = " ".join(paragraph.split())
        start = 0
        for match in _CODE_OR_SENTENCE_END.finditer(text):
            if match["ticks"] is None:
                units.append(text[start : match.end()].strip())
                start = match.end()
        if tail := text[start:].strip():
            units.append(tail)
    return units


def _fence_unit(text: str) -> list[str]:
    return [unit] if (unit := " ".join(text.split())) else []


def _markdown_requirement_units(passage: str) -> list[str]:
    passage = normalize_newlines(passage)
    lines = passage.split("\n")
    end = 0
    units: list[str] = []
    for token in MarkdownIt().parse(passage):
        if token.type != "fence" or token.map is None:
            continue
        start, stop = token.map
        units.extend(_requirement_units("\n".join(lines[end:start])))
        units.extend(_fence_unit(token.content))
        end = stop
    units.extend(_requirement_units("\n".join(lines[end:])))
    return units


def origin_units(original: str) -> list[list[str]]:
    passages = [
        (text, parse_markdown)
        for heading in (_QUOTED_HEADING, "ユーザーコメント", "回答")
        for text, parse_markdown in _origin_passages(original, heading)
    ]
    return [_requirement_units(text) for text in _legacy_quotes(original)] + [
        (_markdown_requirement_units(text) if parse_markdown else _fence_unit(text)) for text, parse_markdown in passages
    ]


def _raw_origin_units(original: str) -> set[str]:
    original = normalize_newlines(original).lstrip("\ufeff")
    parsed = parse_frontmatter(original)
    metadata, body = parsed if parsed is not None else ({}, original)
    sections = {name for name, _has_body in h2_sections(body)}
    if "完成条件" in sections or metadata.get("source"):
        return set()
    if parsed is not None and normalized_wi_type(metadata.get("type")) != "awi":
        return set()
    if parsed is None and sections & {"反映内容と反映先", "適用範囲", "実現性", "ユーザー指摘の逐語引用"}:
        return set()
    lines = body.split("\n")
    tokens = MarkdownIt().parse(body)
    excluded_sections = {"処理結果", "ユーザー指摘の逐語引用", "ユーザーコメント", "回答"}
    excluded = False
    units: set[str] = set()
    for index, token in enumerate(tokens):
        if token.type == "heading_open" and token.level == 0 and token.tag == "h2":
            excluded = tokens[index + 1].content in excluded_sections
        if not excluded and token.type == "paragraph_open" and token.map is not None:
            start, end = token.map
            units.update(_requirement_units("\n".join(lines[start:end])))
            if end > start + 1:
                units.update(unit for line in lines[start:end] for unit in _requirement_units(line))
    return units


_EXCLUSIONS = r"(失効|割当外|投入元で完了|回答済み|背景|重複)"
_NUMBER_RANGE = r"([1-9][0-9]*)(?:-([1-9][0-9]*))?"


_REQUIREMENT_REFERENCE = re.compile(r"原文要求([1-9][0-9]*(?:[・〜～][1-9][0-9]*)*)")


def requirement_references(evidence: str) -> dict[str, None]:
    numbers: dict[str, None] = {}
    for group in _REQUIREMENT_REFERENCE.findall(evidence):
        for item in group.split("・"):
            first, _, last = item.replace("～", "〜").partition("〜")
            if last and "〜" not in last and int(first) < int(last):
                numbers.update(dict.fromkeys(str(number) for number in range(int(first), int(last) + 1)))
            else:
                numbers.update(dict.fromkeys(part for part in item.replace("～", "〜").split("〜")))
    return numbers


def pending_observation_verdict(verdict: str, evidence: str) -> bool:
    return verdict == "根拠不足" and bool(re.fullmatch(r"(?:延期|公開後)(?:[:：。]\s*|\s+)\S.*", evidence))


def _validate_passage(
    label: str,
    units: list[str],
    matching: list[tuple[str, str]],
    exclusions: dict[int, list[str]],
    requirements: Mapping[str, tuple[str, str, str]],
    *,
    matched_deferred: set[str] | None,
) -> list[str]:
    if len(matching) != 1:
        return [f"{label}: 判定が無いか重複している"]
    verdict, evidence = matching[0]
    deferred = matched_deferred is not None and pending_observation_verdict(verdict, evidence)
    if not deferred and verdict in {"未達", "根拠不足"}:
        return [f"{label}: {verdict}"]

    numbers = requirement_references(evidence) if verdict == "達成" or deferred else {}
    pending = {index: unit for index, unit in enumerate(units, 1) if index not in exclusions}
    errors = []
    has_deferred_unit = False
    for number in numbers:
        quote, status, reason = requirements.get(number, ("", "", ""))
        deferred_unit = deferred and pending_observation_verdict(status, reason)
        index = next((index for index, unit in pending.items() if unit == quote), None)
        if index is None or (status != "達成" and not deferred_unit):
            status_label = "判定" if deferred else "達成判定"
            errors.append(f"{label}: 原文要求{number}の逐語・{status_label}を照合できない")
        else:
            del pending[index]
            has_deferred_unit |= deferred_unit
            if deferred_unit and matched_deferred is not None:
                matched_deferred.add(number)
    if deferred and not has_deferred_unit:
        errors.append(f"{label}: 延期した原文要求行の参照が無い")
    if verdict == "達成" and not numbers:
        errors.append(f"{label}: 達成した原文要求行の参照が無い")
    if verdict == "除外" and not exclusions:
        errors.append(f"{label}: 原文単位ごとの除外が無い")
    for index, excluded in exclusions.items():
        if len(excluded) > 1:
            errors.append(f"{label}.{index}: 原文単位の判定が重複している")
    for index, unit in pending.items():
        errors.append(f"{label}.{index}: 原文要求の達成または除外の判定が無い: {unit}")
    if pending and numbers:
        errors.append(
            f"{label}: 根拠から読んだ原文要求の番号は{'・'.join(numbers)}。"
            "複数の番号は`原文要求1・2・3`の中黒か`原文要求1〜3`の範囲で書く"
        )
    for index in exclusions.keys() - set(range(1, len(units) + 1)):
        errors.append(f"{label}.{index}: 原本にない原文単位を除外している")
    return errors


def validate_origin_verdicts(result: str, originals: Mapping[str, str], *, pending_observation: bool = False) -> None:
    quotes: dict[str, dict[int, list[tuple[str, str]]]] = {}
    requirements: dict[str, dict[str, tuple[str, str, str]]] = {}
    exclusions: dict[str, dict[int, dict[int, list[str]]]] = {}
    whole_blocks: dict[str, dict[int, list[str]]] = {}
    errors = []
    for line in result.splitlines():
        if match := re.fullmatch(
            r"(\S+) 引用照合([1-9][0-9]*)(?:-([1-9][0-9]*))?: (達成|未達|根拠不足|除外) — 根拠: (\S.*)", line
        ):
            name, first, last, verdict, evidence = match.groups()
            if last is not None and (verdict != "除外" or int(last) <= int(first)):
                errors.append(f"{name} 引用照合{first}-{last}: 範囲は同じ理由で除外する連続した引用にだけ使う")
                continue
            for index in range(int(first), int(last or first) + 1):
                quotes.setdefault(name, {}).setdefault(index, []).append((verdict, evidence))
        if match := re.fullmatch(
            rf"(\S+) 引用除外{_NUMBER_RANGE}(?:\.{_NUMBER_RANGE})?: {_EXCLUSIONS} — 根拠: (\S.*)",
            line,
        ):
            name, block, block_last, unit, unit_last, _, evidence = match.groups()
            blocks = range(int(block), int(block_last or block) + 1)
            if (block_last is not None and (unit is not None or int(block_last) <= int(block))) or (
                unit_last is not None and int(unit_last) <= int(unit)
            ):
                errors.append(f"{name} 引用除外{block}: 範囲の指定が不正")
                continue
            for index in blocks:
                if unit is None:
                    whole_blocks.setdefault(name, {}).setdefault(index, []).append(evidence)
                    continue
                for number in range(int(unit), int(unit_last or unit) + 1):
                    exclusions.setdefault(name, {}).setdefault(index, {}).setdefault(number, []).append(evidence)
        if match := re.fullmatch(r"(\S+) 原文要求([1-9][0-9]*)「(.+)」: (達成|未達|根拠不足) — 根拠: (\S.*)", line):
            name, index, quote, verdict, evidence = match.groups()
            rows = requirements.setdefault(name, {})
            accepted = verdict == "達成" or (pending_observation and pending_observation_verdict(verdict, evidence))
            if name in originals and (index in rows or not accepted):
                errors.append(f"{name} 原文要求{index}: 重複または{verdict}")
            rows[index] = (" ".join(quote.split()), verdict, evidence)
    for name, original in originals.items():
        passages = origin_units(original)
        recorded = requirements.get(name, {})
        raw_units = _raw_origin_units(original)
        if raw_units:
            if not any(
                quote in raw_units
                and (verdict == "達成" or (pending_observation and pending_observation_verdict(verdict, evidence)))
                for quote, verdict, evidence in recorded.values()
            ):
                status_label = "受理可能な判定行" if pending_observation else "達成行"
                errors.append(f"{name}: 原文形式の本文に一致する原文要求の{status_label}が無い")
            allowed = raw_units | {unit for passage in passages for unit in passage}
            for number, (quote, _, _) in recorded.items():
                if quote not in allowed:
                    errors.append(f"{name} 原文要求{number}: 原文形式の本文または引用と一致しない")
        matched_deferred: set[str] = set()
        for index, passage in enumerate(passages, 1):
            block_exclusions = {unit: list(evidence) for unit, evidence in exclusions.get(name, {}).get(index, {}).items()}
            for evidence in whole_blocks.get(name, {}).get(index, []):
                for unit in range(1, len(passage) + 1):
                    block_exclusions.setdefault(unit, []).append(evidence)
            errors.extend(
                _validate_passage(
                    f"{name} 引用照合{index}",
                    passage,
                    quotes.get(name, {}).get(index, []),
                    block_exclusions,
                    recorded,
                    matched_deferred=matched_deferred if pending_observation else None,
                )
            )
        if pending_observation:
            for number, (quote, verdict, evidence) in recorded.items():
                if pending_observation_verdict(verdict, evidence) and number not in matched_deferred and quote not in raw_units:
                    errors.append(f"{name} 原文要求{number}: 延期を原本の本文・引用と照合できない")
            for index, matches in quotes.get(name, {}).items():
                if index > len(passages) and any(pending_observation_verdict(*match) for match in matches):
                    errors.append(f"{name} 引用照合{index}: 原本にない引用を延期している")
    if errors:
        raise ValueError("\n".join(errors))
