import json
import subprocess
from pathlib import Path

import pytest

from pytools._internal import claude_common, external_pstack


def _fake_claude(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    monkeypatch.setattr(external_pstack.dotfiles_mode, "is_minimal", lambda: False)
    calls: list[list[str]] = []

    def run_claude(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(external_pstack.claude_common, "run_claude", run_claude)
    return calls


def _listing(*, plugins: list[dict], marketplaces: list[dict]) -> claude_common.PluginListing:
    return claude_common.PluginListing(list(plugins), list(marketplaces))


def test_fresh_install_registers_installs_and_disables(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_claude(monkeypatch)
    assert external_pstack.run(_listing(plugins=[], marketplaces=[]))
    assert calls == [
        ["plugin", "marketplace", "add", "michael-denyer/pstack-claude"],
        ["plugin", "install", "pstack@pstack-claude", "--scope=user"],
        ["plugin", "disable", "pstack@pstack-claude", "--scope=user"],
    ]


def test_installed_is_updated_without_changing_enabled_state(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_claude(monkeypatch)
    assert external_pstack.run(_listing(plugins=[{"id": "pstack@pstack-claude"}], marketplaces=[{"name": "pstack-claude"}]))
    assert calls == [
        ["plugin", "marketplace", "update", "pstack-claude"],
        ["plugin", "update", "pstack@pstack-claude", "--scope=user"],
    ]


@pytest.mark.parametrize(("advertised", "updated"), [("1.0.0", False), ("1.1.0", True)])
def test_update_runs_only_when_marketplace_advertises_other_version(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, advertised: str, updated: bool
) -> None:
    location = tmp_path / "pstack-claude"
    (location / ".claude-plugin").mkdir(parents=True)
    (location / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({"plugins": [{"name": "pstack", "version": advertised}]}), encoding="utf-8"
    )
    calls = _fake_claude(monkeypatch)
    listing = _listing(
        plugins=[{"id": "pstack@pstack-claude", "version": "1.0.0"}],
        marketplaces=[{"name": "pstack-claude", "installLocation": str(location)}],
    )
    assert external_pstack.run(listing) is updated
    assert (["plugin", "update", "pstack@pstack-claude", "--scope=user"] in calls) is updated
    assert ["plugin", "marketplace", "update", "pstack-claude"] in calls

    completed = list(calls)
    assert not external_pstack.run(listing)
    assert calls == completed


def test_install_failure_does_not_disable(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_claude(monkeypatch)
    original = external_pstack.claude_common.run_claude

    def run_claude(args: list[str], *, timeout: float | None = None) -> subprocess.CompletedProcess[str] | None:
        if args[:2] == ["plugin", "install"]:
            calls.append(args)
            return subprocess.CompletedProcess(args, 1, "", "error")
        return original(args, timeout=timeout)

    monkeypatch.setattr(external_pstack.claude_common, "run_claude", run_claude)
    assert not external_pstack.run(_listing(plugins=[], marketplaces=[{"name": "pstack-claude"}]))
    assert ["plugin", "disable", "pstack@pstack-claude", "--scope=user"] not in calls


def test_unavailable_listing_defers_without_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_claude(monkeypatch)
    assert not external_pstack.run(None)
    assert not calls


def test_minimal_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(external_pstack.dotfiles_mode, "is_minimal", lambda: True)
    monkeypatch.setattr(external_pstack.claude_common, "run_claude", pytest.fail)
    assert not external_pstack.run(_listing(plugins=[], marketplaces=[]))


def test_failed_disable_is_retried_from_installation(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_claude(monkeypatch)
    succeed = external_pstack.claude_common.run_claude

    def run_claude(args: list[str], *, timeout: float | None = None) -> subprocess.CompletedProcess[str] | None:
        result = succeed(args, timeout=timeout)
        return subprocess.CompletedProcess(args, 1, "", "EBUSY") if args[:2] == ["plugin", "disable"] else result

    monkeypatch.setattr(external_pstack.claude_common, "run_claude", run_claude)
    assert not external_pstack.run(_listing(plugins=[], marketplaces=[]))
    assert calls[-1] == ["plugin", "uninstall", "pstack@pstack-claude", "--scope=user"]


def test_failed_disable_and_uninstall_guide_manual_disable(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _fake_claude(monkeypatch)
    succeed = external_pstack.claude_common.run_claude

    def run_claude(args: list[str], *, timeout: float | None = None) -> subprocess.CompletedProcess[str] | None:
        result = succeed(args, timeout=timeout)
        return subprocess.CompletedProcess(args, 1, "", "EBUSY") if args[1] in {"disable", "uninstall"} else result

    monkeypatch.setattr(external_pstack.claude_common, "run_claude", run_claude)
    assert not external_pstack.run(_listing(plugins=[], marketplaces=[]))
    warning = caplog.records[-1].getMessage()
    assert "全てのセッションで有効" in warning
    assert "`claude plugin disable pstack@pstack-claude --scope=user`" in warning
    assert "update-dotfilesで再試行" not in caplog.text


def test_fresh_install_is_not_refreshed_by_next_update(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_claude(monkeypatch)
    assert external_pstack.run(_listing(plugins=[], marketplaces=[]))
    completed = list(calls)

    installed = _listing(plugins=[{"id": "pstack@pstack-claude"}], marketplaces=[{"name": "pstack-claude"}])
    assert not external_pstack.run(installed)
    assert calls == completed
