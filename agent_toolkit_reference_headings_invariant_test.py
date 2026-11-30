from __future__ import annotations

import pathlib
import re

import pytest

from _test_helpers import (
    _PLUGIN_PREFIX,
    _format_unresolved,
    _tracked_source_paths,
    markdown_section_body,
    resolve_plugin_reference,
)

_NORMATIVE_MARKDOWN_PREFIXES = (
    "agent-basics/skills/",
    f"{_PLUGIN_PREFIX}/rules/",
    f"{_PLUGIN_PREFIX}/skills/",
    ".claude/skills/",
    ".chezmoi-source/dot_claude/",
)


_PLUGIN_ROOT_VARIABLES = ("${CLAUDE_PLUGIN_ROOT}/", "${PLUGIN_ROOT}/", "<plugin root>/")


_HEADING_REFERENCE_PATTERN = re.compile(
    rf"(?:(?P<plugin>{_PLUGIN_PREFIX}|agent-basics):(?P<skill>[A-Za-z0-9_-]+)`?の)?`(?P<path>[^`\s]+?\.md)`(?:の)?「(?P<name>[^」\n]+)」"
)


_HEADING_SYMBOL_REFERENCE_PATTERN = re.compile(
    rf"(?:(?P<plugin>{_PLUGIN_PREFIX}|agent-basics):(?P<skill>[A-Za-z0-9_-]+)`?の)?"
    r"`(?P<path>[^`\s]+?\.md)`の`#{2,6} (?P<name>[^`\n]+)`"
)


_SKILL_DOCUMENT_PATTERN = re.compile(rf"(?P<plugin>{re.escape(_PLUGIN_PREFIX)}|agent-basics|\.claude)/skills/(?P<skill>[^/]+)/")


_QUALIFIED_SKILL_SECTION_PATTERN = re.compile(
    rf"`(?P<plugin>{re.escape(_PLUGIN_PREFIX)}|agent-basics):(?P<skill>[A-Za-z0-9_-]+)`の?「(?P<name>[^」\n]+)」"
)


_EXTENDED_HEADING_REFERENCE_DOCS = re.compile(r"docs/development/(?:design[^/]*|architecture|operations)\.md")


def _normative_markdown_paths(sources: list[pathlib.Path]) -> list[pathlib.Path]:
    return [
        path
        for path in sources
        if path.suffix == ".md" and (path.as_posix() == "AGENTS.md" or path.as_posix().startswith(_NORMATIVE_MARKDOWN_PREFIXES))
    ]


def _extended_heading_reference_sources(sources: list[pathlib.Path]) -> list[pathlib.Path]:
    return [
        path
        for path in sources
        if (path.suffix == ".py" and not path.name.endswith("_test.py"))
        or _EXTENDED_HEADING_REFERENCE_DOCS.fullmatch(path.as_posix())
    ]


def _resolve_heading_reference_target(
    root: pathlib.Path,
    source: pathlib.Path,
    skill: str | None,
    reference: str,
    markdown_paths: list[pathlib.Path],
    plugin: str | None = None,
) -> tuple[pathlib.Path | None, bool]:
    for variable in _PLUGIN_ROOT_VARIABLES:
        reference = reference.replace(variable, f"{_PLUGIN_PREFIX}/")
    if reference.startswith(("agent-toolkit:", "agent-basics:")):
        return resolve_plugin_reference(reference, root), False
    if skill:
        bases = [pathlib.Path(plugin or _PLUGIN_PREFIX, "skills", skill), pathlib.Path(plugin or _PLUGIN_PREFIX, "skills")]
    else:
        bases = [pathlib.Path("."), *source.parents]
    for base in bases:
        candidate = root / base / reference
        if candidate.is_file():
            return candidate, False
    if skill:
        return None, True
    suffix_matches = [path for path in markdown_paths if path.as_posix().endswith(f"/{reference}")]
    if len(suffix_matches) == 1:
        return root / suffix_matches[0], False
    return None, len(suffix_matches) > 1


_QUALIFIED_SKILL_PATTERN = re.compile(rf"`(?P<plugin>{_PLUGIN_PREFIX}|agent-basics):(?P<skill>[A-Za-z0-9_-]+)`")


def _contextual_targets(root: pathlib.Path, prefix: str, reference: str, name: str) -> set[pathlib.Path]:
    """同じ行で参照より前に名指ししたスキルの配下で、相対パスの参照を解決し、節名を含む実体を返す。

    「`agent-basics:bugfix`を起動し、同スキルの`SKILL.md`「…」」のように、直前に名指ししたスキルの資料を指す記法を扱う。
    """
    if reference.startswith(("/", "agent-toolkit:", "agent-basics:", "${")):
        return set()
    found = set()
    for match in _QUALIFIED_SKILL_PATTERN.finditer(prefix):
        candidate = root / match.group("plugin") / "skills" / match.group("skill") / reference
        if candidate.is_file() and name in candidate.read_text(encoding="utf-8"):
            found.add(candidate)
    return found


# 「<節名>」の直後で段落番号により位置を指す記法。節の改訂で番号がずれても検査を通るため失敗にする。
_PARAGRAPH_NUMBER_PATTERN = re.compile(r"の?(?:第?\d+段落|段落\d+)")


# 参照より前の同じ文でバッククォートにより名指しする識別子。参照先の節がその識別子を定めると読める記法を対象にする。
_NAMED_IDENTIFIER_PATTERN = re.compile(r"`([a-z][a-z0-9]*_[a-z0-9_]+)`")


_SENTENCE_BOUNDARY_PATTERN = re.compile(r"。|\n|：|: ")


def _missing_named_identifiers(content: str, match: re.Match[str], target: pathlib.Path) -> list[str]:
    """参照より前の同じ文で名指しした識別子のうち、参照先の節の本文に無いものを返す。

    表の行は列ごとに別の対象を並べるため除く。行全体を対象にすると、参照と無関係な識別子を数えて誤検出が増える
    （2026-11-06の試作で行全体は76件、同じ文で参照より前に限ると3件で、3件とも実際の不足だった）。
    """
    line_start = content.rfind("\n", 0, match.start()) + 1
    if content[line_start:].lstrip().startswith("|"):
        return []
    boundaries = [found.end() for found in _SENTENCE_BOUNDARY_PATTERN.finditer(content, 0, match.start())]
    sentence = content[boundaries[-1] if boundaries else 0 : match.start()]
    names = [found.group(1) for found in _NAMED_IDENTIFIER_PATTERN.finditer(sentence)]
    if not names:
        return []
    try:
        body = markdown_section_body(target.read_text(encoding="utf-8"), match.group("name"))
    except ValueError:
        return []
    return [name for name in names if name not in body]


def _skill_documents(markdown_paths: list[pathlib.Path]) -> dict[tuple[str, str], list[pathlib.Path]]:
    documents: dict[tuple[str, str], list[pathlib.Path]] = {}
    for path in markdown_paths:
        match = _SKILL_DOCUMENT_PATTERN.match(path.as_posix())
        if match:
            documents.setdefault((match.group("plugin"), match.group("skill")), []).append(path)
    return documents


def _unresolved_pathless_section_references(
    root: pathlib.Path,
    source: pathlib.Path,
    content: str,
    documents: dict[tuple[str, str], list[pathlib.Path]],
) -> list[tuple[str, pathlib.Path]]:
    """パスを持たない「<スキル名>の「節名」」と「`<plugin>:<skill>`「節名」」の参照先を確かめる。  pyfltr: allow-comment

    参照先のスキルの.mdのどれかに、節名の見出しか本文の文字列があれば合格とする。
    「節名」の直前にパス（`*.md`）がある参照は、パス付きの検査が扱うので対象に入れない。
    スキル名の直前で除く文字は英数字と記号に限る。`\\w`は日本語の文字も含み、助詞の直後のスキル名を拾えなくなるため。
    """
    skill_names = sorted({skill for _, skill in documents}, key=len, reverse=True)
    found: list[tuple[str, str | None, str, str]] = [
        (match.group(0), match.group("plugin"), match.group("skill"), match.group("name"))
        for match in _QUALIFIED_SKILL_SECTION_PATTERN.finditer(content)
    ]
    if skill_names:
        skills = "|".join(map(re.escape, skill_names))
        pattern = re.compile(rf"(?<![A-Za-z0-9_/.`:-])`?(?P<skill>{skills})`?の「(?P<name>[^」\n]+)」")
        found.extend((match.group(0), None, match.group("skill"), match.group("name")) for match in pattern.finditer(content))
    unresolved: list[tuple[str, pathlib.Path]] = []
    for _, plugin, skill, name in found:
        reference = f"{plugin}:{skill}「{name}」" if plugin else f"{skill}の「{name}」"
        targets = [
            path
            for (target_plugin, target_skill), paths in documents.items()
            if target_skill == skill and (plugin is None or target_plugin == plugin)
            for path in paths
        ]
        if not targets:
            unresolved.append((f"{reference}（スキルが存在しない）", source))
        elif not any(name in (root / path).read_text(encoding="utf-8") for path in targets):
            unresolved.append((reference, source))
    return unresolved


def _unresolved_heading_references(
    root: pathlib.Path,
    sources: list[pathlib.Path],
    markdown_paths: list[pathlib.Path],
) -> list[tuple[str, pathlib.Path]]:
    """見出し名参照の不備を、参照と参照元の対で返す。

    不備は、参照先に同名の見出しも本文の文字列も無いこと、参照先を一意に解決できないこと、
    節名の後に段落番号で位置を指すこと、参照より前の同じ文で名指しした識別子が参照先の節に無いことである。
    """
    unresolved: list[tuple[str, pathlib.Path]] = []
    documents = _skill_documents(markdown_paths)
    for source in sources:
        content = (root / source).read_text(encoding="utf-8")
        unresolved.extend(_unresolved_pathless_section_references(root, source, content, documents))
        matches = [*_HEADING_REFERENCE_PATTERN.finditer(content), *_HEADING_SYMBOL_REFERENCE_PATTERN.finditer(content)]
        for match in matches:
            target, ambiguous = _resolve_heading_reference_target(
                root, source, match.group("skill"), match.group("path"), markdown_paths, match.group("plugin")
            )
            line_start = content.rfind("\n", 0, match.start()) + 1
            contextual = _contextual_targets(
                root, content[line_start : match.start()], match.group("path"), match.group("name")
            )
            if len(contextual) == 1:
                target = contextual.pop()
            reference = f"{match.group('path')}「{match.group('name')}」"
            if target is None:
                if ambiguous:
                    unresolved.append((f"{reference}（参照先を一意に解決できない）", source))
                continue
            if match.group("name") not in target.read_text(encoding="utf-8"):
                unresolved.append((reference, source))
                continue
            if _PARAGRAPH_NUMBER_PATTERN.match(content, match.end()):
                unresolved.append((f"{reference}（段落番号で位置を指す）", source))
            unresolved.extend(
                (f"{reference}（`{name}`が参照先の節に無い）", source)
                for name in _missing_named_identifiers(content, match, target)
            )
    return unresolved


@pytest.mark.cpu_limit(
    3.75, reason="規範Markdown全量と各参照先の現物を照合する。局所fixtureでは参照撤去を検出できない（Linux CI CPU1.628秒）"
)
def test_normative_heading_references_resolve() -> None:
    """規範Markdownの見出し名参照が、参照先に残る見出しまたは本文の文字列へ解決する。"""
    root = pathlib.Path(__file__).resolve().parent
    tracked = _tracked_source_paths(root)
    markdown_paths = [path for path in tracked if path.suffix == ".md"]
    sources = _normative_markdown_paths(tracked)
    assert any(path.as_posix().startswith(".claude/skills/") for path in sources)
    unresolved = _unresolved_heading_references(root, sources, markdown_paths)
    assert not unresolved, _format_unresolved(unresolved)


@pytest.mark.cpu_limit(
    2.25,
    reason="追跡Pythonと設計文書全量の節参照を照合する。元データの走査を省くと追随漏れを検出できない（Linux CI CPU0.902秒）",
)
def test_code_and_design_heading_references_resolve() -> None:
    """テスト以外のPythonと設計文書の見出し名参照が、参照先に残る見出しまたは本文の文字列へ解決する。"""
    root = pathlib.Path(__file__).resolve().parent
    tracked = _tracked_source_paths(root)
    markdown_paths = [path for path in tracked if path.suffix == ".md"]
    sources = _extended_heading_reference_sources(tracked)
    assert any(path.suffix == ".py" for path in sources)
    assert any(path.as_posix().startswith("docs/development/design") for path in sources)
    unresolved = _unresolved_heading_references(root, sources, markdown_paths)
    assert not unresolved, _format_unresolved(unresolved)


def test_heading_symbol_reference_fails_after_heading_removal(tmp_path: pathlib.Path) -> None:
    """見出し記号付きで節を指す参照も、参照先から節が消えると未解決として報告する。"""
    standard = tmp_path / "docs" / "standard.md"
    standard.parent.mkdir(parents=True)
    standard.write_text("# 基準\n\n### 受入シナリオ\n", encoding="utf-8")
    source = pathlib.Path("tool.py")
    (tmp_path / source).write_text(
        'MESSAGE = "`docs/standard.md`の`### 受入シナリオ`と`docs/standard.md`の`### 消えた節`"\n', encoding="utf-8"
    )
    markdown_paths = [standard.relative_to(tmp_path)]

    assert _unresolved_heading_references(tmp_path, [source], markdown_paths) == [("docs/standard.md「消えた節」", source)]


def test_heading_reference_keeps_same_skill_context(tmp_path: pathlib.Path) -> None:
    root = tmp_path / "agent-basics/skills"
    manifest = root.parent / ".claude-plugin/plugin.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{"name":"agent-basics"}', encoding="utf-8")
    bugfix = root / "bugfix/SKILL.md"
    bugfix.parent.mkdir(parents=True)
    bugfix.write_text("# 不具合\n## 所要の原因調査\n基準\n", encoding="utf-8")
    source = pathlib.Path("agent-toolkit/skills/sample/references/review-fix.md")
    (tmp_path / source).parent.mkdir(parents=True)
    (tmp_path / source).parent.parent.joinpath("SKILL.md").write_text("# レビュー\n", encoding="utf-8")
    (tmp_path / source).write_text(
        "`agent-basics:bugfix`を起動し、同スキルの`SKILL.md`「所要の原因調査」へ渡す。\n", encoding="utf-8"
    )
    assert not _unresolved_heading_references(tmp_path, [source], [bugfix.relative_to(tmp_path), source])


def test_extended_heading_reference_sources_exclude_tests_and_records() -> None:
    paths = [
        pathlib.Path("src/sample.py"),
        pathlib.Path("src/sample_test.py"),
        pathlib.Path("docs/development/design-hosts-rules-delivery.md"),
        pathlib.Path("docs/development/architecture.md"),
        pathlib.Path("docs/development/operations.md"),
        pathlib.Path("docs/development/concepts-codex-context.md"),
    ]

    assert _extended_heading_reference_sources(paths) == [paths[0], paths[2], paths[3], paths[4]]


def test_heading_reference_fails_after_heading_removal(tmp_path: pathlib.Path) -> None:
    """参照先の見出しを削除すると、その見出しを名前で指す全ての参照を未解決として報告する。"""
    rules = tmp_path / _PLUGIN_PREFIX / "skills" / "atk-mode" / "references" / "conduct.md"
    rules.parent.mkdir(parents=True)
    rules.write_text("# 規範\n\n### 調査と検証\n\n観測で主張を支える。\n", encoding="utf-8")
    skill = pathlib.Path(_PLUGIN_PREFIX, "skills", "sample", "SKILL.md")
    (tmp_path / skill).parent.mkdir(parents=True)
    (tmp_path / skill).write_text(
        "\n".join(
            [
                f"`{_PLUGIN_PREFIX}/skills/atk-mode/references/conduct.md`「調査と検証」に従う。",
                f"`{_PLUGIN_PREFIX}/skills/atk-mode/references/conduct.md`の「調査と検証」を読む。",
                "`${CLAUDE_PLUGIN_ROOT}/skills/atk-mode/references/conduct.md`「調査と検証」を参照する。",
            ]
        ),
        encoding="utf-8",
    )
    sources = [skill]
    markdown_paths = [pathlib.Path(_PLUGIN_PREFIX, "skills", "atk-mode", "references", "conduct.md"), skill]
    assert not _unresolved_heading_references(tmp_path, sources, markdown_paths)

    rules.write_text("# 規範\n\n観測で主張を支える。\n", encoding="utf-8")
    unresolved = _unresolved_heading_references(tmp_path, sources, markdown_paths)
    assert [source for _, source in unresolved] == [skill] * 3
    assert all(reference.endswith("「調査と検証」") for reference, _ in unresolved)


def test_heading_reference_resolves_skill_qualified_path(tmp_path: pathlib.Path) -> None:
    target = tmp_path / _PLUGIN_PREFIX / "skills" / "atk-mode" / "playbooks" / "publish.md"
    target.parent.mkdir(parents=True)
    target.write_text("## 公開状態の4項目\n", encoding="utf-8")
    source = pathlib.Path(".claude", "skills", "sample", "SKILL.md")
    (tmp_path / source).parent.mkdir(parents=True)
    (tmp_path / source).write_text(
        f"`{_PLUGIN_PREFIX}:atk-mode`の`playbooks/publish.md`「公開状態の4項目」と「存在しない節」\n"
        f"`{_PLUGIN_PREFIX}:atk-mode`の`playbooks/publish.md`「存在しない節」\n",
        encoding="utf-8",
    )
    markdown_paths = [target.relative_to(tmp_path), source]

    assert _unresolved_heading_references(tmp_path, [source], markdown_paths) == [
        ("playbooks/publish.md「存在しない節」", source)
    ]


def test_ambiguous_heading_reference_is_reported(tmp_path: pathlib.Path) -> None:
    """候補が複数ある参照を未解決として報告し、候補0件の生成物名と一意な参照は報告しない。

    `share/`配下から「本スキルの`SKILL.md`「<節名>」」と書くと、どのSKILL.mdも参照先として一意に決まらない。
    """
    for skill in ("first", "second"):
        document = tmp_path / _PLUGIN_PREFIX / "skills" / skill / "SKILL.md"
        document.parent.mkdir(parents=True)
        document.write_text("# スキル\n\n## 共通操作\n", encoding="utf-8")
    operations = tmp_path / _PLUGIN_PREFIX / "share" / "operations.md"
    operations.parent.mkdir(parents=True)
    operations.write_text("## 共通操作\n", encoding="utf-8")
    source = pathlib.Path(_PLUGIN_PREFIX, "share", "criteria.md")
    (tmp_path / source).write_text(
        "本スキルの`SKILL.md`「共通操作」に従う。\n`operations.md`「共通操作」に従う。\n`stats.md`「集計」を読む。\n",
        encoding="utf-8",
    )
    markdown_paths = [path.relative_to(tmp_path) for path in tmp_path.rglob("*.md")]

    assert _unresolved_heading_references(tmp_path, [source], markdown_paths) == [
        ("SKILL.md「共通操作」（参照先を一意に解決できない）", source)
    ]


def test_paragraph_number_reference_is_reported(tmp_path: pathlib.Path) -> None:
    target = tmp_path / "docs" / "prevention.md"
    target.parent.mkdir(parents=True)
    target.write_text("# 再発防止\n\n## 再発防止策\n\n本文\n\n## 自動検出の選定\n\n基準\n", encoding="utf-8")
    source = pathlib.Path("rule.md")
    (tmp_path / source).write_text(
        "`docs/prevention.md`「再発防止策」の段落4に従う。\n`docs/prevention.md`「自動検出の選定」に従う。\n", encoding="utf-8"
    )

    assert _unresolved_heading_references(tmp_path, [source], [target.relative_to(tmp_path), source]) == [
        ("docs/prevention.md「再発防止策」（段落番号で位置を指す）", source)
    ]


def test_named_identifier_must_exist_in_referenced_section(tmp_path: pathlib.Path) -> None:
    """参照より前の同じ文で名指しした識別子が参照先の節に無ければ報告し、表の行と別の文の識別子は判定しない。"""
    target = tmp_path / "docs" / "integration.md"
    target.parent.mkdir(parents=True)
    target.write_text(
        "# 統合\n\n## 履歴統合\n\n`history_compare`で照合する。\n\n## 別の節\n\n`guard_value`を記録する。\n",
        encoding="utf-8",
    )
    source = pathlib.Path("rule.md")
    (tmp_path / source).write_text(
        "\n".join(
            [
                "`guard_value`の規約は、`docs/integration.md`「履歴統合」にのみ定義されている。",
                "`history_compare`の手順は`docs/integration.md`「履歴統合」に従う。",
                "`guard_value`を残す。次に`docs/integration.md`「履歴統合」へ進む。",
                "| `guard_value` | `docs/integration.md`「履歴統合」 |",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    assert _unresolved_heading_references(tmp_path, [source], [target.relative_to(tmp_path), source]) == [
        ("docs/integration.md「履歴統合」（`guard_value`が参照先の節に無い）", source)
    ]


def test_pathless_section_reference_must_exist_in_skill(tmp_path: pathlib.Path) -> None:
    """パスを持たない2つの形は節名の不在を名指しで報告し、パス付きの参照は報告しない。  pyfltr: allow-comment"""
    documents = {
        "agent-basics/skills/bugfix/SKILL.md": "# 不具合\n",
        "agent-basics/skills/bugfix/references/cause.md": "## 所要の原因調査\n",
        f"{_PLUGIN_PREFIX}/skills/delegate/SKILL.md": "# 委譲\n",
    }
    for relative, text in documents.items():
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_text(text, encoding="utf-8")
    source = pathlib.Path(_PLUGIN_PREFIX, "skills", "delegate", "SKILL.md")
    (tmp_path / source).write_text(
        "\n".join(
            [
                "bugfixの「所要の原因調査」と`agent-basics:bugfix`「所要の原因調査」は通る。",
                "bugfixの「消えた節」を読む。",
                "本節はbugfixの「助詞の後の消えた節」に従う。",
                "`agent-basics:bugfix`「消えた節」を読む。",
                "`agent-basics:bugfix`の`references/cause.md`「消えた節」は既存の検査の対象で、ここでは報告しない。",
                "`agent-basics:nothing`「節」を読む。",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    markdown_paths = [pathlib.Path(relative) for relative in documents]

    assert _unresolved_pathless_section_references(
        tmp_path, source, (tmp_path / source).read_text(encoding="utf-8"), _skill_documents(markdown_paths)
    ) == [
        ("agent-basics:bugfix「消えた節」", source),
        ("agent-basics:nothing「節」（スキルが存在しない）", source),
        ("bugfixの「消えた節」", source),
        ("bugfixの「助詞の後の消えた節」", source),
    ]
