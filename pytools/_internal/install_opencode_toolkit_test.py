from pathlib import Path

import pytest
import pytilpack.jsonc
import yaml

from pytools import post_apply
from pytools._internal import common, install_opencode_toolkit, local_plugin_release, setup_opencode_cli
from pytools._internal.warmup_agents_server_test_support import _publish_release


def _source(root: Path) -> None:
    for plugin in ("agent-toolkit", "agent-basics"):
        skill = root / plugin / "skills" / "writing-standards"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            "---\nname: writing-standards\ndescription: 品質基準\n---\n本文と${CLAUDE_PLUGIN_ROOT}\n", encoding="utf-8"
        )
        (skill / "references").mkdir()
        (skill / "references" / "detail.md").write_text("詳細の原文\n", encoding="utf-8")
    manual = root / "agent-toolkit" / "skills" / "manual-task"
    manual.mkdir()
    (manual / "SKILL.md").write_text(
        "---\nname: manual-task\ndescription: 手動起動\ndisable-model-invocation: true\n---\n明示起動の本文\n",
        encoding="utf-8",
    )
    entry = root / "agent-toolkit" / "skills" / "atk-mode"
    (entry / "roles").mkdir(parents=True)
    (entry / "SKILL.md").write_text("---\nname: atk-mode\ndescription: 入口\n---\n入口の本文\n", encoding="utf-8")
    (entry / "roles" / "worker.subagent.md").write_text("役割の原文\n", encoding="utf-8")

    rules = root / "agent-toolkit" / "share" / "rules" / "common"
    rules.mkdir(parents=True)
    (rules / "01-agent.md").write_text("# 共通常時規範\n\n原文を保持する。\n", encoding="utf-8")


@pytest.mark.parametrize("config_name", ["opencode.json", "opencode.jsonc"])
@pytest.mark.parametrize("custom_config_dir", [False, True])
def test_post_apply_sync_preserves_settings_and_updates_owned_skills(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config_name: str,
    *,
    custom_config_dir: bool,
) -> None:
    checkout = tmp_path / "dotfiles"
    root = _publish_release(checkout).parent
    _source(root)
    config_root = tmp_path / "config"
    destination = config_root / "opencode"
    destination.mkdir(parents=True)
    config = destination / config_name
    config.write_text(
        '{\n // ユーザーの接続設定\n "provider": {"local": {"name": "手元のモデル"}},'
        '\n "permission": {"bash": "ask"}, "mcp": {"custom": {"enabled": false}},'
        '\n "instructions": ["/user/rules.md"],\n}\n',
        encoding="utf-8",
    )
    before = pytilpack.jsonc.loads(config.read_text(encoding="utf-8"))
    agents = destination / "AGENTS.md"
    agents.write_text("# ユーザーの規範\n", encoding="utf-8")
    custom = destination / "skills" / "custom" / "SKILL.md"
    custom.parent.mkdir(parents=True)
    custom.write_text("ユーザーのスキル", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_root))
    if custom_config_dir:
        monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(destination))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "unused-config"))
    else:
        monkeypatch.delenv("OPENCODE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: checkout)
    monkeypatch.setattr(setup_opencode_cli, "find_launcher", lambda: tmp_path / "opencode")

    results, _ = post_apply.run([("OpenCode toolkit", install_opencode_toolkit.run)])
    assert results[0].ok and results[0].changed
    updated = pytilpack.jsonc.loads(config.read_text(encoding="utf-8"))
    assert updated == {
        **before,
        "instructions": [
            "/user/rules.md",
            (destination / "agent-toolkit.md").as_posix(),
        ],
    }
    assert agents.read_text(encoding="utf-8") == "# ユーザーの規範\n"
    assert custom.read_text(encoding="utf-8") == "ユーザーのスキル"
    for plugin in ("agent-toolkit", "agent-basics"):
        target = destination / "skills" / f"{plugin}-writing-standards"
        frontmatter, body = (target / "SKILL.md").read_text(encoding="utf-8").split("---", 2)[1:]
        assert yaml.safe_load(frontmatter)["name"] == target.name
        assert body.endswith("\n本文と${CLAUDE_PLUGIN_ROOT}\n")
        assert (root / plugin / "skills/writing-standards").as_posix() in body
        assert (target / "references" / "detail.md").read_text(encoding="utf-8") == "詳細の原文\n"
    manual = destination / "skills" / "agent-toolkit-manual-task" / "SKILL.md"
    metadata = yaml.safe_load(manual.read_text(encoding="utf-8").split("---", 2)[1])["metadata"]
    assert metadata == {"opencode/autoinvoke": "false", "opencode/slash": "true"}
    rules = (destination / "agent-toolkit.md").read_text(encoding="utf-8")
    assert (root / "agent-toolkit").as_posix() in rules and (root / "agent-basics").as_posix() in rules

    assert "作業の前と会話の圧縮の後に、`agent-toolkit-atk-mode`のスキルを読む。\n" in rules
    assert "入口の本文" not in rules and "共通常時規範" not in rules

    entry = destination / "skills" / "agent-toolkit-atk-mode"
    assert (entry / "roles" / "worker.subagent.md").read_text(encoding="utf-8") == "役割の原文\n"
    assert not install_opencode_toolkit.run().changed

    source = root / "agent-toolkit" / "skills" / "manual-task" / "SKILL.md"
    source.unlink()
    detail = root / "agent-basics" / "skills" / "writing-standards" / "references" / "detail.md"
    detail.write_text("更新後の原文\n", encoding="utf-8")
    assert install_opencode_toolkit.run().changed
    assert not manual.parent.exists()
    assert (destination / "skills" / "agent-basics-writing-standards" / "references" / "detail.md").read_text(
        encoding="utf-8"
    ) == "更新後の原文\n"
    assert custom.is_file()


@pytest.mark.windows
@pytest.mark.usefixtures("own_process_tree")
def test_switch_interrupted_between_skill_and_rules_keeps_each_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = tmp_path / "dotfiles"
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: checkout)
    monkeypatch.setattr(setup_opencode_cli, "find_launcher", lambda: tmp_path / "opencode")
    first = tmp_path / "opencode"
    second = tmp_path / "second"
    entry = Path("skills/agent-toolkit-atk-mode/SKILL.md")
    source = Path("agent-toolkit/skills/atk-mode")
    reference = Path("roles/worker.subagent.md")

    def publish(version: str) -> Path:
        root = _publish_release(checkout, version).parent
        _source(root)
        (root / source / "SKILL.md").write_text(f"---\nname: atk-mode\n---\n{version}\n")
        (root / source / reference).write_text(version)
        local_plugin_release._remove_unused_releases(root.parent.parent, root)  # noqa: SLF001
        return root

    def check(destination: Path, release: Path) -> None:
        skill = (destination / entry).read_text()
        assert (release / source).as_posix() in skill
        assert (release / "agent-basics").as_posix() in skill
        assert skill.splitlines()[-1] == (release / source / reference).read_text() == release.name

    old = publish("old")
    monkeypatch.delenv("OPENCODE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert install_opencode_toolkit.run().changed
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(second))
    conflict = second / "skills/agent-toolkit-manual-task"
    conflict.mkdir(parents=True)
    for version in ("failed1", "failed2"):
        publish(version)
        with pytest.raises(ValueError, match="ユーザー所有"):
            install_opencode_toolkit.run()
    conflict.rmdir()
    current = publish("current")
    assert not any(current.parent.glob("failed*"))
    assert install_opencode_toolkit.run().changed
    new = publish("new")
    check(first, old)
    check(second, current)

    write = common.atomic_write_bytes

    def interrupt(path: Path, data: bytes, **kwargs: object) -> bool:
        result = write(path, data, tag=str(kwargs["tag"]))
        if path == first / entry:
            check(first, new)
            assert old.as_posix() in (first / "agent-toolkit.md").read_text()
            raise KeyboardInterrupt
        return result

    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(first))
    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(common, "atomic_write_bytes", interrupt)
        install_opencode_toolkit.run()
    latest = publish("latest")
    assert old.is_dir()
    check(first, new)
    check(second, current)
    assert install_opencode_toolkit.run().changed
    publish("next")
    check(first, latest)
    check(second, current)
    assert not old.exists() and not new.exists()


def test_missing_cli_and_owned_path_conflict_do_not_overwrite_user_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "dotfiles"
    _source(_publish_release(root).parent)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("OPENCODE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: root)
    monkeypatch.setattr(setup_opencode_cli, "find_launcher", lambda: None)
    assert not install_opencode_toolkit.run().changed
    destination = tmp_path / "config" / "opencode"
    assert not destination.exists()
    conflict = destination / "skills" / "agent-toolkit-manual-task" / "SKILL.md"
    conflict.parent.mkdir(parents=True)
    conflict.write_text("ユーザーのスキル", encoding="utf-8")
    monkeypatch.setattr(setup_opencode_cli, "find_launcher", lambda: tmp_path / "opencode")
    results, _ = post_apply.run([("OpenCode toolkit", install_opencode_toolkit.run)])
    assert not results[0].ok and not results[0].changed
    assert conflict.read_text(encoding="utf-8") == "ユーザーのスキル"
    assert not (destination / "agent-toolkit.md").exists()


def test_resync_replaces_legacy_rules_body_and_requires_entry_skill(tmp_path: Path) -> None:
    root = tmp_path / "dotfiles"
    _source(root)
    destination = tmp_path / "config" / "opencode"
    destination.mkdir(parents=True)
    legacy = destination / "agent-toolkit.md"
    legacy.write_text(
        '<atk-auto source="dotfiles" kind="opencode-host">\n# OpenCodeでのagent-toolkit\n\n'
        '<atk-auto source="agent-toolkit" kind="rules" path="agent-toolkit/share/rules/common/01-agent.md">\n'
        "# 01-agent.md: エージェントの振る舞い\n</atk-auto>\n</atk-auto><!-- opencode-host -->\n",
        encoding="utf-8",
    )
    config = destination / "opencode.json"
    config.write_text(f'{{"instructions": ["{legacy.as_posix()}"]}}\n', encoding="utf-8")

    assert install_opencode_toolkit.sync(root, destination)

    body = legacy.read_text(encoding="utf-8")
    assert 'kind="rules"' not in body and "01-agent.md" not in body
    assert "`agent-toolkit-atk-mode`のスキルを読む" in body

    assert pytilpack.jsonc.loads(config.read_text(encoding="utf-8"))["instructions"] == [
        legacy.as_posix(),
    ]

    (root / "agent-toolkit" / "skills" / "atk-mode" / "SKILL.md").unlink()
    legacy.write_text('<atk-auto source="dotfiles" kind="opencode-host">\n旧バージョン\n', encoding="utf-8")
    with pytest.raises(ValueError, match="atk-mode"):
        install_opencode_toolkit.sync(root, destination)
    assert legacy.read_text(encoding="utf-8") == '<atk-auto source="dotfiles" kind="opencode-host">\n旧バージョン\n'


def test_interrupted_sync_is_completed_by_next_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "dotfiles"
    _source(root)
    destination = tmp_path / "opencode"
    write = common.atomic_write_bytes
    written: list[Path] = []

    def interrupt(path: Path, data: bytes, **kwargs: object) -> bool:
        if len(written) == 2:
            raise KeyboardInterrupt
        written.append(path)
        return write(path, data, tag=str(kwargs.get("tag")))

    monkeypatch.setattr(common, "atomic_write_bytes", interrupt)
    with pytest.raises(KeyboardInterrupt):
        install_opencode_toolkit.sync(root, destination)
    monkeypatch.setattr(common, "atomic_write_bytes", write)
    assert install_opencode_toolkit.sync(root, destination)
    assert not install_opencode_toolkit.sync(root, destination)


@pytest.mark.parametrize("instructions", ["", '\n  "instructions": [\n    "/user/rules.md" // 自分の規範\n  ],'])
def test_sync_keeps_comments_in_user_settings(tmp_path: Path, instructions: str) -> None:
    root = tmp_path / "dotfiles"
    _source(root)
    destination = tmp_path / "opencode"
    destination.mkdir()
    config = destination / "opencode.jsonc"
    config.write_text(f'{{\n  // 社内プロキシ用。消さないこと{instructions}\n  "model": "a/b"\n}}\n', encoding="utf-8")
    before = common.read_settings(config)[1]
    assert install_opencode_toolkit.sync(root, destination)
    source, after = common.read_settings(config)
    rules = (destination / "agent-toolkit.md").as_posix()
    assert after == {**before, "instructions": [*before.get("instructions", []), rules]}
    assert source is not None and "消さないこと" in source
    assert ("自分の規範" in source) == bool(instructions)


@pytest.mark.parametrize("old_first", [True, False])
def test_sync_instructions_registers_only_one_managed_path(tmp_path: Path, old_first: bool) -> None:
    config = tmp_path / "opencode.jsonc"
    path = tmp_path / "personal.md"
    old, new = "old/*.md", path.as_posix()
    first, last = (old, new) if old_first else (new, old)
    config.write_text(f'{{"instructions":["user","{first}","user","{last}"]}}', encoding="utf-8")
    assert install_opencode_toolkit.sync_instructions(tmp_path, path, "rules", replaced=old)
    assert common.read_settings(config)[1]["instructions"] == ["user", new, "user"]
    assert not install_opencode_toolkit.sync_instructions(tmp_path, path, "rules", replaced=old)
