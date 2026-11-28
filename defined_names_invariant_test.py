"""定義済みの名前の一覧（`defined-names.md`）の各行が、定義元の文書と同期していることを検査する。  pyfltr: allow-comment

一覧は名前から定義元へ至る索引であり、定義そのものは定義元だけに置く。
定義元の改名・移動や名前の改名で一覧だけが古いまま残ると、名前を引いた書き手が存在しない定義を探すか、
撤去した名前を使い続ける。定義元の実在と、指定の節・冒頭（指定が無ければ文書全体）に名前が現れることを確かめる。
用語の出現を確かめる検査であり、用語を定義した文かは判定しない。
"""

from __future__ import annotations

import pathlib
import re

from _test_helpers import markdown_section_body, resolve_plugin_reference

_ROOT = pathlib.Path(__file__).resolve().parent
_LIST_PATH = pathlib.PurePosixPath("agent-toolkit/skills/atk-mode/references/defined-names.md")
_LIST_HEADING = "## 一覧"
_HEADER = ("名前", "指示対象", "定義元")
_SOURCE_PATTERN = re.compile(r"`([^`]+)`(?:(冒頭)|「([^」]+)」)?")


def _rows(text: str) -> list[tuple[str, str, str]]:
    section = text.split(f"\n{_LIST_HEADING}\n", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    rows: list[tuple[str, str, str]] = []
    for line in section.splitlines():
        if not line.startswith("| "):
            continue
        cells = tuple(cell.strip() for cell in line.strip().strip("|").split(" | "))
        if cells == _HEADER or set(line.replace("|", "").strip()) <= {"-", " "}:
            continue
        assert len(cells) == 3, f"一覧の行は3列で書く: {line}"
        rows.append((cells[0], cells[1], cells[2]))
    return rows


def _section_error(name: str, content: str, heading: str | None) -> str | None:
    try:
        body = markdown_section_body(content, heading)
    except ValueError as error:
        return str(error)
    if name in body or name in (heading or ""):
        return None
    return "指定の節に名前が現れない" if heading else "冒頭に名前が現れない"


def _find_violations(repo_root: pathlib.Path) -> list[str]:
    text = (repo_root / _LIST_PATH).read_text(encoding="utf-8")
    violations: list[str] = []
    rows = _rows(text)
    if not rows:
        return [f"{_LIST_PATH}: 「{_LIST_HEADING}」の表に行が無い"]
    for name, _target, source in rows:
        match = _SOURCE_PATTERN.fullmatch(source)
        if match is None:
            violations.append(f"{name}: 定義元の列を資料パスと節名か冒頭で示す: {source}")
            continue
        value = match.group(1)
        source_path = (
            resolve_plugin_reference(value, repo_root)
            if value.startswith(("agent-toolkit:", "agent-basics:"))
            else repo_root / value
        )
        if source_path is None or not source_path.is_file():
            violations.append(f"{name}: 定義元のファイルが無い: {match.group(1)}")
            continue
        content = source_path.read_text(encoding="utf-8")
        intro, heading = match.group(2, 3)
        if intro or heading:
            error = _section_error(name, content, heading)
            if error is not None:
                violations.append(f"{name}: {source}: {error}。定義のある箇所へ指定を直すか、指定箇所へ定義を置く")
        elif name not in content:
            violations.append(f"{name}: 定義元に名前が現れない: {value}")
    return violations


def test_defined_names_appear_in_their_sources() -> None:
    violations = _find_violations(_ROOT)
    assert not violations, "\n".join(violations)


def test_reports_missing_source_and_absent_name(tmp_path: pathlib.Path) -> None:
    (tmp_path / _LIST_PATH).parent.mkdir(parents=True)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/source.md").write_text(
        "# 用語\n\n計画担当は計画工程を担う主体を指す。\n\n"
        "```md\n## 役割\n```\n\n"
        "## 役割\n\n実装担当は実行工程を担う主体を指す。\n\n"
        "### 関連\n\n公開担当は公開工程を担う主体を指す。\n\n"
        "## 検証\n\n実行環境は検証を行う主体を指す。\n\n"
        "## 重複\n\n### 重複\n",
        encoding="utf-8",
    )
    (tmp_path / _LIST_PATH).write_text(
        "# 一覧\n\n## 一覧\n\n"
        "| 名前 | 指示対象 | 定義元 |\n| --- | --- | --- |\n"
        "| 計画担当 | 計画工程を担う主体 | `docs/source.md`冒頭 |\n"
        "| 実装担当 | 実行工程を担う主体 | `docs/source.md`「役割」 |\n"
        "| 公開担当 | 公開工程を担う主体 | `docs/source.md`「役割」 |\n"
        "| 実行環境 | 検証を行う主体 | `docs/source.md` |\n"
        "| 実装担当 | 実行工程を担う主体 | `docs/source.md`冒頭 |\n"
        "| 実行環境 | 検証を行う主体 | `docs/source.md`「役割」 |\n"
        "| 実装担当 | 実行工程を担う主体 | `docs/source.md`「担当」 |\n"
        "| 実装担当 | 実行工程を担う主体 | `docs/source.md`「重複」 |\n"
        "| 全体検証 | 全体の検証 | `docs/missing.md` |\n",
        encoding="utf-8",
    )

    assert _find_violations(tmp_path) == [
        "実装担当: `docs/source.md`冒頭: 冒頭に名前が現れない。定義のある箇所へ指定を直すか、指定箇所へ定義を置く",
        "実行環境: `docs/source.md`「役割」: 指定の節に名前が現れない。定義のある箇所へ指定を直すか、指定箇所へ定義を置く",
        "実装担当: `docs/source.md`「担当」: 見出し「担当」が0件ある。定義のある箇所へ指定を直すか、指定箇所へ定義を置く",
        "実装担当: `docs/source.md`「重複」: 見出し「重複」が2件ある。定義のある箇所へ指定を直すか、指定箇所へ定義を置く",
        "全体検証: 定義元のファイルが無い: docs/missing.md",
    ]
