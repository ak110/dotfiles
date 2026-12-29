import dataclasses
import inspect
import re
from pathlib import Path

import pytest

from pytools import post_apply
from pytools._internal import apply_dotfiles_plugins, post_apply_outcome
from pytools._internal.post_apply_test_helpers import _isolate_default_steps, _make_broken_step, _make_plugin_step, _make_step
from pytools._internal.post_apply_test_helpers import _isolate_sync_report as _isolate_sync_report
from pytools._internal.post_apply_test_helpers import _isolate_update_log as _isolate_update_log


class TestDefaultSteps:
    _EXPECTED_PREDECESSORS: dict[str, set[str]] = {
        "mise セットアップ": {"npm/pnpm サプライチェーン対策", "bin PATH 登録 (Windows)"},
        "mise 管理ツールと重複する導入物の削除": {"mise セットアップ", "bin PATH 登録 (Windows)"},
        "dotfiles のコミット・プッシュ検査フック": {"mise 管理ツールの更新"},
        "pnpm サプライチェーン対策": {"mise セットアップ", "mise 管理ツールと重複する導入物の削除"},
        "Codex CLI の導入": {"mise セットアップ"},
        "Codexプラグインスナップショットの生成": {"Codex CLI の導入"},
        "Codex の共有デーモンの再起動": {"Codex CLI の更新", "Codexプラグインのインストール"},
        "Codex 古いセッションの削除": {"Codex の共有デーモンの再起動"},
        "Claude Code CLI の導入": {"mise セットアップ"},
        "OpenCode CLI の導入": {"mise セットアップ", "Codex CLI の導入", "Claude Code CLI の導入"},
        "OpenCode toolkit の同期": {"OpenCode CLI の導入", "Codexプラグインスナップショットの生成"},
        "Antigravityプラグインの生成と登録": {"Antigravity CLI の導入", "Codexプラグインスナップショットの生成", "Gemini 設定"},
        "Antigravity Web品質ガイド": {"Antigravity CLI の導入", "mise セットアップ", "npm/pnpm サプライチェーン対策"},
        "Codexプラグインのインストール": {
            "Codexプラグインスナップショットの生成",
            "Codex リンクの同期",
            "旧配布物の削除",
        },
        "Claude Codeプラグインのインストール": {"Claude Code CLI の導入", "Codexプラグインスナップショットの生成"},
        "Claude Codeプラグインキャッシュの旧バージョン削除": {"Claude Codeプラグインのインストール"},
        "agents_serverのuv環境ウォームアップ": {
            "Antigravityプラグインの生成と登録",
            "Claude Codeプラグインのインストール",
            "Codexプラグインのインストール",
            "agent-toolkit 状態ディレクトリのACL修復 (Windows)",
        },
        "Claude 設定": {"Claude Codeプラグインのインストール"},
        "claude-statusline バイナリの取得": {"Codex CLI の導入"},
        "libarchive (Windows)": {"mise セットアップ", "mise 管理ツールと重複する導入物の削除"},
        "agents_server 旧世代の片付け": {"agents_serverのuv環境ウォームアップ"},
        "atk config の資格情報の難読化": {"agents_server 旧世代の片付け"},
        "atk serve の導入設定": {"Claude Codeプラグインのインストール", "agents_serverのuv環境ウォームアップ"},
        "一時ファイルの経過削除タイマー セットアップ (Linux)": {"atk serve の導入設定"},
        "個人の規範とスキルの接続": {"dotfilesプラグインの反映"},
        "Codex CLI の更新": {"dotfilesプラグインの反映"},
        "Claude Code CLI の更新": {"dotfilesプラグインの反映"},
        "Antigravity CLI の更新": {"dotfilesプラグインの反映"},
        "Herdr CLI の更新": {"dotfilesプラグインの反映"},
        "mise 管理ツールの更新": {"dotfilesプラグインの反映", "Codex CLI の更新"},
    }
    _UPDATE_STEPS = (
        "Codex CLI の更新",
        "Claude Code CLI の更新",
        "Antigravity CLI の更新",
        "Herdr CLI の更新",
        "mise 管理ツールの更新",
    )
    _WINDOWS_STEPS = {
        "bin PATH 登録 (Windows)",
        "MSYS 環境変数 (Windows)",
        "user.env 環境変数 (Windows)",
        "agent-toolkit 状態ディレクトリのACL修復 (Windows)",
        "libarchive (Windows)",
        "Windowsレジストリ設定",
        "SendTo ショートカット (Windows)",
        "メディアリモコン自動起動 (Windows/media_remote)",
        "Antigravity CLI の更新",
        "Git の更新 (Windows)",
        "DesktopCommanderBridge・McpAuthProxy (Windows/desktop_commander_mcp)",
        "ユーザー PATH 整理 (Windows)",
    }
    _LINUX_STEPS = {
        "Git のバージョンの確認 (Linux)",
        "tmux プラグインの導入 (Linux)",
        "一時ファイルの経過削除タイマー セットアップ (Linux)",
    }

    # test-copy-contract: 実schedulerの依存先解決を通し、一意な工程名と循環の無い通常工程表を保証する。
    def test_step_names_are_unique_and_declarations_resolve(self) -> None:
        steps = post_apply.DEFAULT_STEPS  # noqa: SLF001
        names = [step.name for step in steps]
        assert len(names) == len(set(names))
        post_apply._resolve_predecessors(steps)  # noqa: SLF001

    def test_predecessor_declarations(self) -> None:
        declared = {step.name: set(step.after) for step in post_apply.DEFAULT_STEPS if step.after}  # noqa: SLF001
        assert declared == self._EXPECTED_PREDECESSORS

    def test_failed_snapshot_preserves_installed_plugins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[str] = []
        snapshot = "Codexプラグインスナップショットの生成"
        _isolate_default_steps(
            monkeypatch,
            {
                snapshot: _make_broken_step("snapshot", calls),
                "OpenCode toolkit の同期": _make_step("opencode", calls),
                "Antigravityプラグインの生成と登録": _make_step("agy", calls),
            },
        )
        results, _ = post_apply.run(post_apply.DEFAULT_STEPS)
        assert [result.name for result in results if not result.ok] == [snapshot]
        assert calls == ["snapshot"]

    # test-copy-contract: schedulerが全先行工程へ展開する宣言を保ち、PATH整理を他工程のPATH追加後へ限定する。
    def test_user_path_cleanup_follows_all_other_steps(self) -> None:
        steps = post_apply.DEFAULT_STEPS  # noqa: SLF001
        assert steps[-1].name == "ユーザー PATH 整理 (Windows)"
        assert [step.name for step in steps if step.after_all_preceding] == [
            "dotfilesプラグインの反映",
            "Git の更新 (Windows)",
            "DesktopCommanderBridge・McpAuthProxy (Windows/desktop_commander_mcp)",
            "ユーザー PATH 整理 (Windows)",
        ]

    @pytest.mark.parametrize("platform", ["linux", "win32"])
    def test_dotfiles_plugins_follow_main_steps_and_precede_path_cleanup(
        self,
        monkeypatch: pytest.MonkeyPatch,
        platform: str,
    ) -> None:
        registered = post_apply.DEFAULT_STEPS
        plugin_steps = [step for step in registered if step.run is apply_dotfiles_plugins.run]
        assert len(plugin_steps) == 1
        plugin = plugin_steps[0]
        assert plugin.name == "dotfilesプラグインの反映"
        assert not plugin.platforms
        plugin_index = registered.index(plugin)
        expected_before = {step.name for step in registered[:plugin_index] if not step.platforms or platform in step.platforms}
        calls: list[str] = []

        def apply_plugins() -> post_apply_outcome.PostApplyOutcome:
            assert set(calls) == expected_before
            calls.append(plugin.name)
            return post_apply_outcome.PostApplyOutcome(changed=True)

        monkeypatch.setattr(post_apply, "sys", type("_Platform", (), {"platform": platform}))
        monkeypatch.setattr(post_apply, "_home_is_substituted", lambda: False)
        monkeypatch.setenv("DOTFILES_PRUNE_OUTSIDE_UV", "1")
        monkeypatch.setattr(
            post_apply,
            "DEFAULT_STEPS",
            [
                dataclasses.replace(
                    step,
                    run=apply_plugins if step is plugin else _make_step(step.name, calls),
                )
                for step in registered
            ],
        )

        results, _ = post_apply.run()

        assert all(result.ok for result in results)
        assert calls.count(plugin.name) == 1
        restart, prune = "Codex の共有デーモンの再起動", "Codex 古いセッションの削除"
        after = calls[calls.index(plugin.name) + 1 :]
        assert after.index("Codex CLI の更新") < after.index(restart) < after.index(prune)
        after.remove(restart)
        after.remove(prune)
        after.remove("dotfiles のコミット・プッシュ検査フック")
        after.remove("個人の規範とスキルの接続")
        windows_only = [
            "Git の更新 (Windows)",
            "DesktopCommanderBridge・McpAuthProxy (Windows/desktop_commander_mcp)",
            "ユーザー PATH 整理 (Windows)",
        ]
        updates = [step for step in self._UPDATE_STEPS if platform == "win32" or step not in self._WINDOWS_STEPS]
        assert set(after[: len(updates)]) == set(updates)
        assert after.index("Codex CLI の更新") < after.index("mise 管理ツールの更新")
        assert after[len(updates) :] == (windows_only if platform == "win32" else [])

    def test_platform_declarations(self) -> None:
        steps = post_apply.DEFAULT_STEPS  # noqa: SLF001
        assert {step.name for step in steps if step.platforms == ("win32",)} == self._WINDOWS_STEPS
        assert {step.name for step in steps if step.platforms == ("linux",)} == self._LINUX_STEPS
        assert not [step.name for step in steps if step.platforms not in ((), ("win32",), ("linux",))]


class TestPluginRecommendations:
    def test_prints_single_recommendation_without_continuation(
        self,
        capsys: pytest.CaptureFixture[str],
    ):
        fake_recommendations = ["claude plugin install a --scope=user"]
        steps: list[tuple[str, post_apply.Callable[[], post_apply_outcome.PostApplyOutcome]]] = [
            ("plugins", _make_plugin_step(fake_recommendations)),
        ]
        with pytest.raises(SystemExit):
            post_apply.main(runner=lambda: post_apply.run(steps=steps))
        stdout_lines = capsys.readouterr().out.splitlines()
        assert any("推奨プラグイン設定" in line for line in stdout_lines)
        assert "claude plugin install a --scope=user" in stdout_lines
        assert not any(line.startswith(" ") for line in stdout_lines if "claude plugin" in line)
        assert not any("&&" in line for line in stdout_lines)

    def test_prints_multiple_recommendations_bash(
        self,
        caplog: pytest.LogCaptureFixture,
        capsys: pytest.CaptureFixture[str],
    ):
        fake_recommendations = [
            "claude plugin install a --scope=user",
            "claude plugin install b --scope=user",
            "claude plugin disable c --scope=user",
        ]
        with caplog.at_level("INFO", logger=post_apply.logger.name):
            post_apply._print_plugin_recommendations(fake_recommendations, windows=False)
        stdout_lines = capsys.readouterr().out.splitlines()
        assert any("推奨プラグイン設定" in record.message for record in caplog.records)
        assert "claude plugin install a --scope=user && \\" in stdout_lines
        assert "claude plugin install b --scope=user && \\" in stdout_lines
        assert "claude plugin disable c --scope=user" in stdout_lines
        assert not any(line.startswith(" ") for line in stdout_lines if "claude plugin" in line)

    def test_prints_multiple_recommendations_windows(
        self,
        capsys: pytest.CaptureFixture[str],
    ):
        fake_recommendations = [
            "claude plugin install a --scope=user",
            "claude plugin disable b --scope=user",
        ]
        post_apply._print_plugin_recommendations(fake_recommendations, windows=True)
        stdout_lines = capsys.readouterr().out.splitlines()
        assert "claude plugin install a --scope=user && ^" in stdout_lines
        assert "claude plugin disable b --scope=user" in stdout_lines

        assert not any(line.startswith(" ") for line in stdout_lines if "claude plugin" in line)

    def test_no_output_when_no_recommendations(
        self,
        caplog: pytest.LogCaptureFixture,
        capsys: pytest.CaptureFixture[str],
    ):
        steps: list[tuple[str, post_apply.Callable[[], post_apply_outcome.PostApplyOutcome]]] = [
            ("ok", _make_step("ok", [], changed=False)),
        ]
        with caplog.at_level("INFO", logger=post_apply.logger.name), pytest.raises(SystemExit):
            post_apply.main(runner=lambda: post_apply.run(steps=steps))
        messages = [record.getMessage() for record in caplog.records]
        assert not any("推奨プラグイン設定" in m for m in messages)
        stdout_lines = capsys.readouterr().out.splitlines()
        assert not any("claude plugin" in line for line in stdout_lines)


def test_platform_steps_have_no_module_os_guard() -> None:
    guards = re.compile(r"\bsys\.platform\b|\bos\.name\b|\bplatform\.system\(")
    offenders = []
    for step in post_apply.DEFAULT_STEPS:
        if not step.platforms:
            continue
        module = inspect.getmodule(step.run)
        assert module is not None
        if module is post_apply:
            continue
        source = Path(inspect.getfile(module)).read_text(encoding="utf-8")
        if guards.search(source):
            offenders.append(module.__name__)
    assert not offenders


@pytest.mark.windows
def test_optional_launcher_failure_keeps_codex_snapshot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    warning = post_apply_outcome.PostApplyNotice("CI成果物を取得できない。ランチャーは既存のuv経路で起動する。")
    previous = post_apply_outcome.PostApplyOutcome(notices=(warning,))
    calls: list[tuple[Path, str | None]] = []

    def sync_install(root: Path, *, published_head: str | None = None) -> post_apply.codex_plugin_manifests.InstallSync:
        calls.append((root, published_head))
        return post_apply.codex_plugin_manifests.InstallSync(changed=True, held_commits=0)

    monkeypatch.delenv(post_apply.codex_plugin_manifests.PUBLISHED_HEAD_ENV, raising=False)
    monkeypatch.setattr(post_apply.setup_atk_launcher, "setup_atk_launcher", lambda _: previous)
    monkeypatch.setattr(post_apply.codex_plugin_manifests, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(post_apply.codex_plugin_manifests, "sync_install", sync_install)

    assert post_apply._sync_codex_plugin_manifests() == post_apply_outcome.PostApplyOutcome(changed=True, notices=(warning,))
    assert calls == [(tmp_path, None)]


def test_codex_snapshot_receives_published_head_from_update(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[str | None] = []

    def sync_install(_root: Path, *, published_head: str | None = None) -> post_apply.codex_plugin_manifests.InstallSync:
        calls.append(published_head)
        return post_apply.codex_plugin_manifests.InstallSync(changed=True, held_commits=0)

    monkeypatch.setenv(post_apply.codex_plugin_manifests.PUBLISHED_HEAD_ENV, "a" * 40)
    monkeypatch.setattr(post_apply.setup_atk_launcher, "setup_atk_launcher", lambda _: post_apply_outcome.PostApplyOutcome())
    monkeypatch.setattr(post_apply.codex_plugin_manifests, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(post_apply.codex_plugin_manifests, "sync_install", sync_install)

    assert post_apply._sync_codex_plugin_manifests().changed
    assert calls == ["a" * 40]


def test_held_codex_snapshot_reports_unpushed_commits(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(post_apply.setup_atk_launcher, "setup_atk_launcher", lambda _: post_apply_outcome.PostApplyOutcome())
    monkeypatch.setattr(post_apply.codex_plugin_manifests, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(
        post_apply.codex_plugin_manifests,
        "sync_install",
        lambda _root, **_kwargs: post_apply.codex_plugin_manifests.InstallSync(changed=False, held_commits=3),
    )

    outcome = post_apply._sync_codex_plugin_manifests()

    assert outcome.failure is None
    assert len(outcome.notices) == 1
    assert outcome.notices[0].warning
    assert "未プッシュのコミットが3件" in outcome.notices[0].message
    assert "プッシュするか上流へ合わせて" in outcome.notices[0].message


def test_codex_snapshot_reports_uncommitted_changes_left_out(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(post_apply.setup_atk_launcher, "setup_atk_launcher", lambda _: post_apply_outcome.PostApplyOutcome())
    monkeypatch.setattr(post_apply.codex_plugin_manifests, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(
        post_apply.codex_plugin_manifests,
        "sync_install",
        lambda _root, **_kwargs: post_apply.codex_plugin_manifests.InstallSync(
            changed=True, held_commits=0, uncommitted_files=2
        ),
    )

    outcome = post_apply._sync_codex_plugin_manifests()

    assert outcome.failure is None
    assert [notice.message for notice in outcome.notices if notice.warning and "未コミットの変更2件" in notice.message]


def test_kept_codex_snapshot_reports_reason(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(post_apply.setup_atk_launcher, "setup_atk_launcher", lambda _: post_apply_outcome.PostApplyOutcome())
    monkeypatch.setattr(post_apply.codex_plugin_manifests, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(
        post_apply.codex_plugin_manifests,
        "sync_install",
        lambda _root, **_kwargs: post_apply.codex_plugin_manifests.InstallSync(
            changed=False, held_commits=0, kept_reason="公開中の配布物の元コミット（b）が公開OID（a）より新しい"
        ),
    )

    outcome = post_apply._sync_codex_plugin_manifests()

    assert outcome.failure is None
    assert not outcome.changed
    assert len(outcome.notices) == 1
    assert not outcome.notices[0].warning
    assert "公開OID（a）より新しいため、ローカル導入用の配布物を作り直さず" in outcome.notices[0].message
