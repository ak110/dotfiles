"""update_claude_settingsのremoved_itemsの試験。"""

# pylint: disable=protected-access

import json
import logging
from pathlib import Path

import pytest

from pytools._internal import removal_registry
from pytools._internal import update_claude_settings as mod
from pytools._internal.update_claude_settings import update_claude_settings
from pytools._internal.update_claude_settings_test_helpers import _setup_run_paths, _use_managed_files


class TestStripRemovedKeys:
    @pytest.mark.parametrize(
        ("existing", "expected"),
        [
            (
                {"autoMode": {"allowMode": "extend", "allow": ["ユーザー独自ルール"]}},
                {"autoMode": {"allow": ["ユーザー独自ルール"]}},
            ),
            (
                {"autoMode": {"allow": ["ユーザー独自ルール"]}},
                {"autoMode": {"allow": ["ユーザー独自ルール"]}},
            ),
        ],
    )
    def test_removed_key_is_deleted_or_absent_without_other_changes(
        self,
        tmp_path: Path,
        existing: dict,
        expected: dict,
    ) -> None:
        managed_path = tmp_path / "managed.json"
        managed_path.write_text("{}", encoding="utf-8")
        target_path = tmp_path / "target.json"
        target_path.write_text(json.dumps(existing, ensure_ascii=False), encoding="utf-8")

        update_claude_settings(managed_path, target_path, removed_keys=("autoMode.allowMode",))

        assert json.loads(target_path.read_text(encoding="utf-8")) == expected

    def test_run_safely_removes_key_from_settings_and_config(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """`run()`はsettings.jsonと.claude.jsonの廃止キーを安全に除去する。"""
        settings_path = _setup_run_paths(tmp_path, monkeypatch, {})
        config_path = tmp_path / "claude.json"
        existing = {"autoMode": {"allowMode": "extend", "allow": ["ユーザー独自ルール"]}}
        settings_path.write_text(json.dumps(existing, ensure_ascii=False), encoding="utf-8")
        config_path.write_text(json.dumps(existing, ensure_ascii=False), encoding="utf-8")

        mod.run()

        expected = {"autoMode": {"allow": ["ユーザー独自ルール"]}}
        assert json.loads(settings_path.read_text(encoding="utf-8")) == expected
        assert json.loads(config_path.read_text(encoding="utf-8")) == expected

    def test_run_removes_verbose_from_claude_json_only(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """`run()`は`~/.claude.json`の`verbose`を除去し、settings.json側の値は保つ。

        表示の指定を`~/.claude/settings.json`の1箇所へ残し、両方が同じ表示を指定する状態を解く。
        """
        settings_path = _setup_run_paths(tmp_path, monkeypatch, {"verbose": False})
        config_path = tmp_path / "claude.json"
        settings_path.write_text(json.dumps({"verbose": True}, ensure_ascii=False), encoding="utf-8")
        config_path.write_text(json.dumps({"verbose": True, "other": 1}, ensure_ascii=False), encoding="utf-8")

        mod.run()

        assert json.loads(settings_path.read_text(encoding="utf-8"))["verbose"] is False
        assert json.loads(config_path.read_text(encoding="utf-8")) == {"other": 1}


class TestStripRemovedListItems:
    def test_strip_removed_list_items_removes_matching(self, tmp_path: Path):
        mappings = (("autoMode.allow", "OLD_RULE_MARKER"),)
        managed_path = tmp_path / "managed.json"
        managed_path.write_text(json.dumps({}, ensure_ascii=False), encoding="utf-8")
        target_path = tmp_path / "target.json"
        target_path.write_text(
            json.dumps(
                {"autoMode": {"allow": ["OLD_RULE_MARKER で始まる旧ルール文面", "新ルール文面"]}},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        update_claude_settings(managed_path, target_path, removed_list_item_substrings=mappings)

        result = json.loads(target_path.read_text(encoding="utf-8"))
        assert result["autoMode"]["allow"] == ["新ルール文面"]

    def test_strip_removed_list_items_preserves_others(self, tmp_path: Path):
        mappings = (("autoMode.allow", "OLD_RULE_MARKER"),)
        managed_path = tmp_path / "managed.json"
        managed_path.write_text(json.dumps({}, ensure_ascii=False), encoding="utf-8")
        target_path = tmp_path / "target.json"
        target_path.write_text(
            json.dumps(
                {"autoMode": {"allow": ["ユーザー独自ルール1", "ユーザー独自ルール2"]}},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        update_claude_settings(managed_path, target_path, removed_list_item_substrings=mappings)

        result = json.loads(target_path.read_text(encoding="utf-8"))
        assert result["autoMode"]["allow"] == ["ユーザー独自ルール1", "ユーザー独自ルール2"]

    def test_strip_removed_list_items_missing_path(self, tmp_path: Path):
        mappings = (("autoMode.allow", "OLD_RULE_MARKER"),)
        managed_path = tmp_path / "managed.json"
        managed_path.write_text(json.dumps({"language": "japanese"}, ensure_ascii=False), encoding="utf-8")
        target_path = tmp_path / "target.json"
        target_path.write_text(json.dumps({"language": "japanese"}, ensure_ascii=False), encoding="utf-8")

        update_claude_settings(managed_path, target_path, removed_list_item_substrings=mappings)

        result = json.loads(target_path.read_text(encoding="utf-8"))
        assert result == {"language": "japanese"}

    def test_strip_removed_list_items_non_list_target(self, tmp_path: Path):
        mappings = (("autoMode.allow", "OLD_RULE_MARKER"),)
        managed_path = tmp_path / "managed.json"
        managed_path.write_text(json.dumps({}, ensure_ascii=False), encoding="utf-8")
        target_path = tmp_path / "target.json"
        target_path.write_text(
            json.dumps({"autoMode": {"allow": "not a list"}}, ensure_ascii=False),
            encoding="utf-8",
        )

        update_claude_settings(managed_path, target_path, removed_list_item_substrings=mappings)

        result = json.loads(target_path.read_text(encoding="utf-8"))
        assert result["autoMode"]["allow"] == "not a list"

    def test_run_applies_list_items_to_settings_only(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """`run()`経由で settings.json 側にのみ削除マッピングが適用される。

        .claude.json 側の同名構造（仮にあった場合）は保持されることを検証する回帰テスト。
        """
        managed_settings_path = tmp_path / "managed_settings.json"
        managed_settings_path.write_text(json.dumps({}, ensure_ascii=False), encoding="utf-8")
        managed_config_path = tmp_path / "managed_config.json"
        managed_config_path.write_text(json.dumps({}, ensure_ascii=False), encoding="utf-8")
        settings_path = tmp_path / "settings.json"
        old_rule_marker = next(
            marker
            for path, marker in removal_registry.values(mod._REMOVED_LIST_ITEM_SUBSTRINGS)  # pylint: disable=protected-access
            if path == "autoMode.allow"
        )
        settings_path.write_text(
            json.dumps(
                {"autoMode": {"allow": [f"{old_rule_marker} 旧ルール文面", "新ルール文面"]}},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        config_path = tmp_path / "claude.json"
        config_path.write_text(
            json.dumps(
                {"autoMode": {"allow": [f"{old_rule_marker} を含む config 側項目"]}},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        _use_managed_files(monkeypatch, tmp_path, managed_settings_path, managed_config_path)
        monkeypatch.setattr(mod, "_SETTINGS_PATH", settings_path)
        monkeypatch.setattr(mod, "_CONFIG_PATH", config_path)

        mod.run()

        settings_result = json.loads(settings_path.read_text(encoding="utf-8"))
        assert settings_result["autoMode"]["allow"] == ["新ルール文面"]

        config_result = json.loads(config_path.read_text(encoding="utf-8"))
        assert config_result["autoMode"]["allow"] == [f"{old_rule_marker} を含む config 側項目"]


_REGISTERED_LIST_REMOVALS = [
    *((entry, f"{entry[1]}旧文面") for entry in removal_registry.values(mod._REMOVED_LIST_ITEM_SUBSTRINGS)),
    *((entry, entry[1]) for entry in removal_registry.values(mod._REMOVED_LIST_ITEMS)),
]


@pytest.mark.parametrize(("entry", "item"), _REGISTERED_LIST_REMOVALS, ids=lambda value: str(value)[:40])
def test_run_removes_every_registered_list_item_and_keeps_user_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: tuple[str, str], item: str
) -> None:
    section, key = entry[0].split(".")
    settings_path = _setup_run_paths(tmp_path, monkeypatch, {})
    settings_path.write_text(json.dumps({section: {key: [item, "ユーザー独自ルール"]}}, ensure_ascii=False), encoding="utf-8")

    mod.run()

    assert json.loads(settings_path.read_text(encoding="utf-8"))[section][key] == ["ユーザー独自ルール"]


class TestStripStaleLabeledListItems:
    def test_stale_label_variant_is_removed_on_managed_text_revision(self, tmp_path: Path):
        managed_path = tmp_path / "managed.json"
        managed_path.write_text(
            json.dumps(
                {"autoMode": {"allow": ["AWI-Originated Gate Revision: atk wi process-loop を使う新文面"]}},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        target_path = tmp_path / "target.json"
        target_path.write_text(
            json.dumps(
                {
                    "autoMode": {
                        "allow": [
                            "ak110の個人リポジトリでのユーザー独自エントリ",
                            "AWI-Originated Gate Revision: atk fb process-loop を使う旧文面",
                        ]
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        update_claude_settings(managed_path, target_path, stale_labeled_list_paths=("autoMode.allow",))

        result = json.loads(target_path.read_text(encoding="utf-8"))
        assert result["autoMode"]["allow"] == [
            "ak110の個人リポジトリでのユーザー独自エントリ",
            "AWI-Originated Gate Revision: atk wi process-loop を使う新文面",
        ]

    def test_unlabeled_user_entry_is_preserved(self, tmp_path: Path):
        managed_path = tmp_path / "managed.json"
        managed_path.write_text(
            json.dumps({"autoMode": {"allow": ["Some Label: 現行文面"]}}, ensure_ascii=False),
            encoding="utf-8",
        )
        target_path = tmp_path / "target.json"
        target_path.write_text(
            json.dumps({"autoMode": {"allow": ["ラベルを持たないユーザー独自ルール"]}}, ensure_ascii=False),
            encoding="utf-8",
        )

        update_claude_settings(managed_path, target_path, stale_labeled_list_paths=("autoMode.allow",))

        result = json.loads(target_path.read_text(encoding="utf-8"))
        assert result["autoMode"]["allow"] == [
            "ラベルを持たないユーザー独自ルール",
            "Some Label: 現行文面",
        ]

    def test_empty_paths_is_noop(self, tmp_path: Path):
        managed_path = tmp_path / "managed.json"
        managed_path.write_text(
            json.dumps({"autoMode": {"allow": ["Label: 現行文面"]}}, ensure_ascii=False),
            encoding="utf-8",
        )
        target_path = tmp_path / "target.json"
        target_path.write_text(
            json.dumps({"autoMode": {"allow": ["Label: 旧文面"]}}, ensure_ascii=False),
            encoding="utf-8",
        )

        update_claude_settings(managed_path, target_path)

        result = json.loads(target_path.read_text(encoding="utf-8"))
        assert result["autoMode"]["allow"] == ["Label: 旧文面", "Label: 現行文面"]

    def test_missing_managed_path_is_noop(self, tmp_path: Path):
        managed_path = tmp_path / "managed.json"
        managed_path.write_text(json.dumps({"language": "japanese"}, ensure_ascii=False), encoding="utf-8")
        target_path = tmp_path / "target.json"
        target_path.write_text(json.dumps({"language": "japanese"}, ensure_ascii=False), encoding="utf-8")

        update_claude_settings(managed_path, target_path, stale_labeled_list_paths=("autoMode.allow",))

        result = json.loads(target_path.read_text(encoding="utf-8"))
        assert result == {"language": "japanese"}

    def test_missing_target_path_is_noop(self, tmp_path: Path):
        """配布先（target）側に対象パスが存在しない場合は例外を送出せず通常マージが進む（再発防止テスト）。

        managed側にはラベル付き項目が存在するため`labels`は非空になり、target側の
        経路解決（`_resolve_dict_container`）がdictでない/存在しないキーで`None`を返す
        分岐を検証する。初回導入など`settings.json`に`autoMode`キー自体が無いケースに相当する。
        """
        managed_path = tmp_path / "managed.json"
        managed_path.write_text(
            json.dumps({"autoMode": {"allow": ["Label: 現行文面"]}}, ensure_ascii=False),
            encoding="utf-8",
        )
        target_path = tmp_path / "target.json"
        target_path.write_text(json.dumps({"language": "japanese"}, ensure_ascii=False), encoding="utf-8")

        update_claude_settings(managed_path, target_path, stale_labeled_list_paths=("autoMode.allow",))

        result = json.loads(target_path.read_text(encoding="utf-8"))
        assert result == {"language": "japanese", "autoMode": {"allow": ["Label: 現行文面"]}}

    def test_run_reproduces_and_fixes_prod_duplicate(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        managed_settings_path = tmp_path / "managed_settings.json"
        managed_settings_path.write_text(
            json.dumps(
                {"autoMode": {"allow": ["AWI-Originated Gate Revision: atk wi process-loop を使う新文面"]}},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        managed_config_path = tmp_path / "managed_config.json"
        managed_config_path.write_text(json.dumps({}, ensure_ascii=False), encoding="utf-8")
        settings_path = tmp_path / "settings.json"
        settings_path.write_text(
            json.dumps(
                {
                    "autoMode": {
                        "allow": [
                            "ak110の個人リポジトリでのユーザー独自エントリ",
                            "AWI-Originated Gate Revision: atk fb process-loop を使う旧文面",
                            "AWI-Originated Gate Revision: atk wi process-loop を使う新文面",
                        ]
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        config_path = tmp_path / "claude.json"
        config_path.write_text(json.dumps({}, ensure_ascii=False), encoding="utf-8")

        _use_managed_files(monkeypatch, tmp_path, managed_settings_path, managed_config_path)
        monkeypatch.setattr(mod, "_SETTINGS_PATH", settings_path)
        monkeypatch.setattr(mod, "_CONFIG_PATH", config_path)

        mod.run()

        result = json.loads(settings_path.read_text(encoding="utf-8"))
        assert result["autoMode"]["allow"] == [
            "ak110の個人リポジトリでのユーザー独自エントリ",
            "AWI-Originated Gate Revision: atk wi process-loop を使う新文面",
        ]


def test_run_removes_only_distributed_cron_permissions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings_path = _setup_run_paths(tmp_path, monkeypatch, {"permissions": {"allow": ["Read"]}})
    user_rules = ["CronCreate(*/5 * * * *)", "mcp__example__CronListing", "Bash(ls:*)"]
    settings_path.write_text(
        json.dumps({"permissions": {"allow": ["CronCreate", "CronList", "CronDelete", *user_rules]}}),
        encoding="utf-8",
    )

    mod.run()

    assert json.loads(settings_path.read_text(encoding="utf-8"))["permissions"]["allow"] == [*user_rules, "Read"]


class TestStripModelAutoCompactWindow:
    def test_run_removes_numeric_and_auto_overrides_and_keeps_others(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        settings_path = _setup_run_paths(tmp_path, monkeypatch, {"autoCompactWindow": 500000})
        existing = {
            "autoCompactWindow": 400000,
            "language": "japanese",
            "modelSettings": {
                "claude-opus-5-5": {"autoCompactWindow": 400000},
                "claude-sonnet-5-5": {"autoCompactWindow": "auto", "effortLevel": "high"},
                "claude-haiku-5-5": {"effortLevel": "low"},
            },
        }
        settings_path.write_text(json.dumps(existing, ensure_ascii=False), encoding="utf-8")

        with caplog.at_level(logging.INFO, logger="pytools._internal.update_claude_settings"):
            mod.run()

        assert json.loads(settings_path.read_text(encoding="utf-8")) == {
            "autoCompactWindow": 500000,
            "language": "japanese",
            "modelSettings": {
                "claude-sonnet-5-5": {"effortLevel": "high"},
                "claude-haiku-5-5": {"effortLevel": "low"},
            },
        }
        text = "\n".join(caplog.messages)
        assert "modelSettings.claude-opus-5-5.autoCompactWindow: 400000 → (削除)" in text
        assert 'modelSettings.claude-sonnet-5-5.autoCompactWindow: "auto" → (削除)' in text

    def test_run_removes_model_settings_emptied_by_removal(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings_path = _setup_run_paths(tmp_path, monkeypatch, {})
        settings_path.write_text(
            json.dumps({"modelSettings": {"claude-opus-5-5": {"autoCompactWindow": 400000}}}), encoding="utf-8"
        )

        mod.run()

        assert json.loads(settings_path.read_text(encoding="utf-8")) == {}

    def test_run_keeps_settings_without_override(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        settings_path = _setup_run_paths(tmp_path, monkeypatch, {})
        existing = {"modelSettings": {}, "other": {"autoCompactWindow": 1}}
        settings_path.write_text(json.dumps(existing), encoding="utf-8")

        mod.run()

        assert json.loads(settings_path.read_text(encoding="utf-8")) == existing

    def test_claude_json_is_not_touched(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _setup_run_paths(tmp_path, monkeypatch, {})
        config_path = tmp_path / "claude.json"
        existing = {"modelSettings": {"claude-opus-5-5": {"autoCompactWindow": 400000}}}
        config_path.write_text(json.dumps(existing), encoding="utf-8")

        mod.run()

        assert json.loads(config_path.read_text(encoding="utf-8")) == existing
