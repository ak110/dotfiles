from pathlib import Path

_SHARE_DIR = Path(__file__).resolve().parent / "share"


def test_plugin_share_directory_has_no_markdown() -> None:
    found = sorted(str(path.relative_to(_SHARE_DIR.parent)) for path in _SHARE_DIR.rglob("*.md")) if _SHARE_DIR.is_dir() else []
    assert not found, "エージェント向け文書は`share/`ではなく入口`atk-mode`の配下か責務の合うスキルへ置く: " + "、".join(found)
