import re
from pathlib import Path

import pytest
from agent_toolkit._common import skill_modes
from agent_toolkit._testing.rules_context_support import ENTRY_GUIDANCE_COMMAND

from scripts.verification_scan_rules import scan_files

_ENTRY = Path(__file__).resolve().parent / skill_modes.ENTRY_SKILL / "SKILL.md"
_ROOT = _ENTRY.parents[3]
_SKILLS = _ENTRY.parents[1]

# Claude Codeは自動圧縮の後、起動済みのスキルの内容を付け直すが、長い内容は途中までに短縮する。
# 付け直す内容は「Base directory for this skill: <導入先の絶対パス>」の1行と、frontmatterを除いた本文である。
# Claude Code 2.1.327のtranscriptの`invoked_skills`では、この内容を19,900文字に縮め、短縮の印を付けて計20,000文字にしていた。
# 先頭の1行の分（約150文字）と余裕を引いた本文の文字数を上限にする。
_MAX_BODY_CHARACTERS = 19_000


# test-copy-contract: 圧縮後に付け直される範囲へ入口の本文の全体が収まることを、本文の量で保証する。
def test_entry_body_fits_reattached_range() -> None:
    text = _ENTRY.read_text(encoding="utf-8")
    frontmatter = re.match(r"---\n.*?\n---\n", text, flags=re.DOTALL)
    assert frontmatter is not None
    assert len(text) - frontmatter.end() <= _MAX_BODY_CHARACTERS


def _named_works(text: str) -> list[str]:
    section = text.split("\n## 場面とスキル\n", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    lists = [block for block in re.split(r"\n\s*\n", section) if block.lstrip().startswith("- ")]
    assert lists, "入口「場面とスキル」に名指しの作業の箇条が無い"
    return re.findall(r"^- ([a-z][a-z0-9-]*): ", lists[0], flags=re.MULTILINE)


def test_entry_lists_every_work_the_hooks_resolve() -> None:
    works = _named_works(_ENTRY.read_text(encoding="utf-8"))
    assert sorted(works) == sorted(skill_modes.ENTRY_WORKS)
    # `/atk-mode <作業>`は同名のスキル`agent-toolkit:<作業>`へ読み替えるため、作業ごとにスキルが要る。 pyfltr: allow-comment
    for work in works:
        resolved, _ = skill_modes.resolve_work(skill_modes.ENTRY_SKILL, work)
        assert resolved == f"agent-toolkit:{work}"
        assert (_SKILLS / work / "SKILL.md").is_file(), work


def test_dialogue_choices_exclude_autonomous_work() -> None:
    works = _named_works(_ENTRY.read_text(encoding="utf-8"))
    assert set(works) - {"process-loop", "process-wi"} == skill_modes.DIALOGUE_WORKS


def test_argument_hint_lists_every_named_work() -> None:
    hint = re.search(r'^argument-hint: "\[([^\]]+)\]', _ENTRY.read_text(encoding="utf-8"), flags=re.MULTILINE)
    assert hint is not None
    request, *works = hint[1].split("|")
    assert request == "依頼"
    assert sorted(works) == sorted(skill_modes.ENTRY_WORKS)


def _invalid_uses(text: str) -> list[tuple[int, str]]:
    invalid = []
    for number, line in enumerate(text.splitlines(), 1):
        for match in ENTRY_GUIDANCE_COMMAND.finditer(line):
            work = match["work"]
            if work == "<作業>":
                continue
            resolved, _ = skill_modes.resolve_work(skill_modes.ENTRY_SKILL, work)
            if resolved == skill_modes.ENTRY_SKILL:
                invalid.append((number, match[0]))
    return invalid


def test_distributed_guidance_names_only_accepted_entry_work() -> None:
    sources = [*scan_files(__file__), *scan_files(__file__, "markdown"), *scan_files(__file__, "readme")]
    invalid = [
        f"{path.relative_to(_ROOT)}:{line}: {command}"
        for path in sorted(sources)
        for line, command in _invalid_uses(path.read_text(encoding="utf-8"))
    ]
    assert not invalid, "\n".join(invalid)


@pytest.mark.parametrize(
    ("command", "accepted"),
    [
        ("/agent-toolkit:atk-mode review-session batch", True),
        ("$atk-mode process-wi", True),
        ("`$atk-mode \t process-wi single-lane`", True),
        ("`/atk-mode <作業>`", True),
        # `subagent`は入口の作業から外れ、委譲先の手順はdelegateスキルが持つ。 pyfltr: allow-comment
        ("委譲の依頼文には、[`/atk-mode subagent <役割名>`](../delegate/SKILL.md)の起動を書く。", False),
        ("委譲元が依頼文ではなく主セッションで `/atk-mode subagent existing` を起動する。", False),
        ("/atk-mode unregistered", False),
    ],
)
def test_guidance_names_only_accepted_work(command: str, accepted: bool) -> None:
    assert (not _invalid_uses(command)) is accepted


@pytest.mark.parametrize("entry", ["/atk-mode", "$atk-mode", "/agent-toolkit:atk-mode"])
@pytest.mark.parametrize("arguments", ["subagent existing", " made-up", "\tmade-up", "process-wi/extra"])
def test_main_guidance_reports_the_rejected_work(entry: str, arguments: str) -> None:
    command = f"{entry} {arguments}"
    guidance = f"主セッションでは `{command}` を起動する。"
    invalid = _invalid_uses(guidance)
    assert len(invalid) == 1
    assert invalid[0][1].split()[-1] == arguments.split()[0]
