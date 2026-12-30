import hashlib
import shutil
from pathlib import Path

import pytest

from pytools._internal import common, connect_personal_norms, install_opencode_toolkit, setup_codex_links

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
    files = {path.resolve() for path in (home / ".claude/rules").rglob("*.md", recurse_symlinks=True) if path.is_file()}
    return "\n".join(path.read_text(encoding="utf-8") for path in files)


def _received(home: Path) -> dict[str, str]:
    opencode = install_opencode_toolkit.config_dir()
    paths = [Path(item).expanduser() for item in common.read_settings(opencode / "opencode.jsonc")[1]["instructions"]]
    globbed = [file for path in paths for file in path.parent.glob(path.name)]
    agy = list((home / ".gemini/config/rules").glob("*.md"))
    assert all(path.read_text(encoding="utf-8").startswith("---\ntrigger: always_on\n---\n") for path in agy)
    return {
        "claude": _claude_rules(home),
        "codex": (home / ".codex/AGENTS.md").read_text(encoding="utf-8"),
        "agy": "\n".join(path.read_text(encoding="utf-8") for path in agy),
        "opencode": "\n".join(path.read_text(encoding="utf-8") for path in globbed),
    }


def _assert_received(home: Path, **counts: int) -> None:
    for cli, text in _received(home).items():
        assert {mark: text.count(f"目印{mark}の文") for mark in counts} == counts, cli


@pytest.fixture(name="opencode")
def _opencode(home: Path) -> Path:
    del home
    return _write(
        install_opencode_toolkit.config_dir() / "opencode.jsonc",
        '{\n  "instructions": [\n    "/user/rules.md", // 自分の規範\n    "~/.config/agent-toolkit/rules/*.md" // 旧い指定\n  ]\n}\n',
    )


@pytest.mark.usefixtures("opencode")
def test_unreadable_rule_preserves_all_delivered_copies(home: Path) -> None:
    rules = home / connect_personal_norms.RULES
    first = _write(rules / "first.md", "目印Aの文")
    second = _write(rules / "second.md", "目印Bの文")
    _connect(changed=True)
    _assert_received(home, A=1, B=1)
    first.write_text("目印Cの文", encoding="utf-8")
    second.write_bytes(b"\xff")
    outcome = connect_personal_norms.run()
    assert outcome.failure and "second.md" in outcome.failure
    second.write_text("目印Bの文", encoding="utf-8")
    first.write_text("目印Aの文", encoding="utf-8")
    _assert_received(home, A=1, B=1, C=0)


@pytest.mark.usefixtures("opencode")
def test_nested_and_linked_rules_reach_each_cli_once_and_disappear_with_the_source(home: Path) -> None:
    rules = home / connect_personal_norms.RULES
    _write(rules / "same.md", "目印Aの文\n")
    nested = _write(rules / "work/deep/same.md", "目印Bの文\n")
    _write(rules / "work%2Fdeep%2Fsame.md", "目印Cの文\n")
    outside = _write(home / "elsewhere/linked.md", "目印Dの文\n")
    setup_codex_links.sync_directory_link(rules / "linked", outside.parent)
    setup_codex_links.sync_directory_link(rules / "loop/again", rules / "loop")
    assert not _connect(changed=True)
    _assert_received(home, A=1, B=1, C=1, D=1)
    _connect(changed=False)

    nested.unlink()
    outside.unlink()
    _connect(changed=True)
    _assert_received(home, A=1, B=0, C=1, D=0)


def test_rules_in_the_old_location_are_delivered_until_they_are_moved(home: Path, opencode: Path) -> None:
    rules = home / connect_personal_norms.RULES
    old = home / connect_personal_norms.OLD_RULES
    kept = _write(old / "team/kept.md", "目印Aの文\n")
    plugin = _write(old / "plugin.md", "目印Bの文\n")
    both = _write(old / "both.md", "目印Cの文\n")
    _write(rules / "both.md", "目印Dの文\n")
    _write(rules / "team/other.md", "目印Eの文\n")
    override = _write(old / "myprojects.md", "目印Fの文\n")
    first = '<atk-auto source="dotfiles" kind="rules" path=".chezmoi-source/x">\n'
    quoted = _write(old / "myprojects-common.md", f"{first}目印Gの文\n</atk-auto>\n")
    _write(rules / "myprojects-common.md", f"{first}目印Hの文\n</atk-auto>\n")
    setup_codex_links.sync_directory_link(home / ".claude/rules/agent-toolkit-personal", old)

    notices = _connect(changed=True)
    remaining, covered = notices
    assert "2027年6月28日" in remaining and remaining.endswith("myprojects.md、plugin.md、team/kept.md")
    assert "both.md" not in remaining
    assert "届いていない" in covered and covered.endswith(": both.md、myprojects-common.md")
    _assert_received(home, A=1, B=1, C=0, D=1, E=1, F=1, G=0, H=1)
    assert "目印Gの文" in quoted.read_text(encoding="utf-8")
    assert "// 自分の規範" in opencode.read_text(encoding="utf-8")
    assert _connect(changed=False) == notices
    _assert_received(home, A=1, B=1, C=0, D=1, E=1, F=1, G=0, H=1)
    assert "~/.config/agent-toolkit/rules/team/kept.md" in _received(home)["codex"]

    plugin.write_text("目印Iの文\n", encoding="utf-8")
    _connect(changed=True)
    _assert_received(home, A=1, B=0, I=1)
    assert kept.read_text(encoding="utf-8") == "目印Aの文\n"

    kept.rename(rules / "team/kept.md")
    kept.write_text("目印Jの文\n", encoding="utf-8")
    redistributed = _connect(changed=True)[-1]
    assert "届いていない" in redistributed and redistributed.endswith(": both.md、myprojects-common.md、team/kept.md")
    _assert_received(home, A=1, J=0)
    kept.unlink()
    for path in (plugin, both, override, quoted):
        path.unlink()
    kept.parent.rmdir()
    assert not _connect(changed=True)
    _assert_received(home, A=1, B=0, C=0, D=1, E=1, F=0, H=1, I=0, J=0)
    assert not old.exists()
    assert sorted(path.name for path in rules.iterdir()) == ["both.md", "myprojects-common.md", "team"]


@pytest.mark.usefixtures("opencode")
@pytest.mark.parametrize("link", ["new_to_old", "inside_new_to_old"])
def test_a_user_link_between_the_locations_keeps_the_rules_and_does_not_duplicate_them(home: Path, link: str) -> None:
    rules = home / connect_personal_norms.RULES
    old = home / connect_personal_norms.OLD_RULES
    _write(old / "work.md", "目印Aの文\n")
    distributed = _write(
        old / "myprojects.md", '<atk-auto source="dotfiles" kind="rules" path=".chezmoi-source/x">\n目印Bの文\n'
    )
    if link == "new_to_old":
        rules.rmdir()
        setup_codex_links.sync_directory_link(rules, old)
    else:
        setup_codex_links.sync_directory_link(rules / "linked", old)
    assert not _connect(changed=True)
    _connect(changed=False)
    _assert_received(home, A=1, B=1)
    assert distributed.is_file()


_OLD_PROJECTS = (
    '<atk-auto source="dotfiles" kind="rules" path=".chezmoi-source/dot_config/agent-toolkit/rules/myprojects.md.tmpl">\n'
    "# myprojects.md\n\n"
    "同一作者のプロジェクトのツールチェインと文書構成をそろえ、ユーザーが同じ手順で保守できる状態を守る。\n\n</atk-auto>\n"
)


@pytest.mark.parametrize("directory", [connect_personal_norms.OLD_RULES, Path(".claude/rules")])
@pytest.mark.parametrize("after", [False, True])
def test_save_during_removal_survives(home: Path, directory: Path, monkeypatch: pytest.MonkeyPatch, after: bool) -> None:
    old = _write(home / directory / "myprojects.md", _OLD_PROJECTS)
    _write(home / connect_personal_norms.RULES / old.name, "new")
    rename = Path.rename

    def save(path: Path, target: Path) -> Path:
        if path == old and not after:
            old.write_bytes(b"saved")
        result = rename(path, target)
        if path == old and after:
            old.write_bytes(b"saved")
        return result

    monkeypatch.setattr(Path, "rename", save)
    connect_personal_norms.run()
    assert old.read_bytes() == b"saved"


def test_same_custom_text_in_both_locations_is_not_a_distribution(home: Path) -> None:
    for entry in connect_personal_norms.MOVED_RULES:
        for directory in (connect_personal_norms.OLD_RULES, connect_personal_norms.RULES, Path(".claude/rules")):
            _write(home / directory / entry.path, "自作だけ")
    notices = _connect(changed=True)
    assert _connect(changed=False) == notices
    for entry in connect_personal_norms.MOVED_RULES:
        assert entry.path.name in notices[-1]
        for directory in (connect_personal_norms.OLD_RULES, Path(".claude/rules")):
            assert (home / directory / entry.path).read_text(encoding="utf-8") == "自作だけ"


def test_unconfigurable_opencode_keeps_receiving_the_distributed_rules(home: Path) -> None:
    body = _OLD_PROJECTS
    old = _write(home / connect_personal_norms.OLD_RULES / "myprojects.md", body)
    _write(home / connect_personal_norms.RULES / "myprojects.md", body)
    config = _write(
        install_opencode_toolkit.config_dir() / "opencode.json", '{"instructions": "~/.config/agent-toolkit/rules/*.md"}'
    )
    outcome = connect_personal_norms.run()
    assert outcome.failure is not None and "OpenCode" in outcome.failure
    assert old.is_file()
    config.write_text("{}", encoding="utf-8")
    _connect(changed=True)
    assert not old.exists()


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


@pytest.mark.usefixtures("opencode")
def test_same_heading_does_not_identify_a_distributed_rule(home: Path) -> None:
    for name in ("myprojects.md", "ssh-peer-hosts.local.md"):
        heading = (
            f"# {name}: 自分の接続手順\n"
            if name.startswith("ssh")
            else (
                '<atk-auto source="dotfiles" kind="rules" path=".chezmoi-source/dot_config/agent-toolkit/rules/myprojects.md.tmpl">\n'
            )
        )
        _write(home / connect_personal_norms.OLD_RULES / name, heading + "自分の記述\n")
        _write(home / connect_personal_norms.RULES / name, "新しい規範\n")
    for changed in (True, False):
        (notice,) = _connect(changed=changed)
        for name in ("myprojects.md", "ssh-peer-hosts.local.md"):
            assert name in notice
            assert "自分の記述" in (home / connect_personal_norms.OLD_RULES / name).read_text(encoding="utf-8")


def test_distributed_rules_move_without_a_duplicate(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("myprojects-common.md", "myprojects.md", "ssh-peer-hosts.local.md"):
        monkeypatch.setitem(connect_personal_norms._DISTRIBUTED, name, {hashlib.sha256(f"{name}の本文\n".encode()).hexdigest()})
        _write(home / ".claude/rules" / name, f"{name}の本文\n")
        _write(home / connect_personal_norms.OLD_RULES / name, f"{name}の本文\n")
        _write(home / connect_personal_norms.RULES / name, f"{name}の本文\n")
    agents = _write(home / ".codex/AGENTS.md", _LEGACY + "\n# 足した指示\n")

    _connect(changed=True)
    text = agents.read_text(encoding="utf-8")
    assert "旧い規範" not in text and "# 足した指示" in text
    for name in ("myprojects-common.md", "myprojects.md", "ssh-peer-hosts.local.md"):
        assert not (home / connect_personal_norms.OLD_RULES / name).exists()
        assert _claude_rules(home).count(f"{name}の本文") == 1 == text.count(f"{name}の本文")
    _connect(changed=False)


def test_first_delivery_waits_for_all_rules_to_be_readable(home: Path) -> None:
    broken = home / connect_personal_norms.RULES / "broken.md"
    broken.write_bytes(b"\xff")
    _write(home / connect_personal_norms.RULES / "good.md", "読める規範\n")
    outcome = connect_personal_norms.run()
    assert outcome.failure is not None and "broken.md" in outcome.failure
    assert not (home / ".codex/AGENTS.md").exists()
    _write(broken, "修復した規範")
    _connect(changed=True)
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


@pytest.fixture(name="moved_skill", params=["apply-followup-ledger", "operate-ak110-projects"])
def _moved_skill(home: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> tuple[Path, Path]:
    name = request.param
    monkeypatch.setitem(
        connect_personal_norms._SKILL_FILES,
        name,
        {
            "SKILL.md": {hashlib.sha256("旧い本文\n".encode()).hexdigest()},
            "references/guide.md": {hashlib.sha256(text.encode()).hexdigest() for text in ("初版\n", "移行直前\n")},
        },
    )
    source = _write(home / connect_personal_norms.SKILLS / name / "SKILL.md", "新しい本文\n")
    _write(home / ".claude/skills" / name / "references/guide.md", "初版\n")
    return source, _write(home / ".claude/skills" / name / "SKILL.md", "旧い本文\n")


def test_distributed_skill_becomes_a_link_and_stays_linked(moved_skill: tuple[Path, Path]) -> None:
    source, dest = moved_skill
    assert not _connect(changed=True)
    for _ in range(2):
        assert common.is_link_like(dest.parent) and dest.read_text(encoding="utf-8") == "新しい本文\n"
        assert [path.name for path in dest.parent.parent.iterdir()] == [dest.parent.name]
        _connect(changed=False)
    assert source.is_file()


def test_distributed_skill_stays_usable_when_the_link_cannot_be_created(
    moved_skill: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, dest = moved_skill

    def denied(*_args: object) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(setup_codex_links, "_create_link", denied)
    outcome = connect_personal_norms.run()
    assert outcome.failure is not None and dest.parent.name in outcome.failure
    assert dest.read_text(encoding="utf-8") == "旧い本文\n"


def test_interrupted_move_is_resumed(moved_skill: tuple[Path, Path]) -> None:
    _, dest = moved_skill
    dest.parent.rename(dest.parent.with_name(f".{dest.parent.name}.agent-toolkit-personal"))
    _connect(changed=True)
    assert dest.read_text(encoding="utf-8") == "新しい本文\n"
    assert [path.name for path in dest.parent.parent.iterdir()] == [dest.parent.name]


@pytest.mark.parametrize("interrupted", [False, True])
@pytest.mark.parametrize("edit", ["body", "reference", "extra", "both"])
def test_custom_skill_survives_repeated_updates(moved_skill: tuple[Path, Path], interrupted: bool, edit: str) -> None:
    source, body = moved_skill
    dest = body.parent
    saved = dest
    if interrupted:
        saved = dest.rename(dest.with_name(f".{dest.name}.agent-toolkit-personal"))
        setup_codex_links.sync_directory_link(dest, source.parent)
    if edit in {"body", "both"}:
        _write(saved / "SKILL.md", "mine")
    if edit == "reference":
        _write(saved / "references/guide.md", "mine")
    if edit in {"extra", "both"}:
        _write(saved / "extra.txt", "private")
    expected = {path: path.read_bytes() for path in saved.rglob("*") if path.is_file()}
    for changed in (True, False):
        (notice,) = _connect(changed=changed)
        assert dest.name in notice
        for path, data in expected.items():
            assert path.read_bytes() == data
        assert source.read_text(encoding="utf-8") == "新しい本文\n"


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


def test_update_preserves_text_and_second_block(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    custom = home / "custom"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(custom))
    rule = _write(home / connect_personal_norms.RULES / "own.md", "before")
    _connect(changed=True)
    assert (custom / "rules/agent-toolkit-personal/own.md").samefile(rule)
    assert not (home / ".claude/rules/agent-toolkit-personal").exists()
    path = home / ".codex/AGENTS.md"
    first = path.read_text(encoding="utf-8")
    suffix = "my text\n<!-- agent-toolkit-personal:end -->\n" + first
    _write(path, first + suffix)
    _write(rule, "after")
    _connect(changed=True)
    _connect(changed=False)
    assert path.read_text(encoding="utf-8") == first.replace("before", "after") + suffix
