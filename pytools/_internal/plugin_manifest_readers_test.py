import json
from pathlib import Path

import pytest

from pytools._internal import antigravity_plugin, install_codex_plugins

_STATES = ["missing", "broken", "non-object", "no-key"]


def _write(path: Path, state: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if state == "missing":
        return
    content = {"broken": "{", "non-object": '["agent-toolkit"]', "no-key": '{"description": "x"}'}[state]
    path.write_text(content, encoding="utf-8")


@pytest.mark.parametrize("state", _STATES)
def test_codex_target_is_unknown_without_readable_manifest(tmp_path: Path, state: str) -> None:
    (tmp_path / ".agents/plugins").mkdir(parents=True)
    (tmp_path / ".agents/plugins/marketplace.json").write_text(
        json.dumps(
            {
                "name": "ak110-dotfiles",
                "plugins": [{"name": "agent-toolkit", "source": {"source": "local", "path": "./agent-toolkit-codex"}}],
            }
        ),
        encoding="utf-8",
    )
    _write(tmp_path / "agent-toolkit-codex/.codex-plugin/plugin.json", state)

    assert install_codex_plugins._target(tmp_path) is None


@pytest.mark.parametrize(
    ("state", "expected"),
    [("missing", OSError), ("broken", ValueError), ("non-object", ValueError), ("no-key", ValueError)],
)
def test_antigravity_outputs_fail_without_readable_manifest(tmp_path: Path, state: str, expected: type[Exception]) -> None:
    _write(tmp_path / "agent-basics/.claude-plugin/plugin.json", state)

    with pytest.raises(expected):
        antigravity_plugin.outputs(tmp_path, "agent-basics")
