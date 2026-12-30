"""ユーザーが手で編集しうる設定を新しく扱う時は、`_CASES`へ足す。 pyfltr: allow-comment(判断の理由)"""

import dataclasses
import json
import logging
import os
import sys
import time
import typing
from collections.abc import Callable
from pathlib import Path

import pytest
from agent_toolkit._common import commit_hook_environment

from pytools import update_ssh_config
from pytools._internal import (
    antigravity_plugin,
    claude_common,
    claude_marketplace,
    claude_plugin_settings,
    common,
    install_codex_plugins,
    install_opencode_toolkit,
    post_apply_outcome,
    update_claude_settings,
    update_gemini_settings,
    update_npmrc,
    update_vscode_settings,
)
from pytools._internal.warmup_agents_server_test_support import _publish_release

_KEY = "ssh-ed25519 " + "A" * 40
_CLAUDE_SETTINGS = '{"enabledPlugins": {"sample@market": false}, "extraKnownMarketplaces": {"ak110-dotfiles": {"source": {}}}}'


@dataclasses.dataclass(frozen=True)
class _Case:
    name: str
    path: str
    content: str
    run: Callable[[Path], object]
    output: str | None = None
    mode: int = 0o640


def _claude_settings(home: Path) -> object:
    managed = home / "managed.json"
    managed.write_text('{"language": "japanese"}', encoding="utf-8")
    return update_claude_settings.update_claude_settings(managed, home / ".claude/settings.json")


def _antigravity(home: Path) -> object:
    _publish_release(home / "dotfiles")
    return antigravity_plugin.run(())


def _opencode(home: Path) -> object:
    root = home / "dotfiles"
    for plugin in ("agent-toolkit", "agent-basics"):
        (root / plugin / "skills").mkdir(parents=True, exist_ok=True)
    entry = root / "agent-toolkit/skills/atk-mode/SKILL.md"
    entry.parent.mkdir(exist_ok=True)
    entry.write_text("---\nname: atk-mode\ndescription: 入口\n---\n本文\n", encoding="utf-8")
    rules = root / "agent-toolkit/share/rules/common"
    rules.mkdir(parents=True, exist_ok=True)
    (rules / "01-agent.md").write_text("# 規範\n", encoding="utf-8")
    return install_opencode_toolkit.sync(root, home / "opencode")


def _codex_marketplace(home: Path) -> object:
    # pylint: disable-next=protected-access
    return install_codex_plugins._migrate_cached_marketplace(
        home / "source", "sample", (home / ".codex/.tmp/marketplaces/sample").resolve()
    )


# pylint: disable=protected-access
_CASES = (
    _Case("claude-settings", ".claude/settings.json", '{"theme": "dark"}', _claude_settings, output=".claude/settings.json"),
    _Case(
        "claude-enabled-plugins",
        ".claude/settings.json",
        _CLAUDE_SETTINGS,
        lambda _: claude_plugin_settings.read_enabled_plugins(),
    ),
    _Case(
        "claude-marketplace-read",
        ".claude/settings.json",
        _CLAUDE_SETTINGS,
        lambda _: claude_marketplace._load_extra_known_marketplace_entry(),
    ),
    _Case(
        "claude-marketplace-write",
        ".claude/settings.json",
        _CLAUDE_SETTINGS,
        lambda home: claude_marketplace._rewrite_settings_extra_known_entry(home / "dotfiles"),
        output=".claude/settings.json",
    ),
    _Case(
        "vscode",
        "vscode/settings.json",
        '{"editor.tabSize": 2}',
        lambda home: update_vscode_settings._apply({"files.eol": "\n"}, home / "vscode/settings.json"),
        output="vscode/settings.json",
    ),
    _Case(
        "gemini",
        ".gemini/settings.json",
        '{"theme": "dark"}',
        lambda home: update_gemini_settings.run(home=home, dotfiles_root=Path(__file__).parents[2]),
        output=".gemini/settings.json",
    ),
    _Case(
        "antigravity",
        ".gemini/config/plugins.json",
        '{"entries": [{"path": "/other"}]}',
        _antigravity,
        output=".gemini/config/plugins.json",
    ),
    _Case("opencode", "opencode/opencode.json", '{"theme": "dark"}', _opencode, output="opencode/opencode.json"),
    _Case(
        "codex-marketplace",
        ".codex/config.toml",
        '[marketplaces.sample]\nsource_type = "git"\nsource = "https://example.com/sample"\n',
        _codex_marketplace,
    ),
    _Case(
        "codex-hooks",
        ".codex/config.toml",
        'model = "sample"\n',
        lambda home: commit_hook_environment.merge_codex_config(home / ".codex/config.toml", home / "hooks"),
        output=".codex/config.toml",
    ),
    _Case(
        "npmrc",
        ".npmrc",
        "min-release-age=5\nfund=false\n",
        lambda home: update_npmrc.run(home / ".npmrc"),
        output=".npmrc",
    ),
    *(
        _Case(f"ssh-{Path(path).name}", path, content, lambda _: update_ssh_config.run(), output=output, mode=0o600)
        for path, content, output in (
            (".ssh/conf.d/50-sample.conf", "Host sample\n", ".ssh/config"),
            (".ssh/localconfig", "Host local\n", ".ssh/config"),
            (".ssh/config", "Host old\n", ".ssh/config"),
            (".ssh/authorized_keys", f"{_KEY} old\n", ".ssh/authorized_keys"),
            (".ssh/local_authorized_keys", f"{_KEY} local\n", ".ssh/authorized_keys"),
        )
    ),
)
# pylint: enable=protected-access


@pytest.fixture(name="home")
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    (home / ".ssh/conf.d").mkdir(parents=True)
    (home / ".ssh/conf.d/10-first.conf").write_text("Host first\n", encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setattr(claude_common, "resolve_claude", lambda: Path("claude"))
    monkeypatch.setattr(claude_common, "run_claude", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(install_codex_plugins, "_replace_marketplace", lambda _root, _name, restore: restore)
    monkeypatch.setattr(common, "resolve_executable", lambda *_args, **_kwargs: Path("agy"))
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: home / "dotfiles")
    return home


def _run(case: _Case, home: Path, content: bytes) -> tuple[object, str | None]:
    if case.output is not None:
        (home / case.output).unlink(missing_ok=True)
    path = home / case.path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    result = case.run(home)
    if case.output is None:
        assert path.read_bytes() == content
        return result, None
    output = home / case.output
    text = output.read_text(encoding="utf-8") if output.exists() else ""
    # npmとsshは先頭のBOMも語の一部として読む。ほかの形式のアプリは先頭のBOMを読み飛ばす。
    # pyfltr: allow-comment(外部制約)
    return result, text.removeprefix("\ufeff") if output.suffix in {".json", ".toml"} else text


_each_case = pytest.mark.parametrize("case", _CASES, ids=lambda case: case.name)


@_each_case
def test_bom_does_not_change_the_result(case: _Case, home: Path) -> None:
    plain = _run(case, home, case.content.encode())
    with_bom = _run(case, home, b"\xef\xbb\xbf" + case.content.encode())
    if case.output is not None and case.output.endswith(".json"):
        assert json.loads(with_bom[1] or "") == json.loads(plain[1] or "")
    else:
        assert with_bom[1] == plain[1]
    if case.output is None:
        assert with_bom[0] == plain[0]
    assert "\ufeff" not in (with_bom[1] or "")


@_each_case
@pytest.mark.parametrize("content", [b"", b"\xef\xbb\xbf"], ids=["empty", "bom-only"])
def test_empty_file_is_treated_as_no_settings(
    case: _Case, content: bytes, home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    _, output = _run(case, home, content)
    assert "読めない" not in caplog.text
    assert "\ufeff" not in (output or "")


@_each_case
def test_other_encoding_names_the_file_and_the_fix(case: _Case, home: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    message = ""
    try:
        _run(case, home, case.content.encode("utf-16"))
    except (ValueError, claude_plugin_settings.PluginSettingsError) as error:
        message = str(error)
    shown = message + caplog.text
    assert str(home / case.path) in shown
    assert "UTF-8" in shown and "再実行する" in shown
    assert (home / case.path).read_bytes() == case.content.encode("utf-16")


@pytest.mark.parametrize("case", [case for case in _CASES if case.output is not None], ids=lambda case: case.name)
def test_rewriting_keeps_the_link_and_permissions(case: _Case, home: Path, tmp_path: Path) -> None:
    assert case.output is not None
    link = home / case.output
    shared = tmp_path / "shared"
    shared.write_text(case.content if case.output == case.path else "", encoding="utf-8")
    shared.chmod(0o640)
    source = home / case.path
    source.parent.mkdir(parents=True, exist_ok=True)
    if source != link:
        source.write_text(case.content, encoding="utf-8")
    try:
        link.symlink_to(shared)
    except OSError as error:
        pytest.skip(f"実リンク作成権限なし: {error}")
    before = shared.read_bytes()
    case.run(home)
    assert link.is_symlink()
    if case.name != "ssh-authorized_keys":
        assert shared.read_bytes() != before
        assert sys.platform == "win32" or shared.stat().st_mode & 0o777 == case.mode


def test_npmrc_with_bom_keeps_one_entry(home: Path) -> None:
    (home / ".npmrc").write_bytes(b"\xef\xbb\xbfmin-release-age=1\n")
    assert update_npmrc.run(home / ".npmrc").changed
    assert (home / ".npmrc").read_bytes().replace(b"\r\n", b"\n") == b"min-release-age=1\n"
    assert not update_npmrc.run(home / ".npmrc").changed


def test_authorized_keys_loses_only_its_bom(home: Path) -> None:
    keys = home / ".ssh/authorized_keys"
    keys.write_bytes(b"\xef\xbb\xbf" + f"{_KEY} old\n".encode())
    assert update_ssh_config.run().changed
    assert keys.read_text(encoding="utf-8") == f"{_KEY} old\n"
    assert not update_ssh_config.run().changed


@pytest.mark.parametrize(
    "case",
    [
        case
        for case in _CASES
        if case.name in {"vscode", "gemini", "antigravity", "opencode", "npmrc", "ssh-config", "ssh-authorized_keys"}
    ],
    ids=lambda case: case.name,
)
@pytest.mark.parametrize("winerror", [None, 5, 32])
def test_concurrent_save_is_not_overwritten(
    case: _Case, home: Path, monkeypatch: pytest.MonkeyPatch, winerror: int | None
) -> None:
    target = home / case.path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(case.content.encode())
    if case.name == "ssh-authorized_keys":
        (home / ".ssh/local_authorized_keys").write_text("another-key\n", encoding="utf-8")
    write = common.atomic_file.atomic_write

    def save(path: Path, *args: typing.Any, **kwargs: typing.Any) -> None:
        if path == target:
            target.write_bytes(b"concurrent")
        write(path, *args, **kwargs)

    if winerror is None:
        monkeypatch.setattr(common.atomic_file, "atomic_write", save)
    else:
        _hold_until_retry(target, winerror, lambda: target.write_bytes(b"concurrent"), monkeypatch)
    if case.name in {"antigravity", "opencode", "ssh-config", "ssh-authorized_keys"}:
        with pytest.raises(OSError, match="書き込み"):
            case.run(home)
    else:
        result = case.run(home)
        if case.name == "vscode":
            assert result is None
        else:
            assert isinstance(result, post_apply_outcome.PostApplyOutcome) and result.failure
    assert target.read_bytes() == b"concurrent"


def _hold_until_retry(target: Path, winerror: int, during_wait: Callable[[], object], monkeypatch: pytest.MonkeyPatch) -> None:
    replace, sleep = os.replace, time.sleep

    class SharingError(PermissionError):
        def __init__(self) -> None:
            super().__init__("使用中")
            self.winerror = winerror

    def wait(_delay: float) -> None:
        monkeypatch.setattr(time, "sleep", sleep)
        during_wait()

    def hold(source: str, destination: Path) -> None:
        if destination == target:
            monkeypatch.setattr(os, "replace", replace)
            monkeypatch.setattr(time, "sleep", wait)
            raise SharingError
        replace(source, destination)

    monkeypatch.setattr(os, "replace", hold)


@pytest.mark.parametrize("winerror", [5, 32])
@pytest.mark.parametrize("operation", ["create", "delete", "unchanged"])
def test_gemini_retry_checks_file_presence(home: Path, winerror: int, operation: str, monkeypatch: pytest.MonkeyPatch) -> None:
    target = home / ".gemini/settings.json"
    target.parent.mkdir()
    if operation != "create":
        target.write_bytes(b'{"general":{"topicUpdateNarration":0}}')

    def during_wait() -> None:
        if operation == "create":
            target.write_bytes(b"")
        elif operation == "delete":
            target.unlink()

    _hold_until_retry(target, winerror, during_wait, monkeypatch)
    result = update_gemini_settings.run(home=home, dotfiles_root=Path(__file__).parents[2])
    if operation == "unchanged":
        assert result.changed and not result.failure
        assert json.loads(target.read_bytes())["general"]["topicUpdateNarration"] is False
    else:
        assert result.failure and not result.changed
        if operation == "delete":
            assert not target.exists()
        else:
            assert target.read_bytes() == b""
    assert not list(target.parent.glob("*.tmp"))
