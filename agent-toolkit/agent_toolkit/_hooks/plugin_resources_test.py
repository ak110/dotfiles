"""agent-toolkit/agent_toolkit/_hooks/plugin_resources.py のテスト。"""

import pathlib

import pytest

from agent_toolkit._common import delegated_session
from agent_toolkit._common.plugin_roots import PluginRootError
from agent_toolkit._hooks import plugin_resources


@pytest.mark.parametrize("value", ["", "relative", "/missing-plugin-root", "wrong-plugin"])
def test_explicit_invalid_root_is_diagnosed_without_fallback(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    if value == "wrong-plugin":
        root = tmp_path / value
        (root / "skills").mkdir(parents=True)
        (root / ".claude-plugin").mkdir()
        (root / ".claude-plugin/plugin.json").write_text('{"name":"other"}', encoding="utf-8")
        value = str(root)
    monkeypatch.setenv(delegated_session.PLUGIN_ROOT_ENV, value)
    with pytest.raises(PluginRootError, match="資料rootが不正"):
        plugin_resources.skill_document_path("search/SKILL.md")
