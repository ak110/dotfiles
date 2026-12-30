from __future__ import annotations

import pathlib
import re

import pytest

from _test_helpers import _AUDIT_RECORDS, _SOURCE_SUFFIXES, _tracked_source_paths

_AUDIT_HEADING_PATTERN = re.compile(r"^## (?P<heading>.+)$", re.MULTILINE)


_AUDIT_INDEX_EXCLUDED_PREFIX = "docs/"


_AUDIT_BODY_REFERENCE_PATTERN = re.compile(r"「(?P<heading>[^」\n]*：[^」\n]*\d{4}年\d{1,2}月[^」\n]*)」")


def _comment_joined(content: str) -> str:
    return "".join(line.strip().lstrip("#").strip() for line in content.splitlines())


def _audit_headings(content: str) -> list[str]:
    return [match.group("heading") for match in _AUDIT_HEADING_PATTERN.finditer(content)]


def _reference_text(root: pathlib.Path, source: pathlib.Path) -> str:
    content = (root / source).read_text(encoding="utf-8")
    return f"{content}\n{_comment_joined(content)}"


def _is_rule_document(path: pathlib.Path) -> bool:
    parts = path.parts
    if path.suffix != ".md" or parts[:2] != ("agent-toolkit", "skills") or len(parts) < 4:
        return False
    return (len(parts) == 4 and parts[3] == "SKILL.md") or (len(parts) == 5 and parts[3] in {"references", "roles"})


def _is_standalone_document(path: pathlib.Path) -> bool:
    return path.suffix == ".md" and path.as_posix().startswith("agent-basics/")


def _section_exists(root: pathlib.Path, tracked: set[pathlib.Path], heading: str) -> bool:
    parts = heading.split("：")
    if len(parts) < 3:
        return False
    rule_file = pathlib.Path(parts[0])
    section = "：".join(parts[1:-1])
    if rule_file not in tracked:
        return False
    content = (root / rule_file).read_text(encoding="utf-8")
    return re.search(rf"^#{{1,6}} {re.escape(section)}$", content, re.MULTILINE) is not None


def _audit_record_content(root: pathlib.Path) -> str:
    paths = sorted((root / _AUDIT_RECORDS.parent).glob("audit-records*.md"))
    assert paths, "監査記録の検査対象が無い"
    return "\n".join(path.read_text(encoding="utf-8") for path in paths)


def _unreferenced_audit_headings(root: pathlib.Path, sources: list[pathlib.Path]) -> list[str]:
    headings = _audit_headings(_audit_record_content(root))
    texts = [
        _reference_text(root, source)
        for source in sources
        if not source.name.endswith("_test.py") and not source.as_posix().startswith(_AUDIT_INDEX_EXCLUDED_PREFIX)
    ]
    corpus = "\n".join(texts)

    colon_corpus = "\n".join(text for text in texts if "：" in text)
    tracked = set(sources) - {_AUDIT_RECORDS}
    unreferenced: list[str] = []
    for heading in headings:
        own_file = pathlib.Path(heading.split("：", 1)[0])
        if _is_rule_document(own_file) and _section_exists(root, tracked, heading):
            continue
        if heading in (colon_corpus if "：" in heading else corpus):
            continue
        if own_file in tracked and heading in _reference_text(root, own_file):
            continue
        if _is_standalone_document(own_file) and _section_exists(root, tracked, heading):
            continue
        unreferenced.append(heading)
    return unreferenced


def _unresolved_audit_body_references(content: str) -> list[str]:
    headings = set(_audit_headings(content))
    body = _AUDIT_HEADING_PATTERN.sub("", content)
    return [
        match.group("heading")
        for match in _AUDIT_BODY_REFERENCE_PATTERN.finditer(body)
        if match.group("heading") not in headings
    ]


@pytest.mark.cpu_limit(
    2.0, reason="全追跡ソースと全監査見出しの参照を走査する横断契約。Linux CIのCPU最大0.55秒を基準に余裕を確保"
)
def test_audit_record_headings_are_referenced() -> None:
    root = pathlib.Path(__file__).resolve().parent
    unreferenced = _unreferenced_audit_headings(root, _tracked_source_paths(root, _SOURCE_SUFFIXES | {".tsx"}))
    assert not unreferenced, (
        "参照元を持たない監査記録の見出し（agent-toolkitのスキルの規範とagent-basicsの配布物を指す見出しは条文へ索引の文を置かず、見出しのファイルと節名を条文の現在の所在へ直す。"
        "それ以外は索引元へ索引の1文を置くか、索引先の無い記録を削除する）:\n" + "\n".join(unreferenced)
    )


def test_audit_record_body_heading_references_resolve() -> None:
    root = pathlib.Path(__file__).resolve().parent
    unresolved = _unresolved_audit_body_references(_audit_record_content(root))
    assert not unresolved, (
        "実在しない見出しを指す監査記録の本文の参照（参照先の記録の観測と再検証の手順を参照元の本文へ統合するか、見出しを直す）:\n"
        + "\n".join(unresolved)
    )


@pytest.mark.parametrize("split_records", [False, True])
def test_unreferenced_audit_heading_detector_joins_wrapped_comments(tmp_path: pathlib.Path, split_records: bool) -> None:
    audit = tmp_path / _AUDIT_RECORDS
    audit.parent.mkdir(parents=True)
    audit.write_text(
        "# 監査記録\n\n## a.py：節：2026年1月1日\n\n記録。\n\n## b.md：節：2026年1月2日\n\n記録。\n", encoding="utf-8"
    )
    source = pathlib.Path("a.py")
    (tmp_path / source).write_text(
        "# 監査記録は`docs/development/audit-records.md`の\n# 「a.py：節：2026年1月1日」にある。\n", encoding="utf-8"
    )

    sources = [_AUDIT_RECORDS, source]
    if split_records:
        content = audit.read_text(encoding="utf-8")
        first, second = content.split("## b.md", 1)
        audit.write_text(first, encoding="utf-8")
        other = audit.with_name("audit-records-other.md")
        other.write_text("# 別の主題\n\n## b.md" + second, encoding="utf-8")
        sources.append(other.relative_to(tmp_path))

    assert _unreferenced_audit_headings(tmp_path, sources) == ["b.md：節：2026年1月2日"]


def test_unreferenced_audit_heading_detector_ignores_tests_and_docs(tmp_path: pathlib.Path) -> None:
    in_code = "tool.py：節：2026年1月1日"
    in_own_file = "docs/development/design-a.md：節：2026年1月2日"
    only_tests_and_docs = "c.md：節：2026年1月3日"
    only_other_doc = "docs/development/design-b.md：節：2026年1月4日"
    audit = tmp_path / _AUDIT_RECORDS
    audit.parent.mkdir(parents=True)
    audit.write_text(
        "# 監査記録\n\n"
        + "".join(f"## {heading}\n\n記録。\n\n" for heading in (in_code, in_own_file, only_tests_and_docs, only_other_doc)),
        encoding="utf-8",
    )
    files = {
        pathlib.Path("tool.py"): f"# 監査記録は「{in_code}」にある。\n",
        pathlib.Path("sample_test.py"): f"# 「{only_tests_and_docs}」\n",
        pathlib.Path("docs/development/design-a.md"): f"「{in_own_file}」「{only_tests_and_docs}」「{only_other_doc}」\n",
        pathlib.Path("docs/development/design-b.md"): "# 設計\n",
    }
    for path, content in files.items():
        (tmp_path / path).write_text(content, encoding="utf-8")

    assert _unreferenced_audit_headings(tmp_path, [_AUDIT_RECORDS, *files]) == [only_tests_and_docs, only_other_doc]


def test_rule_audit_heading_requires_existing_section(tmp_path: pathlib.Path) -> None:
    skill = "agent-toolkit/skills/sample"
    existing = f"{skill}/references/a.md：節A：2026年1月1日"
    renamed = f"{skill}/references/a.md：消えた節：2026年1月2日"
    entry_existing = f"{skill}/SKILL.md：節B：2026年1月3日"
    missing_file = f"{skill}/references/gone.md：節C：2026年1月4日"
    audit = tmp_path / _AUDIT_RECORDS
    audit.parent.mkdir(parents=True)
    audit.write_text(
        "# 監査記録\n\n"
        + "".join(f"## {heading}\n\n記録。\n\n" for heading in (existing, renamed, entry_existing, missing_file)),
        encoding="utf-8",
    )
    files = {
        pathlib.Path(skill, "references/a.md"): "# 規範\n\n## 上位\n\n### 節A\n\n本文。\n",
        pathlib.Path(skill, "SKILL.md"): "# 規範\n\n## 節B\n\n本文。\n",
        pathlib.Path("tool.py"): f"# 監査記録は「{missing_file}」にある。\n",
    }
    for path, content in files.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(content, encoding="utf-8")

    assert _unreferenced_audit_headings(tmp_path, [_AUDIT_RECORDS, *files]) == [renamed]


@pytest.mark.parametrize("split_records", [False, True])
def test_audit_body_reference_to_missing_heading_is_reported(tmp_path: pathlib.Path, split_records: bool) -> None:
    content = (
        "# 監査記録\n\n"
        "## a.py：節：2026年1月1日\n\n"
        "根拠は「b.md：待機区間の構成：2026年9月」にある。\n"
        "閾値は「a.py：節：2026年1月1日」と「判断指針」を参照する。\n\n"
        "## b.md：待機区間の構成：2026年9月3日\n\n記録。\n"
    )

    audit = tmp_path / _AUDIT_RECORDS
    audit.parent.mkdir(parents=True)
    if split_records:
        first, second = content.split("## b.md", 1)
        audit.write_text(first, encoding="utf-8")
        audit.with_name("audit-records-other.md").write_text("# 別の主題\n\n## b.md" + second, encoding="utf-8")
    else:
        audit.write_text(content, encoding="utf-8")

    assert _unresolved_audit_body_references(_audit_record_content(tmp_path)) == ["b.md：待機区間の構成：2026年9月"]


def test_standalone_audit_heading_is_indexed_by_existing_section(tmp_path: pathlib.Path) -> None:
    existing = "agent-basics/skills/a/references/x.md：節A：2026年1月1日"
    whole = "agent-basics/skills/a/references/x.md：文書X：2026年1月2日"
    renamed = "agent-basics/skills/a/references/x.md：消えた節：2026年1月3日"
    other = "agent-toolkit/skills/b/fixtures/y.md：節B：2026年1月4日"
    audit = tmp_path / _AUDIT_RECORDS
    audit.parent.mkdir(parents=True)
    audit.write_text(
        "# 監査記録\n\n" + "".join(f"## {heading}\n\n記録。\n\n" for heading in (existing, whole, renamed, other)),
        encoding="utf-8",
    )
    files = {
        pathlib.Path("agent-basics/skills/a/references/x.md"): "# 文書X\n\n## 節A\n\n本文。\n",
        pathlib.Path("agent-toolkit/skills/b/fixtures/y.md"): "# 文書Y\n\n## 節B\n\n本文。\n",
    }
    for path, content in files.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(content, encoding="utf-8")

    assert _unreferenced_audit_headings(tmp_path, [_AUDIT_RECORDS, *files]) == [renamed, other]


def test_references_to_audit_files_resolve_in_the_named_file() -> None:
    root = pathlib.Path(__file__).resolve().parent
    headings = {
        path.name: set(_audit_headings(path.read_text(encoding="utf-8")))
        for path in (root / _AUDIT_RECORDS.parent).glob("audit-records*.md")
    }
    reference = re.compile(r"(audit-records[\w-]*\.md)[`)]*(?:の次の節にある。|の|にある（)?[ /]*((?:「[^」]+」)+)")
    unresolved = []
    for path in _tracked_source_paths(root, _SOURCE_SUFFIXES | {".tsx"}):
        if path.name.endswith("_test.py") or path.name in headings:
            continue
        content = (root / path).read_text(encoding="utf-8")
        if "audit-records" not in content:
            continue
        for name, titles in reference.findall(_comment_joined(content)):
            for title in re.findall(r"「([^」]+)」", titles):
                if title not in headings.get(name, set()):
                    unresolved.append(f"{path}: {name}「{title}」")
    assert not unresolved, "\n".join(unresolved)
