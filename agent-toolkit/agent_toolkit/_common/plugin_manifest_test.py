import json
import pathlib

import pytest

from agent_toolkit._common import plugin_manifest


def _write(root: pathlib.Path, relative: str, content: object) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")


def test_claude_manifest_takes_precedence_over_other_candidates(tmp_path: pathlib.Path) -> None:
    _write(tmp_path, "plugin.json", {"name": "root"})
    _write(tmp_path, ".codex-plugin/plugin.json", {"name": "codex"})
    _write(tmp_path, ".claude-plugin/plugin.json", {"name": "claude"})

    assert plugin_manifest.read(tmp_path) == {"name": "claude"}


@pytest.mark.parametrize(
    ("present", "expected"),
    [((".codex-plugin/plugin.json", "plugin.json"), "codex"), (("plugin.json",), "root")],
)
def test_falls_back_to_the_first_existing_candidate(tmp_path: pathlib.Path, present: tuple[str, ...], expected: str) -> None:
    for relative in present:
        _write(tmp_path, relative, {"name": "codex" if relative.startswith(".codex") else "root"})

    assert plugin_manifest.text(plugin_manifest.load(tmp_path), "name") == expected


def test_broken_first_candidate_is_not_replaced_by_a_later_one(tmp_path: pathlib.Path) -> None:
    _write(tmp_path, ".claude-plugin/plugin.json", "{")
    _write(tmp_path, "plugin.json", {"name": "root"})

    with pytest.raises(plugin_manifest.PluginManifestError, match="解析できません"):
        plugin_manifest.read(tmp_path)
    assert plugin_manifest.load(tmp_path) is None


def test_explicit_relative_reads_only_that_manifest(tmp_path: pathlib.Path) -> None:
    _write(tmp_path, ".claude-plugin/plugin.json", {"name": "claude"})

    assert plugin_manifest.read_if_present(tmp_path, relative=pathlib.PurePath("plugin.json")) is None
    with pytest.raises(FileNotFoundError):
        plugin_manifest.read(tmp_path, relative=pathlib.PurePath(".codex-plugin/plugin.json"))


@pytest.mark.parametrize(
    ("content", "error"),
    [(None, FileNotFoundError), ("\xff", None), ("[]", plugin_manifest.PluginManifestError), ('{"name": 1}', None)],
    ids=["missing", "undecodable", "non-object", "non-string"],
)
def test_required_text_fails_for_each_unreadable_state(
    tmp_path: pathlib.Path, content: str | None, error: type[Exception] | None
) -> None:
    path = tmp_path / ".claude-plugin/plugin.json"
    if content is not None:
        path.parent.mkdir()
        path.write_bytes(b"\xff" if content == "\xff" else content.encode())

    with pytest.raises(error or plugin_manifest.PluginManifestError):
        plugin_manifest.required_text(tmp_path, "name")
    assert plugin_manifest.text(plugin_manifest.load(tmp_path), "name") is None


def test_read_if_present_returns_none_only_without_a_manifest(tmp_path: pathlib.Path) -> None:
    assert plugin_manifest.read_if_present(tmp_path) is None
    _write(tmp_path, ".claude-plugin/plugin.json", "[]")
    with pytest.raises(plugin_manifest.PluginManifestError):
        plugin_manifest.read_if_present(tmp_path)


def test_own_plugin_manifests_agree_on_name_and_version() -> None:
    root = pathlib.Path(__file__).resolve().parents[2]
    manifests = [
        plugin_manifest.read(root, relative=relative)
        for relative in plugin_manifest.MANIFEST_PATHS
        if (root / relative).is_file()
    ]

    assert manifests
    assert {(manifest.get("name"), manifest.get("version")) for manifest in manifests} == {
        (manifests[0]["name"], manifests[0]["version"])
    }
