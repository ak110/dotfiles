import codecs
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytilpack.jsonc

from pytools._internal import common
from pytools._internal import update_claude_settings as mod
from pytools._internal.update_claude_settings import update_claude_settings
from pytools._internal.update_claude_settings_test_helpers import (
    _PROD_MANAGED_CONFIG,
    _PROD_MANAGED_SETTINGS,
    MANAGED,
    MANAGED_ALLOW,
    MANAGED_DENY,
    _run,
    _setup_run_paths,
)


def _save_after_read(monkeypatch: pytest.MonkeyPatch, path: Path, latest: str) -> None:
    read = Path.read_text

    def read_then_save(file: Path, *args, **kwargs) -> str:
        result = read(file, *args, **kwargs)
        if file == path:
            monkeypatch.setattr(Path, "read_text", read)
            path.write_text(latest, encoding="utf-8")
        return result

    monkeypatch.setattr(Path, "read_text", read_then_save)


class TestUpdateClaudeSettings:
    def test_new_file(self, tmp_path: Path):
        result = _run(tmp_path, MANAGED)
        assert result["language"] == "japanese"
        assert result["permissions"]["defaultMode"] == "plan"
        assert result["permissions"]["allow"] == MANAGED_ALLOW
        assert result["permissions"]["deny"] == MANAGED_DENY

    def test_managed_plugin_disable_is_applied(self, tmp_path: Path):
        managed = json.loads(_PROD_MANAGED_SETTINGS.read_text(encoding="utf-8"))
        result = _run(tmp_path, managed, {"enabledPlugins": {"hookify@claude-plugins-official": True}})
        assert result["enabledPlugins"]["hookify@claude-plugins-official"] is False

    def test_managed_disables_account_synced_dotfiles_plugins(self, tmp_path: Path):
        managed = json.loads(_PROD_MANAGED_SETTINGS.read_text(encoding="utf-8"))
        others = {
            "engineering@synced": True,
            "pstack@pstack-claude": False,
            "frontend-design@claude-plugins-official": False,
        }
        existing = {"enabledPlugins": {"agent-basics@synced": True, "agent-toolkit@synced": True, **others}}
        result = _run(tmp_path, managed, existing)
        assert result["enabledPlugins"]["agent-basics@synced"] is False
        assert result["enabledPlugins"]["agent-toolkit@synced"] is False
        assert {key: result["enabledPlugins"][key] for key in others} == others

    def test_managed_dialog_expiry_overwrites_existing(self, tmp_path: Path):
        managed = json.loads(_PROD_MANAGED_SETTINGS.read_text(encoding="utf-8"))
        result = _run(tmp_path, managed, {"dialogExpiry": "5m"})
        assert result["dialogExpiry"] == "never"

    @pytest.mark.parametrize("platform", ["linux", "win32"])
    @pytest.mark.parametrize("existing", [False, True], ids=["new", "existing"])
    def test_run_disables_host_instructions_and_preserves_unmanaged_settings(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        platform: str,
        existing: bool,
    ) -> None:
        managed = json.loads(_PROD_MANAGED_SETTINGS.read_text(encoding="utf-8"))
        managed_config = json.loads(_PROD_MANAGED_CONFIG.read_text(encoding="utf-8"))
        settings_path = _setup_run_paths(tmp_path, monkeypatch, managed, managed_config)
        for suffix in ("posix", "win32"):
            shutil.copyfile(
                _PROD_MANAGED_SETTINGS.with_suffix(f".{suffix}.json"),
                tmp_path / "dotfiles-root" / "share" / f"claude_settings_json_managed.{suffix}.json",
            )
        monkeypatch.setattr(mod.sys, "platform", platform)
        unmanaged = {"model": "custom-model", "mcpServers": {"custom": {"command": "custom-mcp"}}}
        manual_skills = (
            "batch",
            "claude-api",
            "claude-approvals",
            "claude-in-chrome",
            "code-review",
            "dataviz",
            "debug",
            "doctor",
            "eval-builder",
            "fewer-permission-prompts",
            "init",
            "keybindings-help",
            "loop",
            "run",
            "run-skill-generator",
            "schedule",
            "security-review",
            "ship-local",
            "simplify",
            "steward",
            "update-config",
        )
        config_path = tmp_path / "claude.json"
        if existing:
            settings_path.write_text(
                json.dumps(
                    {
                        "outputStyle": "Explanatory",
                        "includeGitInstructions": True,
                        "enableArtifact": True,
                        "disableClaudeAiConnectors": False,
                        "enableWorkflows": True,
                        "awaySummaryEnabled": True,
                        "precomputeCompactionEnabled": True,
                        "permissions": {"allow": ["mcp__plugin_agent-toolkit_pyfltr", "mcp__pyfltr"]},
                        "env": {"CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION": "1", "CUSTOM_ENV": "preserved"},
                        "skillOverrides": {"batch": "disabled", "custom-skill": "user-invocable-only"},
                        **unmanaged,
                    }
                ),
                encoding="utf-8",
            )
            config_path.write_text(json.dumps({"customAuthentication": "preserved"}), encoding="utf-8")

        first = mod.run()
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        config = json.loads(config_path.read_text(encoding="utf-8"))
        assert first.failure is None
        assert settings["outputStyle"] == "default"
        assert settings["includeGitInstructions"] is False
        assert settings["enableArtifact"] is False
        assert settings["disableClaudeAiConnectors"] is True
        assert settings["enableWorkflows"] is False
        assert settings["awaySummaryEnabled"] is False
        assert settings["precomputeCompactionEnabled"] is False
        assert "autoCompactEnabled" not in settings
        assert settings["env"]["CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION"] == "0"
        assert {name: settings["skillOverrides"][name] for name in manual_skills} == dict.fromkeys(
            manual_skills, "user-invocable-only"
        )
        assert "disableArtifact" not in settings
        assert "disableBundledSkills" not in settings
        if existing:
            assert all(settings[key] == value for key, value in unmanaged.items())
            assert "mcp__plugin_agent-toolkit_pyfltr" not in settings["permissions"]["allow"]
            assert "mcp__pyfltr" in settings["permissions"]["allow"]
            assert settings["env"]["CUSTOM_ENV"] == "preserved"
            assert settings["skillOverrides"]["custom-skill"] == "user-invocable-only"
            assert config["customAuthentication"] == "preserved"

        second = mod.run()
        assert second.failure is None
        assert not second.changed
        assert json.loads(settings_path.read_text(encoding="utf-8")) == settings
        assert json.loads(config_path.read_text(encoding="utf-8")) == config

    @pytest.mark.parametrize(
        ("existing", "expected"),
        [
            ({}, {}),
            ({"commit": "Co-Authored-By: {model} / {effort} <noreply@anthropic.com>"}, {}),
            (
                {"commit": "Co-Authored-By: {model} / {effort} <noreply@anthropic.com>", "sessionUrl": True},
                {"sessionUrl": True},
            ),
            ({"commit": "", "pr": "custom"}, {"commit": "", "pr": "custom"}),
        ],
    )
    def test_only_the_old_managed_commit_value_is_removed(self, tmp_path: Path, existing: dict, expected: dict) -> None:
        managed = json.loads(_PROD_MANAGED_SETTINGS.read_text(encoding="utf-8"))
        result = _run(tmp_path, managed, {"attribution": existing} if existing else {})

        assert result.get("attribution") == (expected or None)

    @pytest.mark.parametrize(
        ("existing", "expected"), [(None, None), ("user-invocable-only", None), ("off", "off"), ("on", "on")]
    )
    def test_verify_skill_override_is_removed_unless_user_changed_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: str | None, expected: str | None
    ) -> None:
        managed = json.loads(_PROD_MANAGED_SETTINGS.read_text(encoding="utf-8"))
        settings_path = _setup_run_paths(tmp_path, monkeypatch, managed)
        overrides = {"custom-skill": "user-invocable-only"} | ({"verify": existing} if existing else {})
        settings_path.write_text(json.dumps({"skillOverrides": overrides}), encoding="utf-8")

        assert mod.run().failure is None
        result = json.loads(settings_path.read_text(encoding="utf-8"))["skillOverrides"]
        assert result.get("verify") == expected
        assert result["custom-skill"] == "user-invocable-only"

    def test_managed_env_keeps_bash_working_dir_at_project(self, tmp_path: Path):
        managed = json.loads(_PROD_MANAGED_SETTINGS.read_text(encoding="utf-8"))
        result = _run(tmp_path, managed, {"env": {"FOO": "bar"}})
        assert result["env"]["CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR"] == "1"
        assert result["env"]["FOO"] == "bar"

    @pytest.mark.parametrize("old_value", [None, "0", "1"])
    def test_managed_env_removes_obsolete_function_hooks_flag(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old_value: str | None
    ):
        managed = json.loads(_PROD_MANAGED_SETTINGS.read_text(encoding="utf-8"))
        env = {"FOO": "bar"}
        if old_value is not None:
            env["CLAUDE_CODE_ENABLE_FUNCTION_HOOKS"] = old_value
        settings_path = _setup_run_paths(tmp_path, monkeypatch, managed)
        settings_path.write_text(json.dumps({"env": env, "userSetting": True}), encoding="utf-8")
        outcome = mod.run()
        assert outcome.failure is None
        result = json.loads(settings_path.read_text(encoding="utf-8"))
        assert "CLAUDE_CODE_ENABLE_FUNCTION_HOOKS" not in managed["env"]
        assert "CLAUDE_CODE_ENABLE_FUNCTION_HOOKS" not in result["env"]
        assert result["env"]["FOO"] == "bar"
        assert result["userSetting"] is True
        assert not mod.run().changed

    def test_managed_env_directs_playwright_mcp_output_under_home(self, tmp_path: Path):
        managed = json.loads(_PROD_MANAGED_SETTINGS.read_text(encoding="utf-8"))
        result = _run(tmp_path, managed, {"env": {"FOO": "bar"}})
        assert result["env"]["PLAYWRIGHT_MCP_OUTPUT_DIR"] == f"{Path.home().as_posix()}/.cache/playwright-mcp"
        assert result["env"]["FOO"] == "bar"

    def test_managed_env_extends_mcp_connect_timeout(self, tmp_path: Path):
        managed = json.loads(_PROD_MANAGED_SETTINGS.read_text(encoding="utf-8"))
        result = _run(tmp_path, managed, {"env": {"FOO": "bar"}})
        assert result["env"]["MCP_TIMEOUT"] == "120000"
        assert result["env"]["FOO"] == "bar"

    def test_merge_preserves_existing_keys(self, tmp_path: Path):
        existing = {
            "enabledPlugins": {"foo@bar": True},
            "remote": {"enabled": True},
            "permissions": {
                "allow": ["CustomTool", "Bash"],
                "deny": ["Read(./.secret)"],
            },
        }
        result = _run(tmp_path, MANAGED, existing)

        assert result["enabledPlugins"] == {"foo@bar": True}
        assert result["remote"] == {"enabled": True}

        allow: list[str] = result["permissions"]["allow"]
        assert allow[0] == "CustomTool"
        assert allow[1] == "Bash"
        assert allow.count("Bash") == 1
        for item in MANAGED_ALLOW:
            assert item in allow

        deny: list[str] = result["permissions"]["deny"]
        assert "Read(./.secret)" in deny
        for item in MANAGED_DENY:
            assert item in deny

        assert result["permissions"]["defaultMode"] == "plan"

    def test_env_merge_preserves_existing(self, tmp_path: Path):
        managed = {"env": {"CLAUDE_CODE_NO_FLICKER": "1"}}
        existing = {"env": {"FOO": "bar"}}
        result = _run(tmp_path, managed, existing)
        assert result["env"] == {"FOO": "bar", "CLAUDE_CODE_NO_FLICKER": "1"}

    def test_managed_project_files_environment_merges_with_existing_rules(self, tmp_path: Path) -> None:
        managed = json.loads(_PROD_MANAGED_SETTINGS.read_text(encoding="utf-8"))
        declaration = next(item for item in managed["autoMode"]["environment"] if item.startswith("Project files: "))
        existing = {
            "autoMode": {
                "environment": ["$defaults", "ユーザー固有の信頼境界"],
                "allow": ["ユーザー固有の許可"],
            },
        }
        result = _run(tmp_path, managed, existing)["autoMode"]
        assert declaration in result["environment"]
        assert "ユーザー固有の信頼境界" in result["environment"]
        assert result["environment"].count("$defaults") == 1
        assert set(managed["autoMode"]["environment"]) <= set(result["environment"])
        assert "ユーザー固有の許可" in result["allow"]
        assert "$defaults" in result["allow"]


class TestHomePlaceholder:
    @pytest.mark.windows
    def test_placeholder_replaced_in_string(self, tmp_path: Path):
        managed = {"statusLine": {"command": "__HOME__/.local/bin/claude-statusline statusline"}}
        result = _run(tmp_path, managed)
        assert result["statusLine"]["command"] == f"{Path.home().as_posix()}/.local/bin/claude-statusline statusline"

    @pytest.mark.windows
    def test_placeholder_replaced_recursively_in_nested_structures(self, tmp_path: Path):
        managed = {"hooks": {"Stop": [{"hooks": [{"command": "__HOME__/x"}]}]}}
        result = _run(tmp_path, managed)
        assert result["hooks"]["Stop"][0]["hooks"][0]["command"] == f"{Path.home().as_posix()}/x"

    def test_string_without_placeholder_kept_as_is(self, tmp_path: Path):
        managed = {"language": "japanese"}
        result = _run(tmp_path, managed)
        assert result["language"] == "japanese"

    def test_windows_path_result_uses_forward_slash_format(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: Path("C:\\Users\\test")))
        managed = {"statusLine": {"command": "__HOME__/.local/bin/claude-statusline.exe statusline"}}
        result = _run(tmp_path, managed)
        assert result["statusLine"]["command"] == "C:/Users/test/.local/bin/claude-statusline.exe statusline"


class TestJsoncCommentPreservation:
    @pytest.mark.parametrize("platform", ["linux", "win32"])
    @pytest.mark.parametrize("previous", [None, 30], ids=["missing", "30-days"])
    def test_run_updates_history_retention(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pytestconfig: pytest.Config, platform: str, previous: int | None
    ) -> None:
        path = tmp_path / "settings.json"
        monkeypatch.setattr(mod, "_SETTINGS_PATH", path)
        monkeypatch.setattr(mod, "_CONFIG_PATH", tmp_path / "claude.json")
        monkeypatch.setattr(common, "find_dotfiles_root", lambda: pytestconfig.rootpath)
        monkeypatch.setattr(mod, "sys", SimpleNamespace(platform=platform))
        assert mod.run().changed
        settings = json.loads(path.read_text(encoding="utf-8"))
        days = settings.pop("cleanupPeriodDays")
        assert isinstance(days, int) and days == 60
        if previous is not None:
            settings["cleanupPeriodDays"] = previous
        prefix = '/* { "cleanupPeriodDays": 10 } */\n'
        theme = '  // テーマを選んだ理由\n  "theme": "dark",'
        source = prefix + json.dumps(settings, indent=2).removesuffix("\n}") + ",\n" + theme + "\n}\n"
        path.write_text(source, encoding="utf-8-sig")

        assert mod.run().changed
        written = path.read_bytes()
        assert written.startswith(codecs.BOM_UTF8)
        text = path.read_text(encoding="utf-8-sig")
        assert prefix in text
        assert theme in text
        assert pytilpack.jsonc.loads(text) == {**settings, "theme": "dark", "cleanupPeriodDays": 60}
        assert not mod.run().changed
        assert path.read_bytes() == written

    @pytest.mark.parametrize(
        ("latest", "expected"),
        [
            (
                '{ /* new reason */ "theme": "light", "limit": 6 }',
                '{ "cleanupPeriodDays": 180, /* new reason */ "theme": "light", "limit": 9 }',
            ),
            (
                '{ /* new reason */ "theme": "light", "limit": 6.0 }',
                '{ "cleanupPeriodDays": 180, /* new reason */ "theme": "light", "limit": 9 }',
            ),
            (
                '{ /* new reason */ "theme": "light", "limit": 6E+0, "cleanupPeriodDays": 3e1 }',
                '{ /* new reason */ "theme": "light", "limit": 9, "cleanupPeriodDays": 180 }',
            ),
            (
                '{ /* keep */ "cleanupPeriodDays": 180, "extra": {}, "limit": 6 }',
                '{ /* keep */ "cleanupPeriodDays": 180, "extra": {}, "limit": 9 }',
            ),
            (
                '{ /* already saved */ "cleanupPeriodDays": 180.0, "limit": 9e0 }',
                '{ /* already saved */ "cleanupPeriodDays": 180.0, "limit": 9e0 }',
            ),
            ('{ "renamed": 6 }', '{ "cleanupPeriodDays": 180, "limit": 9, "renamed": 6 }'),
            ('{ "theme":', None),
        ],
        ids=[
            "user-save",
            "decimal",
            "exponent",
            "days-already-set",
            "both-already-set",
            "renamed",
            "invalid",
        ],
    )
    def test_run_merges_only_pending_changes_into_latest_save(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, latest: str, expected: str | None
    ) -> None:
        path = _setup_run_paths(tmp_path, monkeypatch, {"cleanupPeriodDays": 180, "limit": 9})
        path.write_text('{ /* old reason */ "theme": "dark", "limit": 6 }', encoding="utf-8")
        _save_after_read(monkeypatch, path, latest)
        outcome = mod.run()
        assert (outcome.failure is None) == (expected is not None)
        if expected is None:
            assert outcome.failure and "読み込みに失敗" in outcome.failure
        assert path.read_bytes() == (latest if expected is None else expected).encode()

    @pytest.mark.parametrize("platform", ["linux", "win32"])
    @pytest.mark.parametrize(
        ("before", "reorder"),
        [("60000.0", False), ("6e4", False), ("60000", True)],
        ids=["decimal", "exponent", "sorted-keys"],
    )
    def test_run_merges_missing_managed_keys_after_normalizing_save(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        pytestconfig: pytest.Config,
        platform: str,
        before: str,
        reorder: bool,
    ) -> None:
        path = tmp_path / "settings.json"
        monkeypatch.setattr(mod, "_SETTINGS_PATH", path)
        monkeypatch.setattr(mod, "_CONFIG_PATH", tmp_path / "claude.json")
        monkeypatch.setattr(common, "find_dotfiles_root", lambda: pytestconfig.rootpath)
        monkeypatch.setattr(mod, "sys", SimpleNamespace(platform=platform))
        assert mod.run().changed
        settings = json.loads(path.read_text(encoding="utf-8"))
        del settings["cleanupPeriodDays"], settings["awaySummaryEnabled"]
        settings.update(theme="夜", bashOutputMaxChars=60000)
        source = json.dumps(settings, ensure_ascii=False)
        path.write_text(source.replace('"bashOutputMaxChars": 60000', '"bashOutputMaxChars": ' + before), encoding="utf-8")
        latest = json.dumps(settings, ensure_ascii=False, sort_keys=reorder)
        _save_after_read(monkeypatch, path, "/* テーマを保つ */ " + latest)

        outcome = mod.run()
        assert outcome.changed and outcome.failure is None
        saved = path.read_text(encoding="utf-8")
        assert "/* テーマを保つ */" in saved
        assert pytilpack.jsonc.loads(saved) == {
            **settings,
            "cleanupPeriodDays": 60,
            "awaySummaryEnabled": False,
            "bashOutputMaxChars": 62000,
        }
        assert not mod.run().changed
        assert path.read_text(encoding="utf-8") == saved

    def test_structural_update_uses_latest_user_values(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        managed = {"permissions": {"defaultMode": "auto"}, "cleanupPeriodDays": 180}
        path = _setup_run_paths(tmp_path, monkeypatch, managed)
        path.write_text('{"permissions": {}, "user": true}', encoding="utf-8")
        _save_after_read(monkeypatch, path, '{"user": 1, "theme": "light", "permissions": {}}')

        outcome = mod.run()
        assert outcome.changed and outcome.failure is None
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data == {**managed, "theme": "light", "user": 1}
        assert not isinstance(data["user"], bool)

    @pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
    def test_retention_insertion_with_scalar_updates(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, newline: str
    ) -> None:
        managed = {"language": "japanese", "permissions": {"defaultMode": "auto"}, "bashOutputMaxChars": 62000}
        path = _setup_run_paths(tmp_path, monkeypatch, {**managed, "cleanupPeriodDays": 180})
        source = (
            '// { "language": "old" }\n{\n'
            '    "language": "english", // english\n'
            '    "permissions": {"defaultMode" : "plan"},\n'
            '    "bashOutputMaxChars": 60000,\n'
            '    "user": {"defaultMode": "plan", "n": 60000},\n}\n'
        )
        expected = (
            source.replace('{\n    "language"', '{\n    "cleanupPeriodDays": 180,\n    "language"')
            .replace('"english"', '"japanese"')
            .replace('"plan"', '"auto"', 1)
            .replace("60000", "62000", 1)
        )
        path.write_bytes(source.replace("\n", newline).encode("utf-8-sig"))
        assert mod.run().changed
        assert path.read_bytes() == expected.replace("\n", newline).encode("utf-8-sig")
        assert not mod.run().changed

    def test_add_to_empty_jsonc(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        path = _setup_run_paths(tmp_path, monkeypatch, {"cleanupPeriodDays": 180})
        path.write_bytes(b"// {\r\n{\r\n  /* empty */\r\n}\r\n")
        assert mod.run().changed
        assert path.read_bytes() == b'// {\r\n{\r\n  "cleanupPeriodDays": 180\r\n  /* empty */\r\n}\r\n'

    def test_run_accepts_empty_settings(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        path = _setup_run_paths(tmp_path, monkeypatch, {"cleanupPeriodDays": 180})
        path.write_bytes(b"")
        assert mod.run().changed
        assert json.loads(path.read_bytes()) == {"cleanupPeriodDays": 180}

    @pytest.mark.parametrize("source", [b'{\n  // incomplete value\n  "theme":\n}\n', b"\xff", b"[]"])
    def test_run_leaves_unreadable_settings_and_updates_the_other_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: bytes
    ) -> None:
        path = _setup_run_paths(tmp_path, monkeypatch, {"cleanupPeriodDays": 180}, {"managed": True})
        path.write_bytes(source)
        outcome = mod.run()
        assert outcome.changed and outcome.failure and "読み込みに失敗" in outcome.failure
        assert path.read_bytes() == source
        assert json.loads((tmp_path / "claude.json").read_bytes()) == {"managed": True}

    @pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
    @pytest.mark.parametrize("add_key", [False, True], ids=["scalar", "add-keys"])
    def test_update_preserves_file_encoding(self, tmp_path: Path, encoding: str, add_key: bool):
        managed: dict[str, str | int] = {"language": "english"}
        if add_key:
            managed.update({"newKey": "newValue", "cleanupPeriodDays": 180})
        managed_path = tmp_path / "managed.json"
        managed_path.write_text(json.dumps(managed), encoding="utf-8")
        target_path = tmp_path / "settings.json"
        original = '{\n  // ユーザーコメント\n  "language": "japanese",\n  "enabledPlugins": {"sample@local": false}\n}\n'
        target_path.write_text(original, encoding=encoding)

        assert update_claude_settings(managed_path, target_path) is True
        written = target_path.read_bytes()
        assert written.startswith(codecs.BOM_UTF8) == (encoding == "utf-8-sig")
        text = target_path.read_text(encoding=encoding)
        if add_key:
            assert "// ユーザーコメント" in text
            assert pytilpack.jsonc.loads(text) == {**managed, "enabledPlugins": {"sample@local": False}}
        else:
            assert text == original.replace("japanese", "english")
        assert update_claude_settings(managed_path, target_path) is False
        assert target_path.read_bytes() == written


class TestUpdateClaudeConfig:
    def test_new_file(self, tmp_path: Path):
        result = _run(tmp_path, {"verbose": True})
        assert result == {"verbose": True}

    def test_merge_preserves_existing_keys(self, tmp_path: Path):
        existing = {"numStartups": 100, "verbose": False, "theme": "light"}
        result = _run(tmp_path, {"verbose": True}, existing)
        assert result["numStartups"] == 100
        assert result["theme"] == "light"
        assert result["verbose"] is True


class TestMergeRecursive:
    def test_nested_dict_merge(self, tmp_path: Path):
        existing = {"outer": {"keep": 1, "override": "old"}}
        result = _run(tmp_path, {"outer": {"override": "new", "add": 2}}, existing)
        assert result["outer"] == {"keep": 1, "override": "new", "add": 2}

    def test_list_union_dedup(self, tmp_path: Path):
        existing = {"items": ["a", "b", "c"]}
        result = _run(tmp_path, {"items": ["b", "d"]}, existing)
        assert result["items"] == ["a", "b", "c", "d"]

    def test_schema_key_is_ignored(self, tmp_path: Path):
        existing = {"language": "english"}
        managed = {"$schema": "https://example.com/schema.json", "language": "japanese"}
        result = _run(tmp_path, managed, existing)
        assert "$schema" not in result
        assert result["language"] == "japanese"

    def test_schema_key_does_not_overwrite_existing(self, tmp_path: Path):
        existing = {"$schema": "user-defined"}
        managed = {"$schema": "managed-defined", "language": "japanese"}
        result = _run(tmp_path, managed, existing)
        assert result["$schema"] == "user-defined"

    def test_dict_list_union_dedup(self, tmp_path: Path):
        hook_entry = {
            "matcher": "Write|Edit|MultiEdit",
            "hooks": [{"type": "command", "command": "claude-hook-check-mojibake"}],
        }
        existing = {"hooks": {"PreToolUse": [hook_entry]}}
        managed = {
            "hooks": {
                "PreToolUse": [
                    dict(hook_entry),
                    {"matcher": "Bash", "hooks": []},
                ]
            }
        }
        result = _run(tmp_path, managed, existing)
        pretooluse = result["hooks"]["PreToolUse"]
        assert len(pretooluse) == 2
        assert pretooluse[0] == hook_entry
        assert pretooluse[1]["matcher"] == "Bash"


def test_run_fails_without_dotfiles_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    settings_path = tmp_path / "settings.json"
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: None)
    monkeypatch.setattr(mod, "_SETTINGS_PATH", settings_path)
    monkeypatch.setattr(mod, "_CONFIG_PATH", tmp_path / "claude.json")

    outcome = mod.run()

    assert outcome.failure == "dotfilesの作業ツリーを解決できない"
    assert not settings_path.exists()


@pytest.mark.parametrize("exists", [True, False])
def test_run_rejects_edit_after_merging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exists: bool) -> None:
    path = _setup_run_paths(tmp_path, monkeypatch, {"cleanupPeriodDays": 180})
    if exists:
        path.write_text('{"cleanupPeriodDays": 30}', encoding="utf-8")
    edited = '/* 他の処理による編集 */ {"theme": "dark"}\n'
    real_write = common.write_settings_hybrid

    def edit_then_write(*args, **kwargs):
        path.write_text(edited, encoding="utf-8")
        return real_write(*args, **kwargs)

    monkeypatch.setattr(common, "write_settings_hybrid", edit_then_write)

    outcome = mod.run()
    assert not outcome.changed and outcome.failure is not None
    assert path.read_text(encoding="utf-8") == edited
    assert not list(tmp_path.glob("settings.json.*.tmp"))


def test_claude_code_mode_false_sets_env_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_CODE_MODE", "false")
    path = _setup_run_paths(tmp_path, monkeypatch, {"env": {"CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": "1"}})
    outcome = mod.run()
    assert outcome.failure is None
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["env"]["CLAUDE_CODE_EXPERIMENTAL_CODE_MODE"] == "0"


def test_managed_home_hook_is_merged_once_without_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    command = "__HOME__/dotfiles/scripts/run.py"
    managed = {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": command}]}]}}
    path = _setup_run_paths(tmp_path, monkeypatch, managed)
    read = common.read_settings
    reads: list[Path] = []

    def track(file: Path) -> tuple[str | None, dict]:
        reads.append(file)
        return read(file)

    monkeypatch.setattr(common, "read_settings", track)
    assert mod.run().changed
    assert reads.count(path) == 1
    assert (
        json.loads(path.read_text(encoding="utf-8"))["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        == f"{Path.home().as_posix()}/dotfiles/scripts/run.py"
    )
    assert "配布原本に存在しない" not in caplog.text
