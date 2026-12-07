# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。
"""install_codex_pluginsのdaemonの試験。"""

# pylint: disable=protected-access

import shutil
from pathlib import Path
from typing import Any

import pytest

from pytools import post_apply
from pytools._internal import (
    codex_hook_trust,
    codex_processes,
    install_codex_plugins,
)
from pytools._internal.install_codex_plugins_test_helpers import (
    _SESSION,
    _hook_entry,
    _installed_state,
    _local_marketplace,
    _recording_success,
    _set_json_responses,
)
from pytools._internal.install_codex_plugins_test_helpers import _empty_unused_plugins as _empty_unused_plugins
from pytools._internal.install_codex_plugins_test_helpers import plugin_env_fixture as plugin_env_fixture
from pytools._internal.post_apply_test_helpers import _isolate_sync_report as _isolate_sync_report
from pytools._internal.post_apply_test_helpers import _isolate_update_log as _isolate_update_log

pytestmark = pytest.mark.usefixtures("own_process_tree")


def test_plugin_update_keeps_hook_notice_when_daemon_is_stopped(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), _installed_state(version="1.2.2"), _installed_state()])
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success(calls, daemon_running=False))

    outcome = install_codex_plugins.run()

    assert outcome.changed is True
    assert [notice.command for notice in outcome.notices] == ["/hooks"]
    assert "SessionStart" in outcome.notices[0].message


def test_plugin_update_leaves_running_daemon_and_reports_restart(
    plugin_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[list[str]] = []
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), _installed_state(version="1.2.2"), _installed_state()])
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success(calls))
    monkeypatch.setattr(
        install_codex_plugins.common,
        "run_subprocess",
        lambda *_args, **_kwargs: pytest.fail("稼働daemonを自動再起動してはいけない"),
    )

    outcome = install_codex_plugins.run()

    assert outcome.changed and outcome.failure is None
    assert [notice.command for notice in outcome.notices] == ["/hooks", "codex-daemon-restart"]
    restart_notice = outcome.notices[-1].render()
    assert "更新を担当するエージェント:" in restart_notice
    assert "すべての進行中の作業が終わるまで待つ" in restart_notice
    assert "接続が無ければ再起動して終了コード0を返す" in restart_notice
    assert "再起動せず終了コード2を返すため、延期して示された時機に再実行する" in restart_notice
    assert "実行元だけなら再起動しない" in restart_notice
    assert "ユーザーに再起動を依頼しない" in restart_notice
    assert restart_notice.endswith("\n    codex-daemon-restart")
    assert calls[-1] == ["app-server", "daemon", "version"]
    monkeypatch.setenv("UPDATE_DOTFILES_RUN_ID", "update")
    with pytest.raises(SystemExit) as result:
        post_apply.main(runner=lambda: post_apply.run([("Codex plugin", lambda: outcome)]))

    assert result.value.code == 0
    captured = capsys.readouterr()
    assert captured.out.splitlines()[1:] == ["    codex-daemon-restart"]
    assert "docs/guide/codex-guide.md" in captured.out
    assert "codex app-server daemon restart" not in captured.out
    assert captured.err.count("/hooks") == 1


def test_plugin_update_does_not_restart_stopped_daemon(
    plugin_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), _installed_state(version="1.2.2"), _installed_state()])
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success(calls, daemon_running=False))
    monkeypatch.setattr(
        install_codex_plugins.common,
        "run_subprocess",
        lambda *_args, **_kwargs: pytest.fail("停止中daemonを再起動してはいけない"),
    )

    outcome = install_codex_plugins.run()

    assert outcome.changed is True
    assert [notice.command for notice in outcome.notices] == ["/hooks"]


def test_plugin_update_omits_trust_notice_when_hooks_are_not_registered(
    plugin_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), _installed_state(version="1.2.2"), _installed_state()])
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success(calls, daemon_running=False))
    monkeypatch.setattr(
        install_codex_plugins,
        "_hooks_list",
        lambda: {"data": [{"hooks": [], "warnings": [], "errors": []}]},
    )

    outcome = install_codex_plugins.run()

    assert outcome.changed is True
    assert not outcome.notices


@pytest.mark.parametrize(
    ("hooks", "expected"),
    [
        pytest.param([_hook_entry()], True, id="untrusted"),
        pytest.param([_hook_entry(trustStatus="modified")], True, id="modified"),
        pytest.param([_hook_entry(trustStatus="trusted"), _hook_entry(trustStatus="modified")], True, id="trusted-modified"),
        pytest.param([_hook_entry(trustStatus="trusted"), _hook_entry()], True, id="trusted-untrusted"),
        pytest.param([_hook_entry(eventName="interrupt")], True, id="additional-event"),
        pytest.param([_hook_entry(trustStatus="trusted")], False, id="trusted"),
        pytest.param([_hook_entry(trustStatus="managed", isManaged=True)], False, id="managed"),
        pytest.param([_hook_entry(enabled=False)], False, id="disabled"),
        pytest.param([_hook_entry(pluginId="other@market")], False, id="other-plugin"),
        pytest.param([_hook_entry(source="user", pluginId=None)], False, id="user-hook"),
        pytest.param([_hook_entry(trustStatus=[])], False, id="invalid-status"),
        pytest.param([_hook_entry(pluginId="other@market"), _hook_entry(trustStatus="modified")], True, id="other-with-target"),
        pytest.param(
            [_hook_entry(trustStatus="trusted"), _hook_entry(trustStatus="modified", enabled=False)],
            False,
            id="trusted-disabled-modified",
        ),
    ],
)
def test_plugin_hook_trust_notice_filters_registered_hooks(
    plugin_env: Path, monkeypatch: pytest.MonkeyPatch, hooks: list[dict[str, Any]], expected: bool
) -> None:
    calls: list[list[str]] = []
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), _installed_state(version="1.2.2"), _installed_state()])
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success(calls, daemon_running=False))
    monkeypatch.setattr(
        install_codex_plugins,
        "_hooks_list",
        lambda: {"data": [{"cwd": str(plugin_env), "hooks": hooks, "warnings": [], "errors": []}]},
    )

    outcome = install_codex_plugins.run()

    assert [notice.command for notice in outcome.notices] == (["/hooks"] if expected else [])
    assert outcome.changed


@pytest.mark.parametrize("version", [None, "1.2.2", "1.2.3"], ids=["initial", "update", "same-version"])
def test_hook_trust_notice_for_each_install_state(
    plugin_env: Path, monkeypatch: pytest.MonkeyPatch, version: str | None
) -> None:
    before = {"installed": []} if version is None else _installed_state(version=version)
    responses: list[dict[str, Any] | None] = [_local_marketplace(plugin_env), before]
    if version != "1.2.3":
        responses.append(_installed_state())
    _set_json_responses(monkeypatch, responses)
    calls: list[list[str]] = []
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success(calls, daemon_running=False))
    monkeypatch.setattr(
        install_codex_plugins,
        "_hooks_list",
        lambda: {
            "data": [
                {
                    "cwd": str(plugin_env),
                    "hooks": [_hook_entry(trustStatus="trusted"), _hook_entry(trustStatus="modified")],
                    "warnings": [],
                    "errors": [],
                }
            ]
        },
    )

    outcome = install_codex_plugins.run()

    assert [notice.command for notice in outcome.notices] == ["/hooks"]
    assert outcome.changed is (version != "1.2.3")
    assert calls == (
        [["plugin", "add", "agent-toolkit@ak110-dotfiles"], ["app-server", "daemon", "version"]] if version != "1.2.3" else []
    )


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        pytest.param(None, False, id="unavailable"),
        pytest.param({"data": []}, False, id="empty"),
        pytest.param({"data": {}}, False, id="invalid-data"),
        pytest.param({"data": [None, {"hooks": None}]}, False, id="invalid-entries"),
        pytest.param(
            {
                "data": [
                    {"cwd": "/first", "hooks": [_hook_entry(trustStatus="trusted")], "warnings": [], "errors": []},
                    {
                        "cwd": "/second",
                        "hooks": [None, _hook_entry(trustStatus="modified")],
                        "warnings": ["別hookの警告"],
                        "errors": ["別hookの登録エラー"],
                    },
                ]
            },
            True,
            id="multiple-cwds-with-diagnostics",
        ),
    ],
)
def test_hook_trust_notice_handles_response_entries(
    plugin_env: Path, monkeypatch: pytest.MonkeyPatch, result: dict[str, Any] | None, expected: bool
) -> None:
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), _installed_state()])
    monkeypatch.setattr(install_codex_plugins, "_hooks_list", lambda: result)

    outcome = install_codex_plugins.run()

    assert [notice.command for notice in outcome.notices] == (["/hooks"] if expected else [])
    assert outcome.changed is False


def test_plugin_add_registers_shipped_hooks_without_notice(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hook = plugin_env / "agent-toolkit-codex/hooks/hooks.codex.json"
    hook.parent.mkdir()
    hook.write_text("{}", encoding="utf-8")
    (plugin_env / "agent-toolkit-codex/agent_toolkit").mkdir()
    (plugin_env / "agent-toolkit-codex/agent_toolkit/hook.py").write_text("hook", encoding="utf-8")
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), _installed_state(version="1.2.2"), _installed_state()])
    record = _recording_success([], daemon_running=False)
    cache = install_codex_plugins.CODEX_HOME / "plugins/cache/ak110-dotfiles/agent-toolkit/1.2.3"

    def command(args: list[str]) -> bool:
        if args[:2] == ["plugin", "add"]:
            shutil.rmtree(cache)
            shutil.copytree(plugin_env / "agent-toolkit-codex", cache)
        return record(args)

    monkeypatch.setattr(install_codex_plugins, "_command", command)
    seen = []

    def list_hooks(*, registration=None):
        seen.append(registration)
        return {"data": []}

    monkeypatch.setattr(install_codex_plugins, "_hooks_list", list_hooks)

    outcome = install_codex_plugins.run()

    assert outcome.changed and not outcome.notices
    assert len(seen) == 1
    plugin, registered_cache, fingerprint = seen[0]
    assert plugin == "agent-toolkit@ak110-dotfiles"
    assert registered_cache == cache
    assert fingerprint == codex_hook_trust.bundle_hash(cache)


@pytest.mark.parametrize(
    ("retained_version", "running", "expect_registration", "expect_notice"),
    [
        pytest.param("1.2.2", False, True, None, id="upgrade"),
        # Codexは名前の順で後ろの版を選ぶため、使用中でなければ削除して導入した版を信頼する。  # pyfltr: allow-comment
        pytest.param("1.2.4", False, True, None, id="retained-later-name-unused"),
        # 使用中で残した版をCodexが選ぶ間は、導入した版の信頼も`/hooks`の案内も出さず、延期を伝える。  # pyfltr: allow-comment
        pytest.param("1.2.4", True, False, "deferred", id="retained-later-name-in-use"),
    ],
)
def test_plugin_add_registers_only_hooks_that_remain_active(
    plugin_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    retained_version: str,
    running: bool,
    expect_registration: bool,
    expect_notice: str | None,
) -> None:
    monkeypatch.setattr(codex_processes, "codex_processes", lambda: (_SESSION,) if running else ())
    plugin_id = "agent-toolkit@ak110-dotfiles"
    hook_path = "hooks/hooks.codex.json"
    cache = install_codex_plugins.CODEX_HOME / "plugins/cache/ak110-dotfiles/agent-toolkit"
    source = plugin_env / "agent-toolkit-codex"
    for root, body in ((source, "{}"), (cache / retained_version, '{"hooks":{}}')):
        hook = root / hook_path
        hook.parent.mkdir(parents=True)
        hook.write_text(body, encoding="utf-8")
    (source / "agent_toolkit").mkdir()
    (source / "agent_toolkit/hook.py").write_text("hook", encoding="utf-8")
    _set_json_responses(
        monkeypatch, [_local_marketplace(plugin_env), _installed_state(version=retained_version), _installed_state()]
    )

    def command(args: list[str]) -> bool:
        if args != ["plugin", "add", plugin_id]:
            return False
        shutil.copytree(source, cache / "1.2.3", dirs_exist_ok=True)
        return True

    registered: dict[str, dict[str, str]] = {}

    def list_hooks(*, registration: tuple[str, Path, str] | None = None) -> dict[str, Any]:
        active = max(cache.iterdir())
        fingerprint = codex_hook_trust.bundle_hash(active)
        assert fingerprint is not None
        declaration = "sha256:" + "1" * 64
        trusted = False
        key = f"{plugin_id}:{hook_path}:SessionStart:0:0"
        entry = _hook_entry(
            key=key,
            sourcePath=str(active / hook_path),
            currentHash=f"{declaration}/{fingerprint}",
            trustStatus="trusted" if trusted else "modified",
        )
        listing = {"data": [{"hooks": [entry]}]}
        updates = codex_hook_trust.approval_updates(listing, *registration) if registration else None
        if updates:
            registered.update(updates)
            return {"data": []}
        return listing

    monkeypatch.setattr(install_codex_plugins, "_command", command)
    monkeypatch.setattr(install_codex_plugins, "_hooks_list", list_hooks)

    outcome = install_codex_plugins.run()

    assert outcome.changed and outcome.failure is None
    assert (cache / retained_version / hook_path).is_file() is (retained_version < "1.2.3" or running)
    assert bool(registered) is expect_registration
    assert outcome.deferred is (expect_notice == "deferred")
    assert [notice.command for notice in outcome.notices] == ([None] if expect_notice == "deferred" else [])


@pytest.mark.parametrize("difference", ["none", "hook", "launch-cache"])
def test_same_version_trusts_hooks_only_for_unmodified_bundle(
    plugin_env: Path, monkeypatch: pytest.MonkeyPatch, difference: str
) -> None:
    plugin_id = "agent-toolkit@ak110-dotfiles"
    hook_path = "hooks/hooks.codex.json"
    cache = install_codex_plugins.CODEX_HOME / "plugins/cache/ak110-dotfiles/agent-toolkit/1.2.3"
    source = plugin_env / "agent-toolkit-codex"
    (source / "hooks").mkdir()
    (source / hook_path).write_text("{}", encoding="utf-8")
    (source / "agent_toolkit").mkdir()
    (source / "agent_toolkit/hook.py").write_text("changed" if difference == "hook" else "hook", encoding="utf-8")
    shutil.copytree(source / "hooks", cache / "hooks")
    shutil.copytree(source / ".codex-plugin", cache / ".codex-plugin")
    if difference == "launch-cache":
        (cache / ".launch-uv-cache").mkdir()
        (cache / ".launch-uv-cache/first").write_text("first launch", encoding="utf-8")
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), _installed_state()])
    registered: dict[str, dict[str, str]] = {}

    def list_hooks(*, registration: tuple[str, Path, str] | None = None) -> dict[str, Any]:
        entry = _hook_entry(
            key=f"{plugin_id}:{hook_path}:SessionStart:0:0",
            sourcePath=str(cache / hook_path),
            currentHash=f"sha256:{'1' * 64}/{codex_hook_trust.bundle_hash(cache)}",
            trustStatus="modified",
        )
        listing = {"data": [{"hooks": [entry]}]}
        updates = codex_hook_trust.approval_updates(listing, *registration) if registration else None
        if updates:
            registered.update(updates)
            return {"data": []}
        return listing

    monkeypatch.setattr(install_codex_plugins, "_hooks_list", list_hooks)

    outcome = install_codex_plugins.run()

    assert bool(registered) is (difference == "none")
    assert [notice.command for notice in outcome.notices] == ([] if difference == "none" else ["/hooks"])


__all__ = ["plugin_env_fixture"]
