import posixpath
import re
from pathlib import Path

import pytest
from agent_toolkit._common import skill_modes
from agent_toolkit._testing.rules_context_support import ENTRY_GUIDANCE_COMMAND

from scripts.verification_scan_rules import scan_files

_ENTRY = Path(__file__).resolve().parent / skill_modes.ENTRY_SKILL / "SKILL.md"
_ROOT = _ENTRY.parents[3]
_DELEGATE_ROUTE = re.compile(r"^\| `subagent <役割名>` \| 委譲先 \|", re.MULTILINE)
_ROLE_ARGUMENT = re.compile(r"[^\S\r\n]+([^\s`\"']+)")
_LINK_DESTINATION = re.compile(r"`\]\(([^\s)]+)\)")
_DELEGATE_GUIDE = _ENTRY.parent / "playbooks/subagent.md"

# Claude Codeは自動圧縮の後、起動済みのスキルの内容を先頭の5,000トークンまでしか付け直さない（公式資料のskillsの頁）。
# 付け直す内容は「Base directory for this skill: <導入先の絶対パス>」の1行と、frontmatterを除いた本文である。
# 2026年11月17〜18日のClaude Code 2.1.326・2.1.327のtranscriptで、compact後の`invoked_skills`の内容から観測した。
# トークナイザーを試験で使えないため本文の文字数で確かめる。
# 2026年11月19日の実測は3,590文字で2,727トークン（1文字0.76トークン）である。
# 1文字1.1トークンまで増えても5,000トークンに収まる約4,545文字から、
# 先頭の1行の分（約150文字）を引いた本文の文字数を上限にする。
_MAX_BODY_CHARACTERS = 4_400


# test-copy-contract: 圧縮後に付け直される範囲へ入口の本文の全体が収まることを、本文の量で保証する。
def test_entry_body_fits_reattached_range() -> None:
    text = _ENTRY.read_text(encoding="utf-8")
    frontmatter = re.match(r"---\n.*?\n---\n", text, flags=re.DOTALL)
    assert frontmatter is not None
    assert len(text) - frontmatter.end() <= _MAX_BODY_CHARACTERS


def test_entry_table_names_every_work_the_hooks_resolve() -> None:
    rows = re.findall(r"^\| `([a-z-]+)[ `]", _ENTRY.read_text(encoding="utf-8"), flags=re.MULTILINE)
    assert set(rows) == {*skill_modes.ENTRY_WORKS, "subagent"}


def test_argument_hint_lists_every_named_work() -> None:
    hint = re.search(r'^argument-hint: "\[([a-z|-]+)\]', _ENTRY.read_text(encoding="utf-8"), flags=re.MULTILINE)
    assert hint is not None
    assert set(hint[1].split("|")) == set(skill_modes.ENTRY_WORKS)


def _delegate_role(line: str, command: re.Match[str], source: Path) -> str | None:
    if line[max(0, command.start() - 2) : command.start()] != "[`":
        return None
    argument = _ROLE_ARGUMENT.match(line, command.end())
    if argument is None:
        return None
    link = _LINK_DESTINATION.match(line, argument.end())
    if link is None or posixpath.normpath((source.parent / link[1]).as_posix()) != _DELEGATE_GUIDE.as_posix():
        return None
    return argument[1]


def _invalid_uses(text: str, entry_guide: str, roles: Path, source: Path) -> list[tuple[int, str]]:
    invalid = []
    for number, line in enumerate(text.splitlines(), 1):
        for match in ENTRY_GUIDANCE_COMMAND.finditer(line):
            work = match["work"]
            if work == "<作業>":
                continue
            resolved, _ = skill_modes.resolve_work(skill_modes.ENTRY_SKILL, work)
            if resolved != skill_modes.ENTRY_SKILL:
                continue
            if work == "subagent" and _DELEGATE_ROUTE.search(entry_guide):
                role = _delegate_role(line, match, source)
                if role is not None and (
                    role == "<役割名>" or (re.fullmatch(r"[a-z][a-z0-9-]*", role) and (roles / f"{role}.subagent.md").is_file())
                ):
                    continue
            invalid.append((number, match[0]))
    return invalid


def test_distributed_guidance_names_only_accepted_entry_work() -> None:
    entry_guide = _ENTRY.read_text(encoding="utf-8")
    sources = [*scan_files(__file__), *scan_files(__file__, "markdown"), *scan_files(__file__, "readme")]
    invalid = [
        f"{path.relative_to(_ROOT)}:{line}: {command}"
        for path in sorted(sources)
        for line, command in _invalid_uses(path.read_text(encoding="utf-8"), entry_guide, _ENTRY.parent / "roles", path)
    ]
    assert not invalid, "\n".join(invalid)


@pytest.mark.parametrize(
    ("command", "accepted"),
    [
        ("/agent-toolkit:atk-mode review-session batch", True),
        ("$atk-mode process-wi", True),
        ("`$atk-mode \t process-wi single-lane`", True),
        ("`/atk-mode <作業>`", True),
        ("委譲の依頼文には、[`/atk-mode subagent <役割名>`](playbooks/subagent.md)の起動を書く。", True),
        ("組み込み委譲の依頼文で [`$atk-mode subagent existing`](playbooks/subagent.md) の起動を指示する。", True),
        ("委譲する時は[`/agent-toolkit:atk-mode subagent existing`](playbooks/subagent.md)を案内する。", True),
        ("[`/atk-mode subagent missing`](playbooks/subagent.md)の起動を示す。", False),
        ("[`/atk-mode subagent`](playbooks/subagent.md)の起動を示す。", False),
        ("[`/atk-mode subagent existing`](playbooks/process-wi.md)の起動を示す。", False),
        ("委譲元が依頼文ではなく主セッションで `/atk-mode subagent existing` を起動する。", False),
        ("/atk-mode unregistered", False),
    ],
)
def test_guidance_uses_the_receiving_route(command: str, accepted: bool, tmp_path: Path) -> None:
    (tmp_path / "existing.subagent.md").touch()
    entry_guide = "| `subagent <役割名>` | 委譲先 | 手順 |\n| `unregistered` | 名指し | 手順 |"
    assert (not _invalid_uses(command, entry_guide, tmp_path, _ENTRY)) is accepted


@pytest.mark.parametrize("entry", ["/atk-mode", "$atk-mode", "/agent-toolkit:atk-mode"])
@pytest.mark.parametrize("arguments", ["subagent existing", " made-up", "\tmade-up", "process-wi/extra"])
def test_main_guidance_reports_the_rejected_work(entry: str, arguments: str, tmp_path: Path) -> None:
    (tmp_path / "existing.subagent.md").touch()
    entry_guide = "| `subagent <役割名>` | 委譲先 | 手順 |"
    command = f"{entry} {arguments}"
    guidance = f"主セッションでは `{command}` を起動する。"
    invalid = _invalid_uses(guidance, entry_guide, tmp_path, _ENTRY)
    assert len(invalid) == 1
    assert invalid[0][1].split()[-1] == arguments.split()[0]


def test_delegation_guidance_cannot_replace_the_receiving_route(tmp_path: Path) -> None:
    (tmp_path / "existing.subagent.md").touch()
    guidance = "[`/atk-mode subagent existing`](playbooks/subagent.md)の起動を示す。"
    assert _invalid_uses(guidance, "", tmp_path, _ENTRY)
