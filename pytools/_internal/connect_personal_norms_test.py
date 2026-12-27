import shutil
from pathlib import Path

import pytest

from pytools._internal import common, connect_personal_norms, setup_codex_links

# 端末に残る旧い生成物の文面。今の配布元には、この2つのファイルがない。 pyfltr: allow-comment(判断の理由)
_SOURCE = ".chezmoi-source"
_LEGACY = (
    f"<!-- dotfilesリポジトリの{_SOURCE}/dot_codex/AGENTS.mdから~/.codex/AGENTS.mdへ配布する自動生成ファイル。 -->\n\n"
    f'<atk-auto source="dotfiles" kind="rules" path="{_SOURCE}/dot_claude/rules/myprojects-common.md">\n'
    "旧い規範\n</atk-auto>\n"
)

pytestmark = pytest.mark.windows


@pytest.fixture(name="home")
def _home() -> Path:
    home = Path.home()
    (home / connect_personal_norms.RULES).mkdir(parents=True, exist_ok=True)
    (home / connect_personal_norms.SKILLS).mkdir(parents=True, exist_ok=True)
    return home


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _connect(*, changed: bool) -> tuple[str, ...]:
    outcome = connect_personal_norms.run()
    assert outcome.failure is None
    assert outcome.changed is changed
    return tuple(notice.message for notice in outcome.notices)


def _claude_rules(home: Path) -> str:
    files = [path for path in (home / ".claude/rules").rglob("*.md", recurse_symlinks=True) if path.is_file()]
    return "\n".join(path.read_text(encoding="utf-8") for path in files)


def test_rules_reach_each_cli_once_and_disappear_with_the_source(home: Path) -> None:
    rule = _write(home / connect_personal_norms.RULES / "work.local.md", "目印の文\n")
    _write(home / ".claude/rules/own.md", "Claude Codeだけの規範\n")
    agents = _write(home / ".codex/AGENTS.md", "# 自分の指示\n")

    assert not _connect(changed=True)
    agy = home / ".gemini/config/rules/agent-toolkit-personal-work.local.md"
    assert agy.read_text(encoding="utf-8").startswith("---\ntrigger: always_on\n---\n")
    for text in (_claude_rules(home), agents.read_text(encoding="utf-8"), agy.read_text(encoding="utf-8")):
        assert text.count("目印の文") == 1
    assert "# 自分の指示" in agents.read_text(encoding="utf-8")
    _connect(changed=False)

    rule.write_text("直した文\n", encoding="utf-8")
    _connect(changed=True)
    for text in (_claude_rules(home), agents.read_text(encoding="utf-8"), agy.read_text(encoding="utf-8")):
        assert "目印の文" not in text and text.count("直した文") == 1

    rule.unlink()
    _connect(changed=True)
    assert not agy.exists()
    assert agents.read_text(encoding="utf-8") == "# 自分の指示\n"
    assert _claude_rules(home) == "Claude Codeだけの規範\n"


def test_distributed_rules_move_without_a_duplicate(home: Path) -> None:
    for name in ("myprojects-common.md", "myprojects.md", "ssh-peer-hosts.local.md"):
        _write(home / ".claude/rules" / name, f"{name}の本文\n")
        _write(home / connect_personal_norms.RULES / name, f"{name}の本文\n")
    agents = _write(home / ".codex/AGENTS.md", _LEGACY + "\n# 足した指示\n")

    _connect(changed=True)
    text = agents.read_text(encoding="utf-8")
    assert "旧い規範" not in text and "# 足した指示" in text
    for name in ("myprojects-common.md", "myprojects.md", "ssh-peer-hosts.local.md"):
        assert _claude_rules(home).count(f"{name}の本文") == 1 == text.count(f"{name}の本文")
    _connect(changed=False)


def test_unreadable_rule_is_reported_and_others_are_connected(home: Path) -> None:
    (home / connect_personal_norms.RULES / "broken.md").write_bytes(b"\xff")
    _write(home / connect_personal_norms.RULES / "good.md", "読める規範\n")
    outcome = connect_personal_norms.run()
    assert outcome.failure is not None and "broken.md" in outcome.failure
    assert "読める規範" in (home / ".codex/AGENTS.md").read_text(encoding="utf-8")


def test_skills_are_linked_and_only_own_links_are_removed(home: Path) -> None:
    source = _write(home / connect_personal_norms.SKILLS / "sample/SKILL.md", "共通のスキル\n").parent
    own = _write(home / ".claude/skills/own/SKILL.md", "Claude Codeだけのスキル\n")
    elsewhere = _write(home / "elsewhere/SKILL.md", "別の場所のスキル\n").parent
    setup_codex_links.sync_directory_link(home / ".claude/skills/linked", elsewhere)

    assert not _connect(changed=True)
    dest = home / ".claude/skills/sample"
    assert common.is_link_like(dest) and dest.samefile(source)
    _connect(changed=False)

    shutil.rmtree(source)
    _connect(changed=True)
    assert not common.is_link_like(dest)
    assert own.read_text(encoding="utf-8") == "Claude Codeだけのスキル\n"
    assert (home / ".claude/skills/linked/SKILL.md").is_file()


@pytest.mark.parametrize("kind", ["directory", "link"])
def test_another_skill_of_the_same_name_is_kept_and_reported(home: Path, kind: str) -> None:
    _write(home / connect_personal_norms.SKILLS / "sample/SKILL.md", "共通のスキル\n")
    dest = home / ".claude/skills/sample"
    if kind == "directory":
        _write(dest / "SKILL.md", "別のスキル\n")
    else:
        setup_codex_links.sync_directory_link(dest, _write(home / "elsewhere/SKILL.md", "別のスキル\n").parent)
    (notice,) = _connect(changed=True)
    assert "sample" in notice and "update-dotfiles" in notice
    assert (dest / "SKILL.md").read_text(encoding="utf-8") == "別のスキル\n"


@pytest.mark.parametrize("kind", ["directory", "link"])
def test_occupied_rules_location_is_kept_and_reported(home: Path, kind: str) -> None:
    _write(home / connect_personal_norms.RULES / "myprojects.md", "新しい場所の規範\n")
    old = _write(home / ".claude/rules/myprojects.md", "旧い規範\n")
    dest = home / ".claude/rules/agent-toolkit-personal"
    if kind == "directory":
        _write(dest / "own.md", "自分の規範\n")
    else:
        setup_codex_links.sync_directory_link(dest, _write(home / "elsewhere/own.md", "自分の規範\n").parent)
    (notice,) = _connect(changed=True)
    assert "agent-toolkit-personal" in notice and "update-dotfiles" in notice
    assert (dest / "own.md").read_text(encoding="utf-8") == "自分の規範\n"
    assert old.is_file()


def _moved_skill(home: Path) -> tuple[Path, Path]:
    source = _write(home / connect_personal_norms.SKILLS / "operate-ak110-projects/SKILL.md", "新しい本文\n")
    return source, _write(home / ".claude/skills/operate-ak110-projects/SKILL.md", "旧い本文\n")


def test_distributed_skill_becomes_a_link_and_stays_linked(home: Path) -> None:
    source, dest = _moved_skill(home)
    assert not _connect(changed=True)
    for _ in range(2):
        assert common.is_link_like(dest.parent) and dest.read_text(encoding="utf-8") == "新しい本文\n"
        assert [path.name for path in dest.parent.parent.iterdir()] == ["operate-ak110-projects"]
        _connect(changed=False)
    assert source.is_file()


def test_distributed_skill_stays_usable_when_the_link_cannot_be_created(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, dest = _moved_skill(home)

    def denied(*_args: object) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(setup_codex_links, "_create_link", denied)
    outcome = connect_personal_norms.run()
    assert outcome.failure is not None and "operate-ak110-projects" in outcome.failure
    assert dest.read_text(encoding="utf-8") == "旧い本文\n"


def test_interrupted_move_is_resumed(home: Path) -> None:
    _, dest = _moved_skill(home)
    dest.parent.rename(dest.parent.with_name(".operate-ak110-projects.agent-toolkit-personal"))
    _connect(changed=True)
    assert dest.read_text(encoding="utf-8") == "新しい本文\n"
    assert [path.name for path in dest.parent.parent.iterdir()] == ["operate-ak110-projects"]


@pytest.mark.parametrize("parent", ["whole", "elsewhere"])
def test_linked_claude_skills_directory_keeps_the_skill_body(home: Path, parent: str) -> None:
    source = _write(home / connect_personal_norms.SKILLS / "operate-ak110-projects/SKILL.md", "本文\n")
    claude = home / ".claude/skills"
    if claude.exists():
        claude.rmdir()
    target = home / connect_personal_norms.SKILLS if parent == "whole" else home / "deep/er/skills"
    target.mkdir(parents=True, exist_ok=True)
    setup_codex_links.sync_directory_link(claude, target)
    connect_personal_norms.run()
    assert not common.is_link_like(source.parent) and source.read_text(encoding="utf-8") == "本文\n"
    assert (claude / "operate-ak110-projects/SKILL.md").read_text(encoding="utf-8") == "本文\n"
