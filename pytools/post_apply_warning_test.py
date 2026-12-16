"""完了時の警告を、実際の導入やサービス操作をせずに画面と同期記録で確かめる。"""

import contextlib
import json
import logging
import subprocess
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from pytools import post_apply
from pytools._internal import (
    claude_common,
    claude_marketplace,
    common,
    install_claude_plugins,
    setup_atk_serve,
    setup_claude_cli,
    setup_cli_common,
    setup_codex_cli,
    setup_media_remote,
    setup_mise_tools,
    setup_sendto_shortcuts,
    setup_statusline_binary,
)
from pytools._internal.post_apply_outcome import PostApplyOutcome
from pytools._internal.post_apply_test_helpers import _isolate_sync_report as _isolate_sync_report
from pytools._internal.post_apply_test_helpers import _isolate_update_log as _isolate_update_log

_PREFIX = "警告が出た工程: "


def _summary(names: str) -> str:
    return f"{_PREFIX}{names}。各工程の警告にある原因を解消し、`update-dotfiles`を再実行する"


@pytest.mark.parametrize("fail", [False, True])
def test_warning_steps_in_order_once(fail: bool, sync_report_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def updated() -> PostApplyOutcome:
        logging.getLogger(__name__).warning("再取得に失敗")
        logging.getLogger(__name__).warning("再取得に失敗")
        return PostApplyOutcome(changed=True)

    def skipped() -> PostApplyOutcome:
        logging.getLogger(__name__).error("配置できない")
        return PostApplyOutcome()

    def last() -> PostApplyOutcome:
        if fail:
            return PostApplyOutcome(failure="異常", next_action="設定を直す")
        logging.getLogger(__name__).info("変更なし")
        return PostApplyOutcome()

    with pytest.raises(SystemExit) as exit_info:
        post_apply.main(runner=lambda: post_apply.run(steps=[("更新工程", updated), ("保留工程", skipped), ("他の工程", last)]))
    assert exit_info.value.code == int(fail)
    report = json.loads(sync_report_path.read_text(encoding="utf-8"))["post_apply"]
    assert (report["updated"], report["skipped"], report["failed"]) == (1, 2 - int(fail), int(fail))
    expected = _summary("更新工程、保留工程")
    assert report["notices"] == [expected]
    lines = capsys.readouterr().err.splitlines()
    assert lines[-1].endswith(expected)
    assert sum(_PREFIX in line for line in lines) == 1


def test_no_summary_for_quiet_steps(sync_report_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        post_apply.main(runner=lambda: post_apply.run(steps=[("通常", PostApplyOutcome)]))
    assert exit_info.value.code == 0
    assert _PREFIX not in capsys.readouterr().err
    assert json.loads(sync_report_path.read_text(encoding="utf-8"))["post_apply"]["notices"] == []


@pytest.mark.parametrize("failure", ["build", "release", "download", "write"])
def test_statusline_preserves_specific_notice(
    failure: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sync_report_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = setup_statusline_binary
    monkeypatch.delenv("DOTFILES_STATUSLINE_DOWNLOAD_URL", raising=False)
    monkeypatch.setattr(mod, "_INSTALL_DIR", tmp_path)
    monkeypatch.setattr(mod, "_INSTALL_PATH", tmp_path / "binary")
    monkeypatch.setattr(mod, "_MARKER_PATH", tmp_path / "marker")
    monkeypatch.setattr(mod, "_find_development_tree", lambda: (tmp_path, tmp_path / "mise") if failure == "build" else None)

    def build(*_args: object) -> bool:
        raise RuntimeError("ビルド失敗")

    def release(*, from_master: bool):
        assert not from_master
        if failure == "release":
            raise ValueError("版不明")
        return mod._Release("1.0", "https://example.invalid/release", follows_master=True)  # noqa: SLF001

    monkeypatch.setattr(mod, "_install_development_binary", build)
    monkeypatch.setattr(mod, "_find_release", release)
    monkeypatch.setattr(common, "atomic_write_bytes", lambda *_args, **_kwargs: False)
    code = 400 if failure == "download" else 200
    with (
        httpx.Client(transport=httpx.MockTransport(lambda _request: httpx.Response(code))) as client,
        pytest.raises(SystemExit) as exit_info,
    ):
        post_apply.main(runner=lambda: post_apply.run(steps=[("バイナリ取得", lambda: mod.run(client=client))]))
    assert exit_info.value.code == 0
    err = capsys.readouterr().err
    expected = _summary("バイナリ取得")
    specific, summary = json.loads(sync_report_path.read_text(encoding="utf-8"))["post_apply"]["notices"]
    assert "既存のバイナリを使っている" in specific
    assert summary == expected
    assert err.count(specific) == err.count(expected) == 1


@pytest.mark.parametrize(
    ("operation", "diagnostic"),
    [
        ("register", "登録に失敗"),
        ("repair", "修復に失敗"),
        ("refresh", "refresh に失敗"),
        ("list", "一覧の取得に失敗"),
        ("uv", "uv CLI 未検出"),
        ("manifest", "marketplace.json の読み込みに失敗"),
        ("uninstall", "アンインストールに失敗"),
        ("install", "install に失敗"),
        ("update", "update に失敗"),
        ("node", "出力 JSON を解析できず"),
    ],
)
def test_tool_failures_reach_summary(
    operation: str, diagnostic: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plugins = install_claude_plugins
    monkeypatch.setattr(claude_common, "run_claude", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(claude_common, "resolve_claude", lambda: tmp_path / "claude")
    monkeypatch.setattr(claude_common, "INSTALLED_PLUGINS_PATH", tmp_path / "plugins.json")
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: tmp_path)
    monkeypatch.setattr(common, "resolve_executable", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(plugins.codex_plugin_manifests, "local_marketplace", lambda root: root)
    monkeypatch.setattr(plugins.claude_plugin_references, "cache_lock", lambda _path: contextlib.nullcontext())
    monkeypatch.setattr(plugins, "_is_installed", lambda *_args: True)
    monkeypatch.setattr(claude_marketplace, "_check_marketplace_from_file", lambda: None)
    monkeypatch.setattr(claude_marketplace, "_rewrite_known_marketplaces_entry", lambda _path: False)
    monkeypatch.setattr(claude_marketplace, "_rewrite_settings_extra_known_entry", lambda _path: False)
    if operation == "list":
        monkeypatch.setattr(plugins, "_prerequisites_ok", lambda: True)
        monkeypatch.setattr(plugins, "_remove_unused_plugins", lambda _listing: False)
        monkeypatch.setattr(plugins, "_read_target_info", lambda _root: ({"test": "1"}, set()))
        monkeypatch.setattr(plugins, "_read_installed_plugins_from_file", lambda: None)
        monkeypatch.setattr(claude_marketplace, "ensure_marketplace", lambda: True)
        monkeypatch.setattr(plugins.claude_plugin_settings, "restore_disabled_plugins", lambda _ids: None)
    monkeypatch.setattr(
        setup_mise_tools.setup_mise_common, "run_mise", lambda *_args: subprocess.CompletedProcess([], 0, stdout="invalid")
    )
    operations: dict[str, Callable[[], object]] = {
        "register": claude_marketplace.ensure_marketplace,
        "repair": claude_marketplace.repair_marketplace,
        "refresh": claude_marketplace.refresh_marketplace,
        "list": lambda: plugins._install_plugins({}, None),  # noqa: SLF001
        "uv": plugins._prerequisites_ok,  # noqa: SLF001
        "manifest": lambda: plugins._read_target_info(tmp_path),  # noqa: SLF001
        "uninstall": lambda: plugins._uninstall_deprecated("test", []),  # noqa: SLF001
        "install": lambda: plugins._install_plugin("test"),  # noqa: SLF001
        "update": lambda: plugins._update_plugin("test"),  # noqa: SLF001
        "node": lambda: setup_mise_tools.ensure_global_node(tmp_path / "mise"),
    }

    def step() -> PostApplyOutcome:
        operations[operation]()
        return PostApplyOutcome()

    with pytest.raises(SystemExit) as exit_info:
        post_apply.main(runner=lambda: post_apply.run(steps=[(operation, step)]))
    assert exit_info.value.code == 0
    err = capsys.readouterr().err
    assert diagnostic in err
    assert err.count(_summary(operation)) == 1


@pytest.mark.parametrize(
    "step", [setup_claude_cli.run, setup_codex_cli.run, setup_sendto_shortcuts.run, setup_media_remote.run, setup_atk_serve.run]
)
def test_unavailable_target_is_summarized(
    step: Callable[[], PostApplyOutcome], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    process = setup_cli_common.CliProcess(123, setup_cli_common.Evidence.STARTED, "busy")
    monkeypatch.setattr(setup_cli_common, "find_windows_cli_processes", lambda *_args, **_kwargs: [process])
    monkeypatch.setattr(setup_sendto_shortcuts, "_sendto_dir", lambda: tmp_path)
    monkeypatch.setattr(setup_media_remote, "_startup_dir", lambda: tmp_path)
    monkeypatch.setattr(setup_media_remote.host_roles, "has_role", lambda _role: True)
    monkeypatch.setattr(setup_media_remote, "_find_media_remote_exe", lambda: None)
    monkeypatch.setattr(setup_atk_serve.host_roles, "is_linux_server", lambda: True)
    monkeypatch.setattr(common, "resolve_uv_path", lambda: None)
    with pytest.raises(SystemExit) as exit_info:
        post_apply.main(runner=lambda: post_apply.run(steps=[("導入", step)]))
    assert exit_info.value.code == 0
    assert capsys.readouterr().err.count(_summary("導入")) == 1


def test_in_process_cleanup_warning(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def cleanup() -> PostApplyOutcome:
        logging.getLogger(__name__).warning("確認できないため保持")
        return PostApplyOutcome()

    monkeypatch.setattr(post_apply, "DEFAULT_STEPS", [])
    monkeypatch.setattr(post_apply, "_home_is_substituted", lambda: False)
    monkeypatch.setattr(post_apply.prune_installation, "run", cleanup)
    monkeypatch.delenv("DOTFILES_PRUNE_OUTSIDE_UV", raising=False)
    with pytest.raises(SystemExit) as exit_info:
        post_apply.main(runner=post_apply.run)
    assert exit_info.value.code == 0
    assert capsys.readouterr().err.count(_summary("不要ツールとキャッシュの削除")) == 1
