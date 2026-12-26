import pathlib
import tomllib

import pytest

import _test_helpers

REPO_ROOT = pathlib.Path(__file__).resolve().parent
# Windowsへ配る写しとの一致は`dot_config_distribution_invariant_test.py`が確かめる。 pyfltr: allow-comment(連動先)
TEMPLATE = REPO_ROOT / ".chezmoi-source/dot_config/herdr/modify_config.toml"


@pytest.mark.parametrize(
    "existing",
    ["", 'onboarding = false\n[ui]\nmouse_scroll_lines = 3\ntheme = "dark"\n'],
    ids=["absent", "written-by-herdr"],
)
def test_herdr_config_sets_scroll_lines_and_keeps_existing_keys(existing: str) -> None:
    content = existing
    for _ in range(2):
        content = _test_helpers.render_chezmoi_modify_template(TEMPLATE, content)
        config = tomllib.loads(content)
        assert config["ui"]["mouse_scroll_lines"] == 5
        if existing:
            assert config["onboarding"] is False
            assert config["ui"]["theme"] == "dark"
        else:
            assert config == {"ui": {"mouse_scroll_lines": 5}}
