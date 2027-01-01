import itertools
import json
import math
from pathlib import Path

import pytest
import pytilpack.jsonc

from pytools._internal import common
from pytools._internal import update_vscode_settings as mod

_MARKDOWN_STYLE_URL = mod._MARKDOWN_STYLE_URL  # noqa: SLF001  # 本番URLとのSSOT保持のため直接参照


def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)


def _make_settings_dir(tmp_path: Path, *, is_windows: bool) -> Path:
    if is_windows:
        code_dir = tmp_path / "Code"
        code_dir.mkdir(exist_ok=True)
        return code_dir / "User" / "settings.json"
    vscode_server = tmp_path / ".vscode-server"
    vscode_server.mkdir(exist_ok=True)
    return vscode_server / "data" / "Machine" / "settings.json"


class TestHostnameColor:
    def test_palette_brightness_not_too_dark(self) -> None:
        for color in mod._HOST_COLORS:  # noqa: SLF001  # パレット全色の品質検証はrun()経由で到達不能（1ホスト=1色のみ返るため）。writing-standardsの例外条件（引数注入では到達不能なロジックに限り最小限の範囲で許容）に該当
            r, g, b = _hex_to_rgb(color)
            luminance = 0.299 * r + 0.587 * g + 0.114 * b
            assert luminance >= 140, f"パレット色 {color} が暗すぎる (輝度: {luminance:.1f})"

    def test_palette_min_distance(self) -> None:
        min_distance = min(
            math.dist(_hex_to_rgb(a), _hex_to_rgb(b))
            for a, b in itertools.combinations(mod._HOST_COLORS, 2)  # noqa: SLF001  # パレット全色の品質検証はrun()経由で到達不能（1ホスト=1色のみ返るため）。writing-standardsの例外条件（引数注入では到達不能なロジックに限り最小限の範囲で許容）に該当
        )
        assert min_distance >= 40.0, f"パレット内の最小ペア距離 {min_distance:.2f} が閾値 40 を下回っている"

    def test_deterministic(self, tmp_path: Path) -> None:
        target = _make_settings_dir(tmp_path, is_windows=False)
        mod.run(hostname="stable-host", is_windows=False, home=tmp_path)
        first = json.loads(target.read_text(encoding="utf-8"))["workbench.colorCustomizations"]["activityBar.background"]

        target.unlink()
        mod.run(hostname="stable-host", is_windows=False, home=tmp_path)
        second = json.loads(target.read_text(encoding="utf-8"))["workbench.colorCustomizations"]["activityBar.background"]
        assert first == second


class TestSettingsPath:
    def test_linux_returns_path_when_vscode_server_exists(self, tmp_path: Path) -> None:
        (tmp_path / ".vscode-server").mkdir()
        assert mod.run(is_windows=False, home=tmp_path).changed is True
        assert (tmp_path / ".vscode-server" / "data" / "Machine" / "settings.json").exists()

    def test_linux_returns_none_when_vscode_server_missing(self, tmp_path: Path) -> None:
        assert mod.run(is_windows=False, home=tmp_path).changed is False

    def test_windows_returns_path_when_code_dir_exists(self, tmp_path: Path) -> None:
        (tmp_path / "Code").mkdir()
        assert mod.run(is_windows=True, environ={"APPDATA": str(tmp_path)}).changed is True
        assert (tmp_path / "Code" / "User" / "settings.json").exists()

    def test_windows_returns_none_when_appdata_missing(self) -> None:
        assert mod.run(is_windows=True, environ={}).changed is False


class TestApply:
    def test_creates_new_file(self, tmp_path: Path) -> None:
        target = _make_settings_dir(tmp_path, is_windows=False)
        assert mod.run(hostname="test", is_windows=False, home=tmp_path).changed is True
        result = json.loads(target.read_text(encoding="utf-8"))
        assert "workbench.colorCustomizations" in result
        assert "activityBar.background" in result["workbench.colorCustomizations"]

    def test_preserves_existing_keys(self, tmp_path: Path) -> None:
        target = _make_settings_dir(tmp_path, is_windows=False)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"editor.fontSize": 14}, ensure_ascii=False), encoding="utf-8")
        mod.run(hostname="test", is_windows=False, home=tmp_path)
        result = json.loads(target.read_text(encoding="utf-8"))
        assert result["editor.fontSize"] == 14
        assert "workbench.colorCustomizations" in result

    def test_preserves_other_color_customizations(self, tmp_path: Path) -> None:
        target = _make_settings_dir(tmp_path, is_windows=False)
        target.parent.mkdir(parents=True, exist_ok=True)
        existing = {"workbench.colorCustomizations": {"titleBar.activeBackground": "#112233"}}
        target.write_text(json.dumps(existing, ensure_ascii=False), encoding="utf-8")
        mod.run(hostname="test", is_windows=False, home=tmp_path)
        result = json.loads(target.read_text(encoding="utf-8"))
        assert result["workbench.colorCustomizations"]["titleBar.activeBackground"] == "#112233"
        assert "activityBar.background" in result["workbench.colorCustomizations"]

    def test_list_is_overwritten(self, tmp_path: Path) -> None:
        target = _make_settings_dir(tmp_path, is_windows=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps({"markdown-pdf.styles": ["/old/markdown-pdf.css"]}, ensure_ascii=False),
            encoding="utf-8",
        )
        (tmp_path / "Code").mkdir(exist_ok=True)
        mod.run(hostname="test", is_windows=True, environ={"APPDATA": str(tmp_path)})
        result = json.loads(target.read_text(encoding="utf-8"))

        assert "/old/markdown-pdf.css" not in result["markdown-pdf.styles"]

    def test_legacy_keys_are_removed(self, tmp_path: Path) -> None:
        target = _make_settings_dir(tmp_path, is_windows=False)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(
                {
                    "markdown.styles": ["/home/aki/dotfiles/share/vscode/markdown.css"],
                    "editor.fontSize": 14,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        mod.run(hostname="test", is_windows=False, home=tmp_path)
        result = json.loads(target.read_text(encoding="utf-8"))
        assert "markdown.styles" not in result
        assert result["editor.fontSize"] == 14

    def test_no_change_returns_false(self, tmp_path: Path) -> None:
        _make_settings_dir(tmp_path, is_windows=False)

        mod.run(hostname="test", is_windows=False, home=tmp_path)

        assert mod.run(hostname="test", is_windows=False, home=tmp_path).changed is False

    def test_reads_jsonc_with_comments(self, tmp_path: Path) -> None:
        target = _make_settings_dir(tmp_path, is_windows=False)
        target.parent.mkdir(parents=True, exist_ok=True)
        jsonc_content = """{
  // エディター設定
  "editor.fontSize": 14,
  /* テーマ */
  "workbench.colorTheme": "Default Dark+",
}"""
        target.write_text(jsonc_content, encoding="utf-8")
        mod.run(hostname="test", is_windows=False, home=tmp_path)
        result = pytilpack.jsonc.loads(target.read_text(encoding="utf-8"))
        assert result["editor.fontSize"] == 14
        assert result["workbench.colorTheme"] == "Default Dark+"
        assert "workbench.colorCustomizations" in result

    def test_reads_jsonc_with_line_comment_only(self, tmp_path: Path) -> None:
        target = _make_settings_dir(tmp_path, is_windows=False)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('{\n  // 行コメント\n  "key": "value"\n}', encoding="utf-8")
        mod.run(hostname="test", is_windows=False, home=tmp_path)
        result = pytilpack.jsonc.loads(target.read_text(encoding="utf-8"))
        assert result["key"] == "value"

    def test_reads_jsonc_with_block_comment_only(self, tmp_path: Path) -> None:
        target = _make_settings_dir(tmp_path, is_windows=False)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('{\n  /* ブロック\n     コメント */\n  "key": "value"\n}', encoding="utf-8")
        mod.run(hostname="test", is_windows=False, home=tmp_path)
        result = pytilpack.jsonc.loads(target.read_text(encoding="utf-8"))
        assert result["key"] == "value"

    def test_reads_pure_json_same_result(self, tmp_path: Path) -> None:
        target = _make_settings_dir(tmp_path, is_windows=False)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"editor.fontSize": 16}, ensure_ascii=False), encoding="utf-8")
        mod.run(hostname="test", is_windows=False, home=tmp_path)
        result = json.loads(target.read_text(encoding="utf-8"))
        assert result["editor.fontSize"] == 16

    def test_invalid_json_raises_json_decode_error(self, tmp_path: Path) -> None:
        target = _make_settings_dir(tmp_path, is_windows=False)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("{invalid}", encoding="utf-8")
        with pytest.raises(json.JSONDecodeError):
            mod.run(hostname="test", is_windows=False, home=tmp_path)

    def test_reads_jsonc_with_trailing_comma(self, tmp_path: Path) -> None:
        target = _make_settings_dir(tmp_path, is_windows=False)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('{"a": 1, "b": 2,}', encoding="utf-8")
        mod.run(hostname="test", is_windows=False, home=tmp_path)
        result = pytilpack.jsonc.loads(target.read_text(encoding="utf-8"))
        assert result["a"] == 1
        assert result["b"] == 2


class TestJsoncCommentPreservation:
    def test_scalar_only_change_preserves_comments(self, tmp_path: Path) -> None:
        target = _make_settings_dir(tmp_path, is_windows=False)
        target.parent.mkdir(parents=True, exist_ok=True)

        managed = {
            "workbench.colorCustomizations": {"activityBar.background": "#123456"},
            "markdown-pdf.styles": ["/tmp/existing.css"],
        }
        existing_text = (
            "{\n"
            "  // ユーザーコメント\n"
            '  "workbench.colorCustomizations": {\n'
            '    "activityBar.background": "#000000"\n'
            "  },\n"
            '  "markdown-pdf.styles": ["/tmp/existing.css"]\n'
            "}\n"
        )
        target.write_text(existing_text, encoding="utf-8")

        common.apply_managed_settings(target, managed)

        text = target.read_text(encoding="utf-8")
        assert "// ユーザーコメント" in text
        assert '"activityBar.background": "#123456"' in text

    def test_key_addition_preserves_comments(self, tmp_path: Path) -> None:
        target = _make_settings_dir(tmp_path, is_windows=False)
        target.parent.mkdir(parents=True, exist_ok=True)
        managed = {
            "workbench.colorCustomizations": {"activityBar.background": "#123456"},
            "markdown-pdf.styles": ["/tmp/new.css"],
        }
        existing_text = '\ufeff{\n  // ユーザーコメント\n  "editor.fontSize": 14\n}\n'
        target.write_text(existing_text, encoding="utf-8")

        common.apply_managed_settings(target, managed)

        text = target.read_text(encoding="utf-8")
        assert text.startswith("\ufeff") and "// ユーザーコメント" in text
        result = pytilpack.jsonc.loads(text.removeprefix("\ufeff"))
        assert result["editor.fontSize"] == 14
        assert result["workbench.colorCustomizations"]["activityBar.background"] == "#123456"
        assert result["markdown-pdf.styles"] == ["/tmp/new.css"]

    @pytest.mark.parametrize("content", ["", "\ufeff{}"], ids=["empty", "bom"])
    def test_accepts_empty_and_bom_settings(self, tmp_path: Path, content: str) -> None:
        target = _make_settings_dir(tmp_path, is_windows=False)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        assert common.apply_managed_settings(target, {"a": 1})
        assert target.read_text(encoding="utf-8").startswith("\ufeff") == bool(content)
        assert json.loads(target.read_bytes()) == {"a": 1}


class TestBuildManagedSettings:
    def test_user_scope_contains_all_keys(self, tmp_path: Path) -> None:
        target = _make_settings_dir(tmp_path, is_windows=True)
        (tmp_path / "Code").mkdir(exist_ok=True)
        mod.run(hostname="test", is_windows=True, environ={"APPDATA": str(tmp_path)})
        result = json.loads(target.read_text(encoding="utf-8"))
        assert "workbench.colorCustomizations" in result
        assert "activityBar.background" in result["workbench.colorCustomizations"]
        assert "markdown.styles" in result
        assert "markdown-pdf.styles" in result

    def test_machine_scope_excludes_markdown_styles(self, tmp_path: Path) -> None:
        target = _make_settings_dir(tmp_path, is_windows=False)
        mod.run(hostname="test", is_windows=False, home=tmp_path)
        result = json.loads(target.read_text(encoding="utf-8"))
        assert "markdown.styles" not in result
        assert "workbench.colorCustomizations" in result
        assert "markdown-pdf.styles" in result

    def test_markdown_pdf_styles_points_to_share_vscode(self, tmp_path: Path) -> None:
        target = _make_settings_dir(tmp_path, is_windows=True)
        if target.exists():
            target.unlink()
        mod.run(hostname="test", is_windows=True, environ={"APPDATA": str(tmp_path)})
        result = json.loads(target.read_text(encoding="utf-8"))
        assert any("share/vscode/markdown-pdf.css" in p for p in result["markdown-pdf.styles"])

        target = _make_settings_dir(tmp_path, is_windows=False)
        if target.exists():
            target.unlink()
        mod.run(hostname="test", is_windows=False, home=tmp_path)
        result = json.loads(target.read_text(encoding="utf-8"))
        assert any("share/vscode/markdown-pdf.css" in p for p in result["markdown-pdf.styles"])

    def test_css_paths_use_posix_separators(self, tmp_path: Path) -> None:
        target = _make_settings_dir(tmp_path, is_windows=True)
        if target.exists():
            target.unlink()
        mod.run(hostname="test", is_windows=True, environ={"APPDATA": str(tmp_path)})
        result = json.loads(target.read_text(encoding="utf-8"))
        for path in result.get("markdown.styles", []) + result["markdown-pdf.styles"]:
            assert "\\" not in path

        target = _make_settings_dir(tmp_path, is_windows=False)
        if target.exists():
            target.unlink()
        mod.run(hostname="test", is_windows=False, home=tmp_path)
        result = json.loads(target.read_text(encoding="utf-8"))
        for path in result.get("markdown.styles", []) + result["markdown-pdf.styles"]:
            assert "\\" not in path


class TestRun:
    def test_skips_when_settings_path_not_found(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(mod, "_settings_path", lambda **_kwargs: None)
        assert mod.run().changed is False

    def test_user_scope_writes_markdown_styles(self, tmp_path: Path) -> None:
        target = _make_settings_dir(tmp_path, is_windows=True)
        (tmp_path / "Code").mkdir(exist_ok=True)
        assert mod.run(hostname="test", is_windows=True, environ={"APPDATA": str(tmp_path)}).changed is True
        result = json.loads(target.read_text(encoding="utf-8"))
        assert "workbench.colorCustomizations" in result
        assert result["markdown.styles"] == [_MARKDOWN_STYLE_URL]
        assert "markdown-pdf.styles" in result

    def test_machine_scope_skips_markdown_styles(self, tmp_path: Path) -> None:
        target = _make_settings_dir(tmp_path, is_windows=False)
        assert mod.run(hostname="test", is_windows=False, home=tmp_path).changed is True
        result = json.loads(target.read_text(encoding="utf-8"))
        assert "markdown.styles" not in result
        assert "workbench.colorCustomizations" in result
        assert "markdown-pdf.styles" in result

    def test_machine_scope_removes_legacy_markdown_styles(self, tmp_path: Path) -> None:
        target = _make_settings_dir(tmp_path, is_windows=False)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps({"markdown.styles": ["/home/aki/dotfiles/share/vscode/markdown.css"]}, ensure_ascii=False),
            encoding="utf-8",
        )
        mod.run(hostname="test", is_windows=False, home=tmp_path)
        result = json.loads(target.read_text(encoding="utf-8"))
        assert "markdown.styles" not in result


def test_boolean_setting_replaces_numeric_value(tmp_path: Path) -> None:
    target = tmp_path / "settings.json"
    target.write_bytes(b'{"flag": 1}')
    assert common.apply_managed_settings(target, {"flag": True})
    assert json.loads(target.read_bytes())["flag"] is True


@pytest.mark.parametrize("legacy", ['"markdown.styles": [/* legacy */ "old"],', ""])
@pytest.mark.parametrize("styles", ["[]", '[\r\n\t// pdf\r\n\t"old/* fake */"]'])
def test_addition_with_other_structural_changes(tmp_path: Path, legacy: str, styles: str) -> None:
    target = _make_settings_dir(tmp_path, is_windows=False)
    target.parent.mkdir(parents=True)
    other = '"workbench.colorCustomizations": { // color\r\n\t"other" : 1}'
    target.write_bytes(("\ufeff{" + legacy + '\r\n/* note */ "markdown-pdf.styles": ' + styles + "," + other + "}").encode())
    assert mod.run(home=tmp_path, is_windows=False).changed
    text = target.read_text(encoding="utf-8", newline="")
    assert text.startswith("\ufeff") and "/* note */" in text and '// color\r\n\t"other" : 1' in text
    assert text.count("/* legacy */") == int(bool(legacy))
    assert text.count("// pdf\r\n") == int(styles != "[]")
    assert "/* fake */" not in text
    data = pytilpack.jsonc.loads(text.removeprefix("\ufeff"))
    assert "markdown.styles" not in data
    assert any(path.endswith("/share/vscode/markdown-pdf.css") for path in data["markdown-pdf.styles"])
    assert data["workbench.colorCustomizations"]["activityBar.background"]
    assert not mod.run(home=tmp_path, is_windows=False).changed
    assert target.read_bytes() == text.encode()
