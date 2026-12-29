import codecs
import collections.abc
import json
import pathlib
import subprocess
import sys

import pytest

from pytools._internal import claude_common as _claude_common
from pytools._internal import claude_marketplace as _claude_marketplace
from pytools._internal import common as _common
from pytools._internal import external_web_guidance, prune_installation, update_claude_settings

from ._test_helpers import _dotfiles_root as _dotfiles_root
from ._test_helpers import _FakeResult, command_matches, write_known_entry, write_settings_entry
from ._test_helpers import _marketplace_paths as _marketplace_paths
from ._test_helpers import _resolve_claude as _resolve_claude


@pytest.mark.parametrize("value", ["", "relative"])
def test_claude_home_follows_environment_within_a_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, pytestconfig: pytest.Config, value: str
) -> None:
    monkeypatch.setattr(_common, "find_dotfiles_root", lambda: pytestconfig.rootpath)
    home = pathlib.Path.home()
    for setting, directory, config in (
        (str(tmp_path / "first"), tmp_path / "first", tmp_path / "first/.claude.json"),
        (str(tmp_path / "second"), tmp_path / "second", tmp_path / "second/.claude.json"),
        (value, home / ".claude", home / ".claude.json"),
    ):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", setting)
        assert not update_claude_settings.run().failure
        assert (directory / "settings.json").is_file()
        assert config.is_file()
        assert _claude_common.installed_plugins_path() == directory / "plugins/installed_plugins.json"
        assert _claude_common.known_marketplaces_path() == directory / "plugins/known_marketplaces.json"
        assert directory / "plugins/cache" in prune_installation.removal_paths()
        assert external_web_guidance._home("claude") == directory  # noqa: SLF001


class TestMarketplaceAlreadyRegistered:
    @pytest.fixture(autouse=True)
    def _no_files(
        self,
        marketplace_paths: tuple[pathlib.Path, pathlib.Path],
    ) -> None:
        del marketplace_paths

    def _ensure_with_list_output(
        self,
        monkeypatch: pytest.MonkeyPatch,
        list_output: object,
    ) -> tuple[bool, list[list[str]]]:
        calls: list[list[str]] = []

        def fake_run(cmd, **_kwargs):  # noqa: ANN001
            calls.append(cmd)
            if command_matches(cmd, ["claude", "plugin", "marketplace", "list"]):
                return _FakeResult(returncode=0, stdout=json.dumps(list_output, ensure_ascii=False))
            if command_matches(cmd, ["claude", "plugin", "marketplace", "add"]):
                return _FakeResult(returncode=0)
            return _FakeResult(returncode=1)

        monkeypatch.setattr(_common, "run_subprocess", fake_run)
        result = _claude_marketplace.ensure_marketplace()
        return result, calls

    def test_list_with_name_key_skips_add(self, monkeypatch: pytest.MonkeyPatch):
        data = [{"name": _claude_common.MARKETPLACE_NAME}]
        result, calls = self._ensure_with_list_output(monkeypatch, data)
        assert result is True
        assert not any(command_matches(c, ["claude", "plugin", "marketplace", "add"]) for c in calls)

    def test_list_without_target_calls_add(self, monkeypatch: pytest.MonkeyPatch):
        data = [{"name": "other-marketplace"}]
        result, calls = self._ensure_with_list_output(monkeypatch, data)
        assert result is True
        assert any(command_matches(c, ["claude", "plugin", "marketplace", "add"]) for c in calls)

    def test_empty_list_calls_add(self, monkeypatch: pytest.MonkeyPatch):
        result, calls = self._ensure_with_list_output(monkeypatch, [])
        assert result is True
        assert any(command_matches(c, ["claude", "plugin", "marketplace", "add"]) for c in calls)

    def test_dict_with_marketplaces_key_skips_add(self, monkeypatch: pytest.MonkeyPatch):
        data = {"marketplaces": [{"name": _claude_common.MARKETPLACE_NAME}]}
        result, calls = self._ensure_with_list_output(monkeypatch, data)
        assert result is True
        assert not any(command_matches(c, ["claude", "plugin", "marketplace", "add"]) for c in calls)

    def test_flat_dict_contains_name_skips_add(self, monkeypatch: pytest.MonkeyPatch):
        data: dict[str, object] = {_claude_common.MARKETPLACE_NAME: {}}
        result, calls = self._ensure_with_list_output(monkeypatch, data)
        assert result is True
        assert not any(command_matches(c, ["claude", "plugin", "marketplace", "add"]) for c in calls)

    def test_flat_dict_no_target_calls_add(self, monkeypatch: pytest.MonkeyPatch):
        data: dict[str, object] = {"other": {}}
        result, calls = self._ensure_with_list_output(monkeypatch, data)
        assert result is True
        assert any(command_matches(c, ["claude", "plugin", "marketplace", "add"]) for c in calls)


class TestRewriteKnownMarketplacesEntry:
    def test_overwrites_legacy_entry_with_directory_type(
        self,
        monkeypatch: pytest.MonkeyPatch,
        marketplace_paths: tuple[pathlib.Path, pathlib.Path],
        dotfiles_root: pathlib.Path,
    ):
        known, _settings = marketplace_paths
        write_known_entry(known, {"source": {"source": "github", "repo": "ak110/dotfiles"}})
        monkeypatch.setattr(_common, "run_subprocess", lambda *_a, **_k: _FakeResult(returncode=0))

        result = _claude_marketplace.repair_marketplace()

        assert result is True
        data = json.loads(known.read_text(encoding="utf-8"))
        entry = data[_claude_common.MARKETPLACE_NAME]
        assert entry["source"] == {"source": "directory", "path": str(dotfiles_root)}
        assert entry["installLocation"] == str(dotfiles_root)
        assert isinstance(entry["lastUpdated"], str) and entry["lastUpdated"].endswith("Z")

    def test_write_failure_returns_false(
        self,
        monkeypatch: pytest.MonkeyPatch,
        marketplace_paths: tuple[pathlib.Path, pathlib.Path],
        caplog: pytest.LogCaptureFixture,
    ):
        known, _settings = marketplace_paths
        write_known_entry(known, {"source": {"source": "github", "repo": "ak110/dotfiles"}})
        monkeypatch.setattr(_common, "run_subprocess", lambda *_a, **_k: _FakeResult(returncode=0))

        def fail_replace(*_args, **_kwargs):
            raise OSError("permission denied")

        monkeypatch.setattr(_common.os, "replace", fail_replace)

        assert _claude_marketplace.repair_marketplace() is False
        assert any(record.levelname == "WARNING" and "修復に失敗" in record.message for record in caplog.records)


class TestRewriteSettingsExtraKnownEntry:
    def test_settings_not_exists_returns_true_without_write(
        self,
        monkeypatch: pytest.MonkeyPatch,
        marketplace_paths: tuple[pathlib.Path, pathlib.Path],
    ):
        known, settings = marketplace_paths
        write_known_entry(known, {"source": {"source": "github", "repo": "ak110/dotfiles"}})
        assert not settings.exists()
        monkeypatch.setattr(_common, "run_subprocess", lambda *_a, **_k: _FakeResult(returncode=0))

        result = _claude_marketplace.repair_marketplace()

        assert result is True
        assert not settings.exists()

    def test_overwrites_existing_entry(
        self,
        monkeypatch: pytest.MonkeyPatch,
        marketplace_paths: tuple[pathlib.Path, pathlib.Path],
        dotfiles_root: pathlib.Path,
    ):
        known, settings = marketplace_paths
        write_known_entry(known, {"source": {"source": "github", "repo": "ak110/dotfiles"}})
        write_settings_entry(settings, {"source": {"source": "github", "repo": "ak110/dotfiles"}})
        monkeypatch.setattr(_common, "run_subprocess", lambda *_a, **_k: _FakeResult(returncode=0))

        result = _claude_marketplace.repair_marketplace()

        assert result is True
        data = json.loads(settings.read_text(encoding="utf-8"))
        entry = data["extraKnownMarketplaces"][_claude_common.MARKETPLACE_NAME]
        assert entry == {"source": {"source": "directory", "path": str(dotfiles_root)}}

        assert "installLocation" not in entry

    @pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
    def test_creates_extra_known_key_when_absent(
        self,
        monkeypatch: pytest.MonkeyPatch,
        encoding: str,
        marketplace_paths: tuple[pathlib.Path, pathlib.Path],
    ):
        known, settings = marketplace_paths
        write_known_entry(known, {"source": {"source": "github", "repo": "ak110/dotfiles"}})
        settings.write_text(json.dumps({"otherSetting": True}, ensure_ascii=False), encoding=encoding)
        monkeypatch.setattr(_common, "run_subprocess", lambda *_a, **_k: _FakeResult(returncode=0))

        result = _claude_marketplace.repair_marketplace()

        assert result is True
        assert settings.read_bytes().startswith(codecs.BOM_UTF8) == (encoding == "utf-8-sig")
        data = json.loads(settings.read_text(encoding=encoding))
        assert "otherSetting" in data
        assert data["extraKnownMarketplaces"][_claude_common.MARKETPLACE_NAME]["source"]["source"] == "directory"

    def test_write_failure_returns_false(
        self,
        monkeypatch: pytest.MonkeyPatch,
        marketplace_paths: tuple[pathlib.Path, pathlib.Path],
        caplog: pytest.LogCaptureFixture,
    ):
        known, settings = marketplace_paths
        write_known_entry(known, {"source": {"source": "github", "repo": "ak110/dotfiles"}})
        settings.write_text(json.dumps({"extraKnownMarketplaces": {}}, ensure_ascii=False), encoding="utf-8")
        monkeypatch.setattr(_common, "run_subprocess", lambda *_a, **_k: _FakeResult(returncode=0))

        def fail_replace(*_args, **_kwargs):
            raise OSError("permission denied")

        monkeypatch.setattr(_common.os, "replace", fail_replace)

        assert _claude_marketplace.repair_marketplace() is False
        assert any(record.levelname == "WARNING" and "修復に失敗" in record.message for record in caplog.records)

    def test_invalid_json_returns_false(
        self,
        monkeypatch: pytest.MonkeyPatch,
        marketplace_paths: tuple[pathlib.Path, pathlib.Path],
    ):
        known, settings = marketplace_paths
        write_known_entry(known, {"source": {"source": "github", "repo": "ak110/dotfiles"}})
        settings.write_text("{invalid", encoding="utf-8")
        monkeypatch.setattr(_common, "run_subprocess", lambda *_a, **_k: _FakeResult(returncode=0))

        assert _claude_marketplace.repair_marketplace() is False

    def test_extra_known_marketplaces_not_dict(
        self,
        monkeypatch: pytest.MonkeyPatch,
        marketplace_paths: tuple[pathlib.Path, pathlib.Path],
    ):
        known, settings = marketplace_paths
        write_known_entry(known, {"source": {"source": "github", "repo": "ak110/dotfiles"}})
        settings.write_text(json.dumps({"extraKnownMarketplaces": []}, ensure_ascii=False), encoding="utf-8")
        monkeypatch.setattr(_common, "run_subprocess", lambda *_a, **_k: _FakeResult(returncode=0))

        result = _claude_marketplace.repair_marketplace()

        assert result is True
        data = json.loads(settings.read_text(encoding="utf-8"))
        assert data["extraKnownMarketplaces"][_claude_common.MARKETPLACE_NAME]["source"]["source"] == "directory"

    @pytest.mark.parametrize(
        "before",
        [
            "",
            '"extraKnownMarketplaces": {}, ',
            '"extraKnownMarketplaces": {"%s": {"source": {"source": "github", "repo": "ak110/dotfiles"}}}, ',
            '"extraKnownMarketplaces": {"%s": {"source": {"source": "directory", "path": "/old"}}}, ',
        ],
        ids=["absent", "empty", "github", "directory"],
    )
    def test_keeps_link_permissions_and_comments(
        self, before: str, tmp_path: pathlib.Path, marketplace_paths: tuple[pathlib.Path, pathlib.Path]
    ) -> None:
        _known, settings = marketplace_paths
        shared = tmp_path / "shared.json"
        shared.write_text(
            "{\n  // ユーザーのメモ\n  " + before.replace("%s", _claude_common.MARKETPLACE_NAME) + '"other": true\n}\n',
            encoding="utf-8",
        )
        shared.chmod(0o644)
        try:
            settings.symlink_to(shared)
        except OSError as exc:
            pytest.skip(f"実リンク作成権限なし: {exc}")

        assert _claude_marketplace._rewrite_settings_extra_known_entry(tmp_path / "release")

        assert settings.is_symlink()
        assert sys.platform == "win32" or shared.stat().st_mode & 0o777 == 0o644
        source, data = _common.read_settings(shared)
        assert source is not None and "// ユーザーのメモ" in source
        assert data == {
            "other": True,
            "extraKnownMarketplaces": {
                _claude_common.MARKETPLACE_NAME: {"source": {"source": "directory", "path": str(tmp_path / "release")}}
            },
        }


class TestRefreshMarketplace:
    def test_success(self, monkeypatch: pytest.MonkeyPatch):
        calls: list[list[str]] = []

        def fake_run(cmd, **_kwargs):  # noqa: ANN001
            calls.append(cmd)
            return _FakeResult(returncode=0)

        monkeypatch.setattr(_common, "run_subprocess", fake_run)

        assert _claude_marketplace.refresh_marketplace() is True
        update_calls = [c for c in calls if command_matches(c, ["claude", "plugin", "marketplace", "update"])]
        assert update_calls, "marketplace update が呼ばれていない"
        assert _claude_common.MARKETPLACE_NAME in update_calls[0]

    def test_cli_failure_returns_false(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
        monkeypatch.setattr(
            _common,
            "run_subprocess",
            lambda *_a, **_k: _FakeResult(returncode=1, stderr="update failed"),
        )

        assert _claude_marketplace.refresh_marketplace() is False
        assert any(record.levelname == "WARNING" and "refresh に失敗" in record.message for record in caplog.records)

    def test_cli_unavailable_returns_false(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(_claude_common, "run_claude", lambda *_a, **_k: None)
        assert _claude_marketplace.refresh_marketplace() is False


class TestEnsureRepairRefreshFullCycle:
    def test_legacy_entry_repaired_then_refreshed(
        self,
        monkeypatch: pytest.MonkeyPatch,
        marketplace_paths: tuple[pathlib.Path, pathlib.Path],
        dotfiles_root: pathlib.Path,
    ):
        known, _settings = marketplace_paths
        write_known_entry(known, {"source": {"source": "github", "repo": "ak110/dotfiles"}})
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: object) -> _FakeResult:
            calls.append(cmd)
            if command_matches(cmd, ["claude", "plugin", "marketplace", "add"]):
                write_known_entry(
                    known,
                    {"source": {"source": "directory", "path": str(dotfiles_root)}},
                )
            return _FakeResult(returncode=0)

        monkeypatch.setattr(_common, "run_subprocess", fake_run)

        assert _claude_marketplace.ensure_marketplace() is True
        assert [
            "claude",
            "plugin",
            "marketplace",
            "remove",
            _claude_common.MARKETPLACE_NAME,
        ] in calls
        assert [
            "claude",
            "plugin",
            "marketplace",
            "add",
            str(dotfiles_root),
            "--scope=user",
        ] in calls

        calls.clear()

        assert _claude_marketplace.refresh_marketplace() is True
        assert calls == [
            [
                "claude",
                "plugin",
                "marketplace",
                "update",
                _claude_common.MARKETPLACE_NAME,
            ]
        ]


class TestEnsureMarketplace:
    def test_file_check_false_triggers_repair(
        self,
        monkeypatch: pytest.MonkeyPatch,
        marketplace_paths: tuple[pathlib.Path, pathlib.Path],
    ):
        known, _settings = marketplace_paths
        write_known_entry(known, {"source": {"source": "github", "repo": "ak110/dotfiles"}})

        repair_called = []

        def fake_repair():
            repair_called.append(True)
            return True

        monkeypatch.setattr(_claude_marketplace, "repair_marketplace", fake_repair)

        result = _claude_marketplace.ensure_marketplace()
        assert result is True
        assert repair_called, "repair_marketplace が呼ばれていない"

    def test_registration_left_only_in_settings_is_registered_again(
        self, monkeypatch: pytest.MonkeyPatch, marketplace_paths: tuple[pathlib.Path, pathlib.Path], dotfiles_root: pathlib.Path
    ):
        _known, settings = marketplace_paths
        entry = _directory_entry(str(dotfiles_root))
        settings.write_text(json.dumps({"extraKnownMarketplaces": {_claude_common.MARKETPLACE_NAME: entry}}), encoding="utf-8")
        calls: list[list[str]] = []

        def run_claude(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(arguments[:3])
            return subprocess.CompletedProcess(arguments, 0, "[]", "")

        monkeypatch.setattr(_claude_common, "run_claude", run_claude)
        assert _claude_marketplace.ensure_marketplace()
        assert calls == [["plugin", "marketplace", "list"], ["plugin", "marketplace", "add"]]

    def test_file_check_none_with_marketplace_list_failure(
        self,
        monkeypatch: pytest.MonkeyPatch,
        marketplace_paths: tuple[pathlib.Path, pathlib.Path],
        dotfiles_root: pathlib.Path,
    ):
        _known, _settings = marketplace_paths
        calls: list[list[str]] = []

        def fake_run(cmd, **_kwargs):  # noqa: ANN001
            calls.append(cmd)
            if command_matches(cmd, ["claude", "plugin", "marketplace", "list"]):
                return _FakeResult(returncode=1, stderr="error")
            if command_matches(cmd, ["claude", "plugin", "marketplace", "add"]):
                return _FakeResult(returncode=0)
            return _FakeResult(returncode=1)

        monkeypatch.setattr(_common, "run_subprocess", fake_run)

        result = _claude_marketplace.ensure_marketplace()
        assert result is True
        add_calls = [c for c in calls if command_matches(c, ["claude", "plugin", "marketplace", "add"])]
        assert add_calls, "marketplace add が呼ばれていない"
        assert str(dotfiles_root) in add_calls[0]

    @pytest.mark.parametrize("local_release", [False, True], ids=["root", "local-release"])
    def test_registers_root_or_completed_local_release(
        self,
        monkeypatch: pytest.MonkeyPatch,
        marketplace_paths: tuple[pathlib.Path, pathlib.Path],
        dotfiles_root: pathlib.Path,
        local_release: bool,
    ):
        del marketplace_paths
        expected = dotfiles_root
        if local_release:
            expected = dotfiles_root / ".local-plugin-marketplace"
            (expected / ".claude-plugin").mkdir(parents=True)
            (expected / ".claude-plugin" / "marketplace.json").write_text("{}", encoding="utf-8")
        calls: list[list[str]] = []

        def fake_run(cmd, **_kwargs):  # noqa: ANN001
            calls.append(cmd)
            return _FakeResult(returncode=1 if command_matches(cmd, ["claude", "plugin", "marketplace", "list"]) else 0)

        monkeypatch.setattr(_common, "run_subprocess", fake_run)

        assert _claude_marketplace.ensure_marketplace() is True
        add_calls = [c for c in calls if command_matches(c, ["claude", "plugin", "marketplace", "add"])]
        assert add_calls == [["claude", "plugin", "marketplace", "add", str(expected), "--scope=user"]]

    def test_file_check_none_marketplace_add_failure(
        self,
        monkeypatch: pytest.MonkeyPatch,
        marketplace_paths: tuple[pathlib.Path, pathlib.Path],
        caplog: pytest.LogCaptureFixture,
    ):
        _known, _settings = marketplace_paths

        def fake_run(_cmd: list[str], **_kwargs: object) -> _FakeResult:
            return _FakeResult(returncode=1, stderr="fail")

        monkeypatch.setattr(_common, "run_subprocess", fake_run)

        assert _claude_marketplace.ensure_marketplace() is False
        assert any(record.levelname == "WARNING" and "登録に失敗" in record.message for record in caplog.records)

    def test_dotfiles_root_not_found_skips(
        self,
        monkeypatch: pytest.MonkeyPatch,
        marketplace_paths: tuple[pathlib.Path, pathlib.Path],
    ):
        _known, _settings = marketplace_paths
        monkeypatch.setattr(_common, "find_dotfiles_root", lambda: None)

        calls: list[list[str]] = []

        def fake_run(cmd, **_kwargs):  # noqa: ANN001
            calls.append(cmd)

            if command_matches(cmd, ["claude", "plugin", "marketplace", "list"]):
                return _FakeResult(returncode=0, stdout="[]")
            return _FakeResult(returncode=1)

        monkeypatch.setattr(_common, "run_subprocess", fake_run)

        result = _claude_marketplace.ensure_marketplace()
        assert result is False
        add_calls = [c for c in calls if command_matches(c, ["claude", "plugin", "marketplace", "add"])]
        assert not add_calls, "dotfiles ルート不在なのに add が呼ばれた"


type _MarketplaceFile = str | collections.abc.Callable[[pathlib.Path], object] | None

_GITHUB_ENTRY: dict[str, object] = {"source": {"source": "github", "repo": "ak110/dotfiles"}}


def _directory_entry(path: str | None) -> dict[str, object]:
    return {"source": {"source": "directory", **({} if path is None else {"path": path})}}


@pytest.mark.parametrize(
    ("known", "settings", "expected"),
    [
        (None, None, False),
        (lambda root: {_claude_common.MARKETPLACE_NAME: {"source": {"source": "github", "path": str(root)}}}, None, False),
        ("{broken", None, False),
        (lambda _root: {"other": {}}, None, False),
        (lambda _root: {_claude_common.MARKETPLACE_NAME: "not-a-dict"}, None, False),
        (lambda _root: {_claude_common.MARKETPLACE_NAME: _GITHUB_ENTRY}, None, False),
        (lambda _root: {_claude_common.MARKETPLACE_NAME: _directory_entry("/somewhere/else")}, None, False),
        (lambda _root: {_claude_common.MARKETPLACE_NAME: _directory_entry("dotfiles")}, None, False),
        (lambda _root: {_claude_common.MARKETPLACE_NAME: _directory_entry(None)}, None, False),
        (lambda _root: {_claude_common.MARKETPLACE_NAME: {}}, None, False),
        (lambda _root: {_claude_common.MARKETPLACE_NAME: {"source": "directory"}}, None, False),
        (
            lambda root: {_claude_common.MARKETPLACE_NAME: {**_directory_entry(str(root)), "installLocation": str(root)}},
            None,
            True,
        ),
        (
            lambda root: {_claude_common.MARKETPLACE_NAME: {**_directory_entry(str(root)), "installLocation": str(root)}},
            lambda root: {"extraKnownMarketplaces": {_claude_common.MARKETPLACE_NAME: _directory_entry(str(root))}},
            True,
        ),
        (
            lambda root: {_claude_common.MARKETPLACE_NAME: {**_directory_entry(str(root)), "installLocation": str(root)}},
            lambda _root: {"extraKnownMarketplaces": {_claude_common.MARKETPLACE_NAME: _GITHUB_ENTRY}},
            False,
        ),
        (
            lambda _root: {_claude_common.MARKETPLACE_NAME: _GITHUB_ENTRY},
            lambda root: {"extraKnownMarketplaces": {_claude_common.MARKETPLACE_NAME: _directory_entry(str(root))}},
            False,
        ),
        (None, lambda _root: {"otherSetting": True}, False),
        (None, lambda _root: {"extraKnownMarketplaces": "string"}, False),
        (None, lambda _root: {"extraKnownMarketplaces": {"other": {}}}, False),
        (None, lambda _root: {"extraKnownMarketplaces": {_claude_common.MARKETPLACE_NAME: "not-a-dict"}}, False),
        (None, lambda _root: {"extraKnownMarketplaces": {_claude_common.MARKETPLACE_NAME: _GITHUB_ENTRY}}, False),
        (
            None,
            lambda _root: {"extraKnownMarketplaces": {_claude_common.MARKETPLACE_NAME: _directory_entry("home/aki/dotfiles")}},
            False,
        ),
        (None, lambda root: {"extraKnownMarketplaces": {_claude_common.MARKETPLACE_NAME: _directory_entry(str(root))}}, False),
    ],
)
def test_is_directory_type_registered(
    marketplace_paths: tuple[pathlib.Path, pathlib.Path],
    dotfiles_root: pathlib.Path,
    known: _MarketplaceFile,
    settings: _MarketplaceFile,
    expected: bool,
) -> None:
    for path, content in zip(marketplace_paths, (known, settings), strict=True):
        if content is not None:
            path.write_text(content if isinstance(content, str) else json.dumps(content(dotfiles_root)), encoding="utf-8")

    assert _claude_marketplace.is_directory_type_registered() is expected
