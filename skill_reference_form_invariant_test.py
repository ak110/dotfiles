"""スキル配下のファイルへの参照が実在し、移動の追従を一括置換だけで済ませられる形で書かれていることを検査する。

スキルや資料を動かした時の追従は、「旧`<skill>/<相対パス>`→新`<skill>/<相対パス>`」の固定文字列の置換だけで済ませる。
そのため参照は、どこに書く場合も`<スキルのディレクトリ名>/<スキル内の相対パス>`が連続した文字列として現れる形に限る
（エージェント向け文書では`agent-toolkit:<skill>/references/<file>.md`の形）。
スキル名を欠く相対表記やスキル内のMarkdownリンクは、置換の対象に現れないため移動の後に古いまま残る。

個々のパスは列挙せず、リポジトリの全ファイルから参照を抜き出して確かめる。
テストコードは架空の配置を作るため実在の検査から外し、実在のファイルを読むテストはそのテスト自身の失敗で検出する。
"""

from __future__ import annotations

import pathlib
import re
import sys

import pytest

from _test_helpers import _tracked_source_paths

_ROOT = pathlib.Path(__file__).resolve().parent

_SKILL_ROOTS = (pathlib.Path("agent-toolkit/skills"), pathlib.Path("agent-basics/skills"), pathlib.Path(".claude/skills"))
_PLUGINS = ("agent-toolkit", "agent-basics")

_BOUNDARY = r"(?<![A-Za-z0-9_/.:-])"
_RELATIVE = r"(?P<skill>[a-z0-9][a-z0-9-]*)/(?P<rest>[A-Za-z0-9_./-]*\.[a-z]+)(?![A-Za-z0-9_/.-])"
_QUALIFIED = re.compile(rf"{_BOUNDARY}(?P<plugin>agent-toolkit|agent-basics):{_RELATIVE}")
_BASES = r"agent-toolkit|agent-basics|\.claude|\$\{CLAUDE_PLUGIN_ROOT\}"
_REPOSITORY = re.compile(rf"{_BOUNDARY}(?P<base>{_BASES})/skills/{_RELATIVE}")

# 配布する個人用の規範が書く`.claude/skills/`は、配布先の各プロジェクトのスキルを指す。
_DISTRIBUTED_SOURCES = ".chezmoi-source/"

# 過去の時点の参照を記録した監査記録は、当時のパスのまま残す。
_HISTORICAL = re.compile(r"docs/development/audit-[^/]*\.json")
# Markdownの監査記録は現行のパスも書くため検査に残し、当時の原文が指す削除済みの資料だけを件数で許す。  pyfltr: allow-comment
# 件数を超える新しい参照と、許した参照が無くなった登録の両方を失敗にする。  pyfltr: allow-comment
_ALLOWED_HISTORICAL_MISSING = {
    (
        "docs/development/audit-records-norm-review-2026-11-early.md",
        "agent-toolkit:process-wi/references/orchestration.md",
    ): 1,
    (
        "docs/development/audit-sol-2026-11-29-trials.md",
        "agent-toolkit:process-wi/references/lane-execution.md",
    ): 1,
    (
        "docs/development/architecture.md",
        "agent-toolkit/skills/atk-mode/scripts/check_plan_file.py",
    ): 1,
}


def _is_test_code(path: pathlib.Path) -> bool:
    return path.name.endswith("_test.py") or "_testing" in path.parts or path.name == "test_durations.json"


def _scanned_sources(root: pathlib.Path) -> list[pathlib.Path]:
    return [
        path for path in _tracked_source_paths(root) if not _is_test_code(path) and not _HISTORICAL.fullmatch(path.as_posix())
    ]


def _candidates(match: re.Match[str]) -> list[pathlib.Path]:
    relative = pathlib.Path(match["skill"], match["rest"])
    if "plugin" in match.groupdict() and match["plugin"]:
        return [pathlib.Path(match["plugin"], "skills") / relative]
    base = match["base"]
    if base.startswith("$"):
        return [pathlib.Path(plugin, "skills") / relative for plugin in _PLUGINS]
    return [pathlib.Path(base, "skills") / relative]


def _missing_references(root: pathlib.Path, sources: list[pathlib.Path]) -> list[str]:
    missing: list[str] = []
    for source in sources:
        text = (root / source).read_text(encoding="utf-8")
        for number, line in enumerate(text.splitlines(), 1):
            for pattern in (_QUALIFIED, _REPOSITORY):
                for match in pattern.finditer(line):
                    if match.groupdict().get("base") == ".claude" and source.as_posix().startswith(_DISTRIBUTED_SOURCES):
                        continue
                    if not any((root / candidate).exists() for candidate in _candidates(match)):
                        missing.append(f"{source}:{number}: 参照先が無い: {match.group()}")
    return missing


_AGENT_DOCUMENT_PREFIXES = tuple(f"{skill_root.as_posix()}/" for skill_root in _SKILL_ROOTS)
_PLUGIN_DOCUMENT_PREFIXES = tuple(f"{plugin}/skills/" for plugin in _PLUGINS)
# 人向けの記録。スキル名を欠く表記は同じく移動に追従できないため、名前の形だけを検査する。
_HUMAN_DOCUMENT_PREFIX = "docs/"

_PATH = r"(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.md"
_BARE_SKILL_RELATIVE = re.compile(rf"(?<![A-Za-z0-9_/.:${{}}-])(?:references|roles|scripts|agents|assets)/{_PATH}")
_UNPREFIXED = re.compile(rf"(?<![A-Za-z0-9_/.:~-])(?P<skill>[a-z0-9-]+)/(?:references|roles)/{_PATH}")
_BARE_FILE_NAME = re.compile(r"(?<![A-Za-z0-9_/.:<>-])(?P<name>[A-Za-z0-9_][A-Za-z0-9_.-]*\.md)(?![A-Za-z0-9_/])")
# `../`とMarkdownのリンクは書いた文書の位置からの相対パスで、移動で解決先が変わる。
_PARENT = re.compile(rf"(?<![A-Za-z0-9_/.-])(?:\.\./)+{_PATH}")
_LINK = re.compile(r"\]\((?!https?:)(?P<target>[^)\s#]*\.md)(?:#[^)\s]*)?\)")
# プラグインの文書の中のリポジトリパス。配布先にはリポジトリの構成が無い。生成元の注記は除く。
_PLUGIN_REPOSITORY_PATH = re.compile(rf"(?<![A-Za-z0-9_.:/-])(?:agent-toolkit|agent-basics)/skills/[a-z0-9-]+/{_PATH}")
_GENERATED_NOTE = "<!-- 生成元:"
_FENCE = ("```", "~~~")


def _skill_names(sources: list[pathlib.Path]) -> frozenset[str]:
    return frozenset(
        path.parts[2] for path in sources if len(path.parts) > 3 and pathlib.Path(*path.parts[:2]) in _SKILL_ROOTS[:2]
    )


def _skill_file_names(sources: list[pathlib.Path]) -> frozenset[str]:
    return frozenset(
        path.name
        for path in sources
        if path.suffix == ".md"
        and path.name != "SKILL.md"
        and "fixtures" not in path.parts
        and any(path.is_relative_to(skill_root) for skill_root in _SKILL_ROOTS)
    )


def _is_under_skill_root(root: pathlib.Path, target: pathlib.Path) -> bool:
    resolved = target.resolve()
    return any(resolved.is_relative_to((root / skill_root).resolve()) for skill_root in _SKILL_ROOTS)


def _unfenced_lines(text: str) -> list[tuple[int, str]]:
    """コードフェンスの外の行を返す。フェンスの中は機械契約の例（`起動対象:`など）で、形の規則の対象外とする。"""
    lines: list[tuple[int, str]] = []
    fenced = False
    for number, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith(_FENCE):
            fenced = not fenced
        elif not fenced:
            lines.append((number, line))
    return lines


def _line_violations(
    root: pathlib.Path, source: pathlib.Path, line: str, skills: frozenset[str], names: frozenset[str]
) -> list[str]:
    agent = source.as_posix().startswith(_AGENT_DOCUMENT_PREFIXES)
    found = [f"スキル名を欠く相対表記: {match.group()}" for match in _BARE_SKILL_RELATIVE.finditer(line)]
    found.extend(f"プラグイン名を欠く表記: {match.group()}" for match in _UNPREFIXED.finditer(line) if match["skill"] in skills)
    found.extend(
        f"スキル名を欠くファイル名: {match['name']}"
        for match in _BARE_FILE_NAME.finditer(line)
        if match["name"] in names and not re.match(r"[^\[]*\]\(", line[match.end() :])
    )
    if not agent:
        return found
    base = (root / source).parent
    found.extend(
        f"文書の位置からの相対参照: {match.group()}"
        for match in _PARENT.finditer(line)
        if _is_under_skill_root(root, base / match.group())
    )
    found.extend(
        f"スキル内のMarkdownリンク: {match.group()}"
        for match in _LINK.finditer(line)
        if _is_under_skill_root(root, base / match["target"])
    )
    if source.as_posix().startswith(_PLUGIN_DOCUMENT_PREFIXES) and _GENERATED_NOTE not in line:
        found.extend(
            f"プラグインの文書の中のリポジトリパス: {match.group()}" for match in _PLUGIN_REPOSITORY_PATH.finditer(line)
        )
    return found


def _form_violations(root: pathlib.Path, sources: list[pathlib.Path]) -> list[str]:
    skills = _skill_names(sources)
    names = _skill_file_names(sources)
    violations: list[str] = []
    for source in sources:
        relative = source.as_posix()
        if (
            source.suffix != ".md"
            or "fixtures" in source.parts
            or not relative.startswith((*_AGENT_DOCUMENT_PREFIXES, _HUMAN_DOCUMENT_PREFIX))
        ):
            continue
        for number, line in _unfenced_lines((root / source).read_text(encoding="utf-8")):
            violations.extend(
                f"{source}:{number}: {problem}" for problem in _line_violations(root, source, line, skills, names)
            )
    return violations


def _fix_message(problems: list[str]) -> str:
    return "\n".join(
        [*problems, "スキル配下のファイルは`agent-toolkit:<skill>/references/<file>.md`の形で指し、節は直後に「節名」で示す。"]
    )


def _unallowed_missing(missing: list[str]) -> list[str]:
    remaining = dict(_ALLOWED_HISTORICAL_MISSING)
    unallowed: list[str] = []
    for problem in missing:
        source, _, reference = problem.partition(": 参照先が無い: ")
        key = (source.rpartition(":")[0].replace("\\", "/"), reference)
        if remaining.get(key, 0) > 0:
            remaining[key] -= 1
        else:
            unallowed.append(problem)
    unallowed.extend(
        f"{source}: 許した参照が無くなった: {reference}" for (source, reference), count in remaining.items() if count
    )
    return unallowed


def test_skill_file_references_exist() -> None:
    missing = _unallowed_missing(_missing_references(_ROOT, _scanned_sources(_ROOT)))
    assert not missing, _fix_message(missing)


def test_agent_documents_name_skill_files_with_skill() -> None:
    violations = _form_violations(_ROOT, _scanned_sources(_ROOT))
    assert not violations, _fix_message(violations)


def _write(root: pathlib.Path, relative: str, text: str = "") -> pathlib.Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return pathlib.Path(relative)


def test_missing_reference_is_reported_for_each_form(tmp_path: pathlib.Path) -> None:
    _write(tmp_path, "agent-basics/skills/sample/references/present.md")
    source = _write(
        tmp_path,
        "docs/guide.md",
        "\n".join(
            [
                "`agent-basics:sample/references/present.md`「節」",
                "`agent-toolkit:sample/references/absent.md`",
                "agent-basics/skills/sample/references/present.md",
                "[資料](../.claude/skills/other/references/absent.md)の.claude/skills/other/references/absent.md",
                "`${CLAUDE_PLUGIN_ROOT}/skills/sample/references/present.md`",
                "`.claude/skills/other/references/absent.md`",
                "`agent-toolkit:<skill>/references/<file>.md`と`agent-toolkit:sample/references/*.md`",
            ]
        ),
    )

    distributed = _write(tmp_path, ".chezmoi-source/dot_claude/rules/guide.md", "`.claude/skills/other/SKILL.md`\n")

    assert _missing_references(tmp_path, [source, distributed]) == [
        f"{source}:2: 参照先が無い: agent-toolkit:sample/references/absent.md",
        f"{source}:4: 参照先が無い: .claude/skills/other/references/absent.md",
        f"{source}:6: 参照先が無い: .claude/skills/other/references/absent.md",
    ]


def test_scanned_sources_exclude_test_code_and_historical_records() -> None:
    sources = {path.as_posix() for path in _scanned_sources(_ROOT)}
    assert "skill_reference_form_invariant_test.py" not in sources
    assert not any(_HISTORICAL.fullmatch(source) for source in sources)
    assert "agent-toolkit/skills/atk-mode/SKILL.md" in sources


def test_forms_without_skill_name_are_reported(tmp_path: pathlib.Path) -> None:
    target = _write(tmp_path, "agent-toolkit/skills/sample/references/target.md")
    _write(tmp_path, "agent-toolkit/THIRD-PARTY-NOTICES.md")
    source = _write(
        tmp_path,
        "agent-toolkit/skills/sample/references/source.md",
        "\n".join(
            [
                "`agent-toolkit:sample/references/target.md`「節」を読む。",
                "同じスキルの`references/target.md`「節」を読む。",
                "[資料](target.md)と`../references/target.md`を読む。",
                "`target.md`「節」と`AGENTS.md`「節」を読む。",
                "[第三者表示](../../../THIRD-PARTY-NOTICES.md)を参照。",
                "`sample/references/target.md`と`agent-toolkit/skills/sample/references/target.md`を読む。",
                "<!-- 生成元: agent-toolkit/skills/sample/references/target.md -->",
                "```text",
                "起動対象: references/target.md",
                "```",
            ]
        ),
    )

    assert _form_violations(tmp_path, [target, source]) == [
        f"{source}:2: スキル名を欠く相対表記: references/target.md",
        f"{source}:3: スキル名を欠くファイル名: target.md",
        f"{source}:3: 文書の位置からの相対参照: ../references/target.md",
        f"{source}:3: スキル内のMarkdownリンク: ](target.md)",
        f"{source}:4: スキル名を欠くファイル名: target.md",
        f"{source}:6: プラグイン名を欠く表記: sample/references/target.md",
        f"{source}:6: プラグインの文書の中のリポジトリパス: agent-toolkit/skills/sample/references/target.md",
    ]


def test_human_documents_are_checked_only_for_names(tmp_path: pathlib.Path) -> None:
    target = _write(tmp_path, "agent-toolkit/skills/sample/references/target.md")
    human = _write(
        tmp_path,
        "docs/guide.md",
        "`references/target.md`と[資料](../agent-toolkit/skills/sample/references/target.md)\n",
    )
    code = _write(tmp_path, "agent-toolkit/agent_toolkit/module.md", "`references/target.md`\n")

    assert _form_violations(tmp_path, [target, human, code]) == [
        f"{human}:1: スキル名を欠く相対表記: references/target.md",
    ]


def test_historical_missing_references_are_allowed_only_by_count(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sys.modules[__name__], "_ALLOWED_HISTORICAL_MISSING", {("docs/a.md", "agent-toolkit:x/references/old.md"): 1}
    )
    allowed = "docs/a.md:3: 参照先が無い: agent-toolkit:x/references/old.md"
    extra = "docs/a.md:9: 参照先が無い: agent-toolkit:x/references/old.md"

    assert _unallowed_missing([allowed]) == []
    assert _unallowed_missing([allowed, extra]) == [extra]
    assert _unallowed_missing([]) == ["docs/a.md: 許した参照が無くなった: agent-toolkit:x/references/old.md"]
