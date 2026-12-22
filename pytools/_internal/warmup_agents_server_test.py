"""pytools._internal.warmup_agents_server のテスト。

外部コマンド・plugin一覧を差し替え、実際の`uv`を起動せずに対象の列挙、失敗、起動確認を検証する。
"""

import asyncio
import hashlib
import json
import os
import pathlib
import subprocess

import pytest
from agent_toolkit._common import (
    plugin_environment,
    session_review,
)

from pytools._internal import common as _common
from pytools._internal import post_apply_outcome
from pytools._internal import warmup_agents_server as _warmup
from pytools._internal.warmup_agents_server import _StartupOutcome as _STARTUP_OUTCOME
from pytools._internal.warmup_agents_server_test_support import (
    _PLUGIN_ID,
    _codex_script,
    _main_checkout_config,
    _prepared,
    _setup,
    _warmed,
    _write_script,
)

from ._test_helpers import command_matches


class TestPrerequisites:
    def test_missing_uv_fails_for_approved_targets(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
        calls = _setup(monkeypatch, tmp_path)
        monkeypatch.setattr(
            _common,
            "resolve_executable",
            lambda name, **_kwargs: None if name == "uv" else pathlib.Path(name),
        )

        outcome = _warmup.run()
        assert outcome.failure and "uvの解決" in outcome.failure and "agents_server_mcp.py" in outcome.failure
        assert not _prepared(calls)

    def test_no_approved_targets_does_not_require_uv(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
        _setup(monkeypatch, tmp_path)
        monkeypatch.setattr(_warmup, "_targets", lambda: [])
        monkeypatch.setattr(_common, "resolve_executable", lambda *_args, **_kwargs: pytest.fail("uvの解決は不要"))

        assert _warmup.run() == post_apply_outcome.PostApplyOutcome()

    @pytest.mark.parametrize(
        ("broken", "expected"),
        [
            ("local", "config.json"),
            ("shared", "atk-config.json"),
            ("path", "absent"),
            ("unlinked", "端末登録に対応する共有登録がありません"),
        ],
    )
    def test_invalid_registration_is_a_failure(self, monkeypatch, tmp_path, broken, expected):
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_DOTFILES_MODE", "full")
        config = _warmup.config_settings.config_file_path()
        config.parent.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(_common, "find_dotfiles_root", lambda: tmp_path)
        monkeypatch.setattr(_warmup, "_targets", lambda: pytest.fail("不正な登録から対象を解決しない"))
        private_notes = tmp_path / "notes"
        private_notes.mkdir()
        monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(private_notes))
        shared = private_notes / _warmup.config_settings.SHARED_SETTINGS_FILENAME
        saved = _main_checkout_config(tmp_path / "absent")
        if broken == "unlinked":
            saved = {"repositories": json.dumps({"github.com/ak110/dotfiles": {"path": str(tmp_path)}})}
        config.write_text("{" if broken == "local" else json.dumps(saved), encoding="utf-8")
        if broken == "shared":
            shared.write_text("{", encoding="utf-8")

        outcome = _warmup.run()

        assert outcome.failure and "永続リポジトリ登録を解決できません" in outcome.failure
        assert expected in outcome.failure

    def test_minimal_mode_skips_before_target_resolution(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(_warmup.dotfiles_mode, "is_minimal", lambda: True)
        monkeypatch.setattr(_warmup, "_targets", lambda: pytest.fail("対象を解決しない"))
        assert _warmup.run() == post_apply_outcome.PostApplyOutcome()


class TestElevated:
    """Windowsで昇格したプロセスから実行した場合。"""

    def test_elevated_run_defers_service_publication_to_next_unelevated_run(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        calls = _setup(monkeypatch, tmp_path)
        started: list[list[str]] = []

        async def startup(command):
            started.append(list(command))
            return _STARTUP_OUTCOME(True, "起動確認済み")

        monkeypatch.setattr(_warmup, "_check_startup", startup)
        monkeypatch.setattr(_warmup.windows_security, "is_elevated_above_user_processes", lambda: True)

        outcome = _warmup.run()

        assert outcome.failure is None and outcome.deferred
        assert [notice.command for notice in outcome.notices] == ["update-dotfiles"]
        assert _warmed(calls) and not started

        monkeypatch.setattr(_warmup.windows_security, "is_elevated_above_user_processes", lambda: False)
        assert _warmup.run() == post_apply_outcome.PostApplyOutcome()
        assert len(started) == 1


class TestTargets:
    @pytest.mark.parametrize("process_loop_in_shared", [False, True])
    def test_persistent_registration_works_before_and_after_shared_migration(
        self, monkeypatch, tmp_path, process_loop_in_shared
    ):
        settings = _warmup.config_settings
        read_persistent = settings.load_config_strict
        calls = _setup(monkeypatch, tmp_path)
        monkeypatch.setattr(settings, "load_config_strict", read_persistent)
        repo_id = "github.com/ak110/dotfiles"
        local: dict[str, object] = {"path": str(tmp_path)}
        shared: dict[str, object] = {"edit": "allow"}
        if process_loop_in_shared:
            shared["process_loop"] = True
        else:
            local["process_loop"] = False
        config = settings.config_file_path()
        config.parent.mkdir(parents=True, exist_ok=True)
        notes = tmp_path / "notes"
        notes.mkdir()
        monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
        shared_config = notes / settings.SHARED_SETTINGS_FILENAME
        for path, entry in ((config, local), (shared_config, shared)):
            path.write_text(json.dumps({"repositories": json.dumps({repo_id: entry})}), encoding="utf-8")

        outcome = _warmup.run()

        assert outcome.failure is None and _warmed(calls)
        assert settings.persistent_repository_registration(repo_id)["process_loop"] is process_loop_in_shared

    def test_update_marker_is_not_a_service_startup_input(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        _setup(monkeypatch, tmp_path)
        monkeypatch.setattr(_warmup.post_apply_cache, "record_path", lambda name: tmp_path / f"{name}.json")
        monkeypatch.setattr(_warmup.plugin_warmup, "cleanup_prepared", lambda _prepared, **_kwargs: None)
        monkeypatch.setattr(_warmup.windows_security, "is_elevated_above_user_processes", lambda: False)
        started: list[list[str]] = []

        async def startup(command: list[str]):
            started.append(command)
            return _STARTUP_OUTCOME(True, "起動確認済み")

        monkeypatch.setattr(_warmup, "_check_startup", startup)
        monkeypatch.setenv("DOTFILES_PRUNE_READY_FILE", str(tmp_path / "update-one"))
        monkeypatch.setenv("UPDATE_DOTFILES_BOOTSTRAP_REPORT", str(tmp_path / "bootstrap-one.json"))
        assert _warmup.run() == post_apply_outcome.PostApplyOutcome()
        assert len(started) == 1

        monkeypatch.setenv("DOTFILES_PRUNE_READY_FILE", str(tmp_path / "update-two"))
        monkeypatch.setenv("UPDATE_DOTFILES_BOOTSTRAP_REPORT", str(tmp_path / "bootstrap-two.json"))
        assert _warmup.run() == post_apply_outcome.PostApplyOutcome()
        assert len(started) == 1

        monkeypatch.setenv("AGENT_TOOLKIT_RUNTIME_DATA", str(tmp_path / "new-runtime"))
        assert _warmup.run() == post_apply_outcome.PostApplyOutcome()
        assert len(started) == 2

    def test_cached_full_update_reclaims_completed_bundle(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        _setup(monkeypatch, tmp_path)
        monkeypatch.setattr(_warmup.post_apply_cache, "matches", lambda *_args, **_kwargs: True)
        bundle = tmp_path / "bundle"
        bundle.mkdir()
        scope = bundle / "scope.json"
        scope.write_text('{"version":1,"records":{}}', encoding="utf-8")
        raw = bundle / "timeline.jsonl"
        raw.write_bytes(b"reproducible")
        runs = session_review.directory() / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        (runs / "old-completed.json").write_text(
            json.dumps(
                {
                    "run_id": "old-completed",
                    "status": "completed",
                    "targets": [],
                    "prepared": [
                        {
                            "scope_path": str(scope),
                            "disposable_bundle_files": {
                                "timeline.jsonl": hashlib.sha256(b"reproducible").hexdigest(),
                            },
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        assert _warmup.run() == post_apply_outcome.PostApplyOutcome()
        assert not raw.exists() and scope.is_file()

    def test_warms_all_existing_targets_once(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
        calls = _setup(monkeypatch, tmp_path)
        codex_script = _write_script(_codex_script(tmp_path / "codex", "1.0.0"))

        assert _warmup.run() == post_apply_outcome.PostApplyOutcome()
        warmed = _warmed(calls)
        assert sorted(warmed) == sorted(
            [
                str(
                    tmp_path
                    / "claude"
                    / "plugins"
                    / "cache"
                    / "ak110-dotfiles"
                    / "agent-toolkit"
                    / "1.0.0"
                    / "agent_toolkit"
                    / "agents_server_mcp.py"
                ),
                str(codex_script),
            ]
        )
        assert len(warmed) == len(set(warmed))
        # 同じ依存定義を持つrootは環境準備を共有するが、起動確認は両rootへ届く。
        assert len(_prepared(calls)) == 1
        assert _prepared(calls)[0] in warmed

    def test_resolves_python_once_before_warmup(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
        calls = _setup(monkeypatch, tmp_path)
        _write_script(_codex_script(tmp_path / "codex", "1.0.0"))

        assert _warmup.run() == post_apply_outcome.PostApplyOutcome()

        python_find = [call for call in calls if command_matches(call, ["uv", "python", "find"])]
        launcher_calls = [call for call in calls if "--project" in call]
        assert len(python_find) == 1
        assert launcher_calls
        assert {call[0] for call in launcher_calls} == {str(tmp_path / "python")}

    def test_missing_paths_are_excluded(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
        calls = _setup(
            monkeypatch,
            tmp_path,
            installed_plugins={"version": 2, "plugins": {_PLUGIN_ID: [{"installPath": str(tmp_path / "missing")}]}},
        )

        assert _warmup.run() == post_apply_outcome.PostApplyOutcome()
        assert not _warmed(calls)

    def test_broken_installed_plugins_json_is_excluded(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
        """`installed_plugins.json`が不正でも例外を送出せず残る対象を実行する。"""
        calls = _setup(monkeypatch, tmp_path, installed_plugins="{ broken")

        assert _warmup.run() == post_apply_outcome.PostApplyOutcome()
        assert not _warmed(calls)

    def test_absent_installed_plugins_file_is_excluded(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
        """`installed_plugins.json`が無い場合もClaude Code分だけを除外する。"""
        calls = _setup(monkeypatch, tmp_path)
        monkeypatch.setattr(_warmup, "_INSTALLED_PLUGINS_PATH", tmp_path / "absent.json")

        assert _warmup.run() == post_apply_outcome.PostApplyOutcome()
        assert not _warmed(calls)

    def test_registered_legacy_version_keeps_shared_environments_until_registration_moves(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        _setup(monkeypatch, tmp_path)
        _write_script(_codex_script(tmp_path / "codex", "1.0.0"))
        claude_cache = tmp_path / "claude" / "plugins" / "cache" / "ak110-dotfiles" / "agent-toolkit"
        legacy = claude_cache / "0.9.0"
        _write_script(legacy / "agent_toolkit" / "agents_server_mcp.py")
        (legacy / "scripts" / "launch.py.lock").unlink()
        (legacy / "pyproject.toml").write_text('[project]\nname = "agent-toolkit"\n', encoding="utf-8")
        (legacy / "uv.lock").write_text("version = 1\n", encoding="utf-8")
        legacy_environment = plugin_environment.legacy_project_environment(
            legacy, os.environ, python_executable=tmp_path / "python"
        )
        (legacy_environment / "bin").mkdir(parents=True)
        (legacy_environment / ".agent-toolkit-sources.json").write_text(json.dumps({str(legacy): "0.9.0"}), encoding="utf-8")

        def register(root: pathlib.Path) -> None:
            (tmp_path / "installed_plugins.json").write_text(
                json.dumps({"version": 2, "plugins": {_PLUGIN_ID: [{"installPath": str(root)}]}}), encoding="utf-8"
            )

        register(legacy)
        assert _warmup.run().failure is None
        assert legacy_environment.is_dir()

        register(claude_cache / "1.0.0")
        assert _warmup.run().failure is None
        assert not legacy_environment.exists()


class TestCodexResolution:
    """Codexプラグインキャッシュの版解決。"""

    def test_uses_enabled_version_from_cli(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
        calls = _setup(
            monkeypatch,
            tmp_path,
            codex_entries=({"pluginId": _PLUGIN_ID, "version": "0.9.0", "enabled": True},),
        )
        old_script = _write_script(_codex_script(tmp_path / "codex", "0.9.0"))
        current_script = _write_script(_codex_script(tmp_path / "codex", "1.0.0"))

        assert _warmup.run() == post_apply_outcome.PostApplyOutcome()
        warmed = _warmed(calls)
        assert str(old_script) in warmed
        assert str(current_script) not in warmed

    def test_disabled_version_is_excluded(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
        """`enabled`が偽の版はCodexから参照されないため対象にしない。"""
        calls = _setup(
            monkeypatch,
            tmp_path,
            codex_entries=({"pluginId": _PLUGIN_ID, "version": "1.0.0", "enabled": False},),
        )
        codex_script = _write_script(_codex_script(tmp_path / "codex", "1.0.0"))

        assert _warmup.run() == post_apply_outcome.PostApplyOutcome()
        assert str(codex_script) not in _warmed(calls)

    def test_custom_codex_home_does_not_publish_to_normal_service(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        calls = _setup(monkeypatch, tmp_path)
        custom_home = tmp_path / "custom-codex"
        monkeypatch.setenv("CODEX_HOME", str(custom_home))
        script = _write_script(_codex_script(custom_home, "1.0.0"))

        assert _warmup.run() == post_apply_outcome.PostApplyOutcome()
        assert str(script) not in _warmed(calls)

    def test_missing_codex_cli_excludes_codex_target(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
        """codex CLI不在ではCodex分だけを除外して継続する。"""
        calls = _setup(monkeypatch, tmp_path)
        monkeypatch.setattr(
            _common,
            "resolve_executable",
            lambda name, **_kwargs: None if name == "codex" else pathlib.Path(name),
        )
        codex_script = _write_script(_codex_script(tmp_path / "codex", "1.0.0"))

        assert _warmup.run() == post_apply_outcome.PostApplyOutcome()
        assert str(codex_script) not in _warmed(calls)
        assert len(_warmed(calls)) == 1

    def test_failed_codex_list_excludes_codex_target(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
        """一覧取得の失敗ではCodex分だけを除外して継続する。"""
        calls = _setup(monkeypatch, tmp_path, codex_returncode=1)
        codex_script = _write_script(_codex_script(tmp_path / "codex", "1.0.0"))

        assert _warmup.run() == post_apply_outcome.PostApplyOutcome()
        assert str(codex_script) not in _warmed(calls)

    def test_missing_entry_excludes_codex_target(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
        """該当プラグインのエントリが無い場合もCodex分だけを除外する。"""
        calls = _setup(
            monkeypatch,
            tmp_path,
            codex_entries=({"pluginId": "other@other", "version": "1.0.0", "enabled": True},),
        )
        codex_script = _write_script(_codex_script(tmp_path / "codex", "1.0.0"))

        assert _warmup.run() == post_apply_outcome.PostApplyOutcome()
        assert str(codex_script) not in _warmed(calls)


class TestFailureHandling:
    def test_dependency_download_recovers_without_repeating_warmup(self, monkeypatch, tmp_path, caplog):
        calls = _setup(monkeypatch, tmp_path)
        real_run = _common.run_subprocess
        downloads: list[float] = []

        def run(command, **kwargs):
            if "--prepare" in command:
                downloads.append(kwargs["timeout"])
                if len(downloads) == 1:
                    return subprocess.CompletedProcess(
                        command,
                        2,
                        "",
                        "Using CPython 3.15.2 interpreter\n"
                        "error: Request failed after 3 retries\n"
                        "  cause: Failed to fetch: http://127.0.0.1:1/simple/pkg/\n"
                        "  cause: Connection refused (os error 111)\n",
                    )
            return real_run(command, **kwargs)

        monkeypatch.setattr(_common, "run_subprocess", run)
        monkeypatch.setattr("time.sleep", lambda _seconds: None)
        assert _warmup.run().failure is None
        assert len(downloads) == 2
        assert 0 < downloads[1] < downloads[0] <= 660
        assert len([command for command in calls if command_matches(command, ["uv", "python", "find"])]) == 1
        assert len(_warmed(calls)) == 1
        assert "通信を再試行する（1/2回" in caplog.text

    def test_continues_after_nonzero_exit(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
        calls = _setup(monkeypatch, tmp_path, warmup_returncode=1)
        _write_script(_codex_script(tmp_path / "codex", "1.0.0"))

        outcome = _warmup.run()
        assert outcome.failure and "--prepare" in outcome.failure
        assert len(_prepared(calls)) == 1

    def test_continues_after_execution_error(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
        """実行自体の失敗（タイムアウト等でNone）でも残る対象を実行する。"""
        calls = _setup(monkeypatch, tmp_path, warmup_returncode=None)
        _write_script(_codex_script(tmp_path / "codex", "1.0.0"))

        outcome = _warmup.run()
        assert outcome.failure and "--prepare" in outcome.failure
        assert len(_prepared(calls)) == 1

    def test_prepared_server_startup_failure_is_reported(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
        """依存準備の成功と起動失敗を区別し、残る対象を確認した後で失敗を返す。"""
        _setup(monkeypatch, tmp_path)
        observed = []

        async def fail_startup(command: list[str]):
            observed.append(command)
            return _STARTUP_OUTCOME(False, "起動確認に失敗")

        monkeypatch.setattr(_warmup, "_check_startup", fail_startup)
        outcome = _warmup.run()
        assert outcome.failure and "起動確認に失敗" in outcome.failure
        assert outcome.next_action == post_apply_outcome.CHECK_UPDATE_LOG
        assert len(observed) == 1
        assert "--check-dependencies" not in observed[0]
        assert "--prepare" not in observed[0]


class TestCoverage:
    def test_worktree_script_is_target(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
        calls = _setup(monkeypatch, tmp_path)
        repository = tmp_path / "dotfiles"
        _write_script(repository / "agent-toolkit" / "agent_toolkit" / "agents_server_mcp.py")
        monkeypatch.setattr(_common, "find_dotfiles_root", lambda: repository)
        monkeypatch.setattr(_warmup.config_settings, "load_config_strict", lambda: _main_checkout_config(repository))

        _warmup.run()

        assert str(repository / "agent-toolkit" / "agent_toolkit" / "agents_server_mcp.py") in _warmed(calls)


class TestStartupOrder:
    @pytest.mark.asyncio
    async def test_isolated_checks_run_together_after_shared_publication(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        commands = []
        for name, version in (("checkout", "1.0.0"), ("claude", "2.0.0"), ("codex", "1.0.0")):
            root = tmp_path / name / "agent-toolkit"
            (root / "agent_toolkit" / "_agents_server").mkdir(parents=True)
            (root / "agent_toolkit" / "_agents_server" / "service.py").touch()
            (root / ".claude-plugin").mkdir()
            (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": version}), encoding="utf-8")
            commands.append(
                ["python", "launch.py", "--project", str(root), str(root / "agent_toolkit" / "agents_server_mcp.py")]
            )

        async def dependency(command, **_kwargs):
            return _warmup.plugin_warmup.CommandOutcome(list(command), subprocess.CompletedProcess(command, 0, "", ""), 0.0)

        events: list[tuple[str, str, bool, bool]] = []
        isolated = asyncio.Barrier(2)

        async def startup(command, *, publish_shared=True, permit_alias=False):
            name = pathlib.Path(command[3]).parent.name
            events.append(("start", name, publish_shared, permit_alias))
            if not publish_shared:
                # 1件ずつ確認すると、もう一方が開始しないため時間切れになる。  # pyfltr: allow-comment
                async with asyncio.timeout(5):
                    await isolated.wait()
            events.append(("end", name, publish_shared, permit_alias))
            return _STARTUP_OUTCOME(True, f"{name}を確認")

        monkeypatch.setattr(_warmup.plugin_warmup, "check_command", dependency)
        monkeypatch.setattr(_warmup, "_check_startup", startup)

        outcomes = await _warmup._check_targets(commands)  # noqa: SLF001

        assert [outcome[1].message for outcome in outcomes if isinstance(outcome, tuple) and outcome[1]] == [
            "checkoutを確認",
            "claudeを確認",
            "codexを確認",
        ]
        assert events[:2] == [("start", "claude", True, False), ("end", "claude", True, False)]
        assert sorted(events[2:4]) == [("start", "checkout", False, True), ("start", "codex", False, True)]

    def test_antigravity_distribution_is_not_published_as_the_shared_service(self, tmp_path: pathlib.Path) -> None:
        """2026-12-22、導入済みのClaude Code向けより新しいAntigravity向けの配布物が受付先になった。  pyfltr: allow-comment"""
        commands = []
        for name, version in (("cache", "2.389.0.16574"), ("agent-toolkit-agy", "2.390.0"), ("agent-toolkit", "2.390.0")):
            root = tmp_path / name
            (root / "agent_toolkit" / "_agents_server").mkdir(parents=True)
            (root / "agent_toolkit" / "_agents_server" / "service.py").touch()
            (root / ".claude-plugin").mkdir()
            (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": version}), encoding="utf-8")
            commands.append(["python", "launch.py", "--project", str(root)])

        assert _warmup._shared_target(commands) == tmp_path / "agent-toolkit"  # noqa: SLF001
