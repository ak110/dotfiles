import json
import pathlib

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent
_MARKETPLACE_MANIFEST = _ROOT / ".claude-plugin" / "marketplace.json"


@pytest.mark.parametrize("plugin_name", ["agent-basics", "agent-toolkit"])
def test_plugin_manifest_matches_marketplace(plugin_name: str) -> None:
    plugin_manifest = json.loads((_ROOT / plugin_name / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
    marketplace = json.loads(_MARKETPLACE_MANIFEST.read_text(encoding="utf-8"))

    entries = [p for p in marketplace["plugins"] if p["name"] == plugin_manifest["name"]]
    assert len(entries) == 1, f"marketplace.json に {plugin_manifest['name']} のエントリが 1 件ではない"
    entry = entries[0]

    assert entry["version"] == plugin_manifest["version"], (
        f"version 不一致: plugin.json={plugin_manifest['version']} marketplace.json={entry['version']}"
    )
    assert entry["description"] == plugin_manifest["description"], (
        "description 不一致: plugin.json と marketplace.json を揃えること"
    )
    assert entry["name"] == plugin_manifest["name"]
