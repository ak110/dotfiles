"""入口`atk-mode`の用語集の各項目が、括弧で示したスキルと同期していることを検査する。  pyfltr: allow-comment

用語集は名前から詳細を持つスキルへ至る索引であり、手順や細則はそのスキルだけに置く。
スキルの改名・統合や用語の改名で用語集だけが古いまま残ると、名前を引いた書き手が存在しないスキルを探すか、
撤去した名前を使い続ける。括弧で示したスキルの実在と、そのスキルの文書（参照資料を含む）に名前が現れることを確かめる。
「・」で並べた見出し語はそれぞれを名前として扱い、各名前が括弧のいずれかのスキルに、各スキルにいずれかの名前が現れることを求める。
用語の出現を確かめる検査であり、用語を定義した文かは判定しない。
"""

from __future__ import annotations

import pathlib
import re

from scripts.verification_scan_rules import scan_files

_ROOT = pathlib.Path(__file__).resolve().parent
_ENTRY_PATH = pathlib.PurePosixPath("agent-toolkit/skills/atk-mode/SKILL.md")
_SKILLS_PATH = pathlib.PurePosixPath("agent-toolkit/skills")
_GLOSSARY_HEADING = "## 用語"
_NAME_PATTERN = re.compile(r"\*\*([^*]+)\*\*")
_SKILL_PATTERN = re.compile(r"（([a-z][a-z0-9-]*(?:、[a-z][a-z0-9-]*)*)）。?$")


def _items(text: str) -> list[str]:
    if f"\n{_GLOSSARY_HEADING}\n" not in text:
        return []
    section = text.split(f"\n{_GLOSSARY_HEADING}\n", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    return [
        "".join(line.strip() for line in item.splitlines()) for item in re.split(r"\n(?=- )", section) if item.startswith("- ")
    ]


def _skill_text(repo_root: pathlib.Path, skill_dir: pathlib.Path) -> str:
    return "\n".join(
        path.read_text(encoding="utf-8")
        for path in scan_files(__file__, "skills", repository=repo_root)
        if path.is_relative_to(skill_dir)
    )


def _find_violations(repo_root: pathlib.Path) -> list[str]:
    items = _items((repo_root / _ENTRY_PATH).read_text(encoding="utf-8"))
    if not items:
        return [f"{_ENTRY_PATH}: 「{_GLOSSARY_HEADING}」に項目が無い"]
    violations: list[str] = []
    for item in items:
        names = [name for heading in _NAME_PATTERN.findall(item) for name in heading.split("・")]
        match = _SKILL_PATTERN.search(item)
        if match is None:
            continue
        label = "・".join(names)
        texts: list[str] = []
        for skill in match.group(1).split("、"):
            skill_dir = repo_root / _SKILLS_PATH / skill
            if not (skill_dir / "SKILL.md").is_file():
                violations.append(f"{label}: 括弧のスキルが無い: {skill}")
                continue
            text = _skill_text(repo_root, skill_dir)
            texts.append(text)
            if not any(name in text for name in names):
                violations.append(f"{label}: {skill}の文書にどの名前も現れない")
        if texts:
            violations.extend(
                f"{name}: 括弧のスキルの文書に名前が現れない" for name in names if not any(name in text for text in texts)
            )
    return violations


def test_glossary_names_appear_in_their_skills() -> None:
    violations = _find_violations(_ROOT)
    assert not violations, "\n".join(violations)


def test_reports_missing_skill_and_absent_name(tmp_path: pathlib.Path) -> None:
    (tmp_path / _ENTRY_PATH).parent.mkdir(parents=True)
    (tmp_path / _SKILLS_PATH / "plan").mkdir(parents=True)
    (tmp_path / _SKILLS_PATH / "plan/references").mkdir()
    (tmp_path / _SKILLS_PATH / "publish").mkdir()
    (tmp_path / _SKILLS_PATH / "publish/SKILL.md").write_text("# publish\n\n公開工程を扱う。\n", encoding="utf-8")
    (tmp_path / _SKILLS_PATH / "plan/SKILL.md").write_text("# plan\n\n計画担当は計画工程を担う。\n", encoding="utf-8")
    (tmp_path / _SKILLS_PATH / "plan/references/roles.md").write_text("実装担当は実行工程を担う。\n", encoding="utf-8")
    (tmp_path / _ENTRY_PATH).write_text(
        "# atk-mode\n\n## 用語\n\n"
        "- **計画担当**: 計画工程の担当（plan）。\n"
        "- **実装担当・公開担当**: 実行と公開の担当\n  （plan）。\n"
        "- **全体検証**: 全体の検証（plan、verify）。\n"
        "- **計画担当・公開工程**: 計画と公開（plan、publish）。\n"
        "- **hook通知**: hookの通知。\n"
        "- **公開工程**: 公開の工程（plan）。\n"
        "\n## 次\n\n- **対象外**: 別の節（missing）。\n",
        encoding="utf-8",
    )

    assert _find_violations(tmp_path) == [
        "公開担当: 括弧のスキルの文書に名前が現れない",
        "全体検証: planの文書にどの名前も現れない",
        "全体検証: 括弧のスキルが無い: verify",
        "全体検証: 括弧のスキルの文書に名前が現れない",
        "公開工程: planの文書にどの名前も現れない",
        "公開工程: 括弧のスキルの文書に名前が現れない",
    ]


def test_reports_missing_glossary(tmp_path: pathlib.Path) -> None:
    (tmp_path / _ENTRY_PATH).parent.mkdir(parents=True)
    (tmp_path / _ENTRY_PATH).write_text("# atk-mode\n\n## 場面とスキル\n", encoding="utf-8")

    assert _find_violations(tmp_path) == [f"{_ENTRY_PATH}: 「{_GLOSSARY_HEADING}」に項目が無い"]
