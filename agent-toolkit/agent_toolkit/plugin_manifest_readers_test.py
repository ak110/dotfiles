"""配布物のmanifest（plugin.json）を読む各箇所の、読めないときの扱いを固定する。

manifestが無い、JSONとして読めない、objectでない、必要な項目が無い、の4つの状態で、
各箇所が呼び出し側の意味（不明表示、偽判定、致命的な失敗、専用例外への変換）を保つことを確かめる。  pyfltr: allow-comment
"""

import asyncio
import json
import pathlib

import pytest

from agent_toolkit._agents_server import claude_plugins, plugin_root, role_runtime, service_forward
from agent_toolkit._atk import info, lane_worktree_cleanup, run_skill_batch, run_skill_batch_evidence
from agent_toolkit._atk.loop import children, failure_questions
from agent_toolkit._common import delegated_session, full_reads, plugin_environment, plugin_roots, task_documents
from agent_toolkit._hooks import plugin_resources

_STATES = ["missing", "broken", "non-object", "no-key"]


def _write(root: pathlib.Path, state: str, relative: str = ".claude-plugin/plugin.json") -> None:
    root.mkdir(parents=True, exist_ok=True)
    if state == "missing":
        return
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    content = {"broken": "{", "non-object": '["agent-toolkit"]', "no-key": '{"description": "x"}'}[state]
    path.write_text(content, encoding="utf-8")


@pytest.mark.parametrize("state", _STATES)
def test_optional_readers_treat_unreadable_manifest_as_unknown(tmp_path: pathlib.Path, state: str) -> None:
    root = tmp_path / "agent-toolkit" / "1.0.0"
    _write(root, state)
    (root / "skills" / "atk-mode").mkdir(parents=True)

    assert info._plugin_version(root) is None
    assert plugin_root._plugin_root_is_versioned(root) is False
    assert plugin_roots.installed_plugin_version(root, "agent-toolkit") is None
    assert task_documents.is_agent_toolkit_plugin_root(root) is False
    assert role_runtime.manifest_version(root) is None
    assert full_reads.skill_entry(root / "skills" / "atk-mode" / "SKILL.md") is None


@pytest.mark.parametrize("state", _STATES)
def test_agy_version_reader_treats_unreadable_manifest_as_unknown(tmp_path: pathlib.Path, state: str) -> None:
    root = tmp_path / "agent-basics-agy"
    _write(root, state, "plugin.json")

    assert plugin_roots.installed_plugin_version(root, "agent-basics") is None


@pytest.mark.parametrize("state", _STATES)
def test_native_root_reports_unreadable_manifest_as_plugin_root_error(tmp_path: pathlib.Path, state: str) -> None:
    root = tmp_path / "agent-toolkit"
    _write(root, state)
    (root / "skills").mkdir()

    with pytest.raises(plugin_roots.PluginRootError, match="資料rootの実体が不正"):
        plugin_roots._native_plugin_root("agent-toolkit", "opencode", [("agent-toolkit", str(root))])


@pytest.mark.parametrize("state", _STATES)
def test_delegated_root_reports_unreadable_manifest_as_plugin_root_error(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    root = tmp_path / "agent-toolkit"
    _write(root, state)
    (root / "skills").mkdir()
    monkeypatch.setenv(delegated_session.PLUGIN_ROOT_ENV, str(root))

    with pytest.raises(plugin_roots.PluginRootError, match="資料rootが不正"):
        plugin_resources.plugin_root()


@pytest.mark.parametrize(
    ("state", "expected"),
    [("missing", None), ("broken", ValueError), ("non-object", ValueError), ("no-key", None)],
)
def test_sibling_root_skips_absent_sibling_and_fails_on_broken_manifest(
    tmp_path: pathlib.Path, state: str, expected: type[Exception] | None
) -> None:
    toolkit = tmp_path / "agent-toolkit"
    toolkit.mkdir()
    sibling = tmp_path / "agent-basics"
    _write(sibling, state)
    (sibling / "skills").mkdir()

    if expected is None:
        assert plugin_roots.sibling_plugin_root("agent-basics", toolkit) is None
    else:
        with pytest.raises(expected):
            plugin_roots.sibling_plugin_root("agent-basics", toolkit)


@pytest.mark.parametrize("state", ["broken", "non-object"])
def test_agy_sibling_detection_fails_on_broken_manifest(tmp_path: pathlib.Path, state: str) -> None:
    toolkit = tmp_path / "agent-toolkit-agy"
    _write(toolkit, state, "plugin.json")

    with pytest.raises(ValueError):
        plugin_roots.sibling_plugin_root("agent-basics", toolkit)


@pytest.mark.parametrize(
    ("state", "expected"),
    [("missing", None), ("broken", ValueError), ("non-object", ValueError), ("no-key", None)],
)
def test_record_source_keeps_absent_manifest_and_rejects_broken_one(
    tmp_path: pathlib.Path, state: str, expected: type[Exception] | None
) -> None:
    root = tmp_path / "root"
    _write(root, state)
    target = tmp_path / "target"
    target.mkdir()

    if expected is None:
        plugin_environment._record_source(root, target)
        sources = json.loads((target / ".agent-toolkit-sources.json").read_text(encoding="utf-8"))
        assert sources == {str(root.resolve()): None}
    else:
        with pytest.raises(expected):
            plugin_environment._record_source(root, target)


def _required_readers(root: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> list:
    monkeypatch.setattr(run_skill_batch, "PLUGIN_ROOT", root)
    monkeypatch.setattr(children, "PLUGIN_ROOT", root)
    return [
        lambda: service_forward.plugin_version(root),
        lambda: run_skill_batch_evidence.plugin_version(root),
        run_skill_batch._plugin_repository,
        failure_questions._repository,
    ]


@pytest.mark.parametrize(
    ("state", "expected"),
    [("missing", OSError), ("broken", ValueError), ("non-object", ValueError), ("no-key", ValueError)],
)
def test_required_readers_fail(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, state: str, expected: type[Exception]
) -> None:
    root = tmp_path / "root"
    _write(root, state)

    for reader in _required_readers(root, monkeypatch):
        with pytest.raises(expected):
            reader()


@pytest.mark.parametrize(
    ("state", "expected"),
    [("missing", OSError), ("broken", ValueError), ("non-object", ValueError), ("no-key", ValueError)],
)
def test_independent_stable_root_fails_without_manifest_version(
    tmp_path: pathlib.Path, state: str, expected: type[Exception]
) -> None:
    root = tmp_path / "root"
    _write(root, state)

    with pytest.raises(expected):
        plugin_root.resolve_stable_plugin_root(root, independent=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "message"),
    [
        ("missing", "manifestがない"),
        ("broken", "manifestが不正"),
        ("non-object", "manifestが不正"),
        ("no-key", "manifestが不正"),
    ],
)
async def test_reload_expected_plugins_reports_unreadable_manifest(tmp_path: pathlib.Path, state: str, message: str) -> None:
    root = tmp_path / "plugin"
    _write(root, state)
    options = {"cwd": str(tmp_path), "plugins": [{"type": "local", "path": str(root)}]}
    reloader = claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop())

    with pytest.raises(claude_plugins.PluginReloadError, match=message):
        reloader._expected_plugins()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "expected"),
    [("missing", OSError), ("broken", ValueError), ("non-object", ValueError)],
)
async def test_reload_prepare_fails_on_unreadable_manifest(
    tmp_path: pathlib.Path, state: str, expected: type[Exception]
) -> None:
    root = tmp_path / "plugin"
    _write(root, state)
    options = {"cwd": str(tmp_path), "plugins": [{"type": "local", "path": str(root)}]}
    reloader = claude_plugins.ClaudePluginReloader(options, asyncio.get_running_loop())

    with pytest.raises(expected):
        reloader._prepare()


@pytest.mark.parametrize(
    ("state", "expected"),
    [("missing", False), ("broken", ValueError), ("non-object", ValueError), ("no-key", False)],
)
def test_lane_cleanup_recognizes_agy_output_only_by_its_manifest(
    tmp_path: pathlib.Path, state: str, expected: bool | type[Exception]
) -> None:
    worktree = tmp_path / "worktree"
    (worktree / ".claude-plugin").mkdir(parents=True)
    (worktree / ".claude-plugin" / "marketplace.json").write_text("{}", encoding="utf-8")
    _write(worktree / "agent-toolkit-agy", state, "plugin.json")

    if isinstance(expected, bool):
        assert lane_worktree_cleanup._registered_generated_directory(worktree, "agent-toolkit-agy/") is expected
    else:
        with pytest.raises(expected):
            lane_worktree_cleanup._registered_generated_directory(worktree, "agent-toolkit-agy/")
