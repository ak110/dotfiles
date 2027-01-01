from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import textwrap

import pytest
import yaml

from agent_toolkit._agents_server import agent_operations
from agent_toolkit._agents_server.plugin_root import SERVER_PLUGIN_ROOT
from agent_toolkit._agents_server.session_handoff_test import _record_extractor as _record_extractor
from agent_toolkit._common import plugin_roots, startup_documents, task_documents
from agent_toolkit._testing import manager_conversation
from agent_toolkit._testing.agents_server_support import (
    _complete,
    _manager_with_fake,
    _observed_input_params,
    _recording_candidates,
)

pytestmark = pytest.mark.usefixtures("agents_server_isolation")

_PLUGINS_PARENT = SERVER_PLUGIN_ROOT.parent


def _body(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8").rstrip("\n")


def _declared_documents(role: str) -> dict[pathlib.Path, task_documents.StartupDocument]:
    declaration = task_documents.read_declaration(task_documents.require_role_document(SERVER_PLUGIN_ROOT, role))
    assert isinstance(declaration, task_documents.TaskDocumentDeclaration)
    documents: dict[pathlib.Path, task_documents.StartupDocument] = {}
    for document in declaration.startup_documents:
        plugin, _, rest = document.reference.partition(":")
        documents[_PLUGINS_PARENT / plugin / "skills" / rest] = document
    return documents


def _assert_only_declared_bodies(prompt: str, delivered: set[pathlib.Path]) -> None:
    for path in delivered:
        assert _body(path) in prompt, path
    roles = task_documents.role_document_directory(SERVER_PLUGIN_ROOT)
    for plugin in ("agent-toolkit", "agent-basics"):
        for path in (_PLUGINS_PARENT / plugin / "skills").rglob("*.md"):
            if path not in delivered and path.parent != roles:
                assert _body(path) not in prompt, path


async def _delivered(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    role: str,
    params: dict[str, str] | None = None,
) -> str:
    contract = tmp_path / "work-contract.md"
    contract.write_text("# 全体作業契約\n目的: 起動時の配送の検証\n", encoding="utf-8")
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        await agent_operations.start(
            str(tmp_path),
            subagent_md_path=role,
            extra_params=params if params is not None else _observed_input_params(f"{role}.subagent.md", tmp_path),
            whole_contract_path=str(contract),
        )
        return backend.prompts[-1]


@pytest.mark.asyncio
async def test_role_launch_delivers_contract_and_declared_document(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    prompt = await _delivered(monkeypatch, tmp_path, "exec-review")
    declared = set(_declared_documents("exec-review"))
    assert declared
    assert f"全体作業契約: {tmp_path / 'work-contract.md'}" in prompt
    assert _body(tmp_path / "work-contract.md") not in prompt
    _assert_only_declared_bodies(prompt, declared)


@pytest.mark.parametrize("kind", ["レーン担当", "CI修正担当"])
@pytest.mark.asyncio
async def test_conditional_document_follows_launch_input(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, kind: str
) -> None:
    params = _observed_input_params("exec.subagent.md", tmp_path) | {"担当種別": kind}
    prompt = await _delivered(monkeypatch, tmp_path, "exec", params)
    conditional = {path for path, document in _declared_documents("exec").items() if document.when}
    assert conditional
    delivered = {path: _body(path) in prompt for path in conditional}
    declared = _declared_documents("exec")
    assert delivered == {path: declared[path].applies(params) for path in conditional}
    assert set(delivered.values()) == {True, False}


@pytest.mark.asyncio
async def test_lightweight_role_receives_only_its_declared_documents(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    draft = tmp_path / "question.json"
    draft.write_text("{}", encoding="utf-8")
    params = {"原稿": str(draft), "根拠の所在": "なし"}
    prompt = await _delivered(monkeypatch, tmp_path, "uwi-question-review", params)
    declared = set(_declared_documents("uwi-question-review"))
    assert declared
    _assert_only_declared_bodies(prompt, declared)


def _role_plugin(root: pathlib.Path, startup: str) -> pathlib.Path:
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin/plugin.json").write_text('{"name":"agent-toolkit"}', encoding="utf-8")
    role = task_documents.role_document_directory(root) / "probe.subagent.md"
    role.parent.mkdir(parents=True)
    role.write_text(
        "---\nmode: delegate\nmodel_type: chores\nrequired_inputs:\n- 対象\noptional_inputs: []\n"
        f"writes_worktree: false\n{startup}---\n\n# 確認担当\n\n## 入力\n\n対象を受け取る。\n",
        encoding="utf-8",
    )
    return role


@pytest.mark.asyncio
async def test_revised_document_is_delivered_on_next_launch(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    role = _role_plugin(tmp_path / "plugin", "startup_documents:\n- agent-toolkit:sample/references/probe.md\n")
    playbook = tmp_path / "plugin/skills/sample/references/probe.md"
    playbook.parent.mkdir(parents=True)
    playbook.write_text("# 確認の手順\n\n改訂前の手順。\n", encoding="utf-8")
    first = await _delivered(monkeypatch, tmp_path, str(role), {"対象": "値"})
    playbook.write_text("# 確認の手順\n\n改訂後の手順。\n", encoding="utf-8")
    second = await _delivered(monkeypatch, tmp_path, str(role), {"対象": "値"})
    assert "改訂前の手順。" in first and "改訂前の手順。" not in second
    assert "改訂後の手順。" in second


@pytest.mark.asyncio
async def test_missing_declared_document_rejects_launch(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    role = _role_plugin(tmp_path / "plugin", "startup_documents:\n- agent-toolkit:sample/references/absent.md\n")
    with pytest.raises(Exception, match="absent.md"):
        await _delivered(monkeypatch, tmp_path, str(role), {"対象": "値"})


def test_missing_document_in_selected_installation_names_repair(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    toolkit = tmp_path / "cache/mine/agent-toolkit/9"
    basics = tmp_path / "basics"
    (basics / "skills/sample/references").mkdir(parents=True)
    executable = tmp_path / "claude"
    executable.touch()
    monkeypatch.setattr(shutil, "which", lambda *_args, **_kwargs: str(executable))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config"))
    listing = json.dumps(
        [
            {"id": "agent-toolkit@mine", "scope": "user", "enabled": True, "installPath": str(toolkit)},
            {"id": "agent-basics@mine", "scope": "user", "enabled": True, "installPath": str(basics)},
        ]
    )
    monkeypatch.setattr(
        plugin_roots.process_tree,
        "run_with_timeout",
        lambda args, **_kwargs: subprocess.CompletedProcess(args, 0, listing, ""),
    )
    with (
        plugin_roots.plugin_resolution_scope(),
        pytest.raises(plugin_roots.PluginRootError, match="claude plugin update agent-basics@mine --scope user"),
    ):
        startup_documents.resolve("agent-basics:sample/SKILL.md", toolkit, project=tmp_path)


@pytest.mark.parametrize(
    "startup",
    [
        "startup_documents: agent-toolkit:sample/references/probe.md\n",
        "startup_documents:\n- references/probe.md\n",
        "startup_documents:\n- other-plugin:sample/references/probe.md\n",
        "startup_documents:\n- document: agent-toolkit:sample/references/probe.md\n  when:\n    宣言外: 値\n",
        "startup_documents:\n- document: agent-toolkit:sample/references/probe.md\n  when: 対象\n",
        "startup_documents:\n- document: agent-toolkit:sample/references/probe.md\n  extra: 値\n",
    ],
)
def test_malformed_startup_documents_are_rejected(tmp_path: pathlib.Path, startup: str) -> None:
    declaration = task_documents.read_declaration_unchecked(_role_plugin(tmp_path / "plugin", startup))
    assert isinstance(declaration, str) and "startup_documents" in declaration


@pytest.mark.asyncio
async def test_question_review_receives_decision_criteria(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    draft = tmp_path / "question.json"
    draft.write_text("{}", encoding="utf-8")
    prompt = await _delivered(monkeypatch, tmp_path, "uwi-question-review", {"原稿": str(draft), "根拠の所在": "依頼本文"})
    assert _body(SERVER_PLUGIN_ROOT / "skills/confirm-with-user/SKILL.md") in prompt


@pytest.mark.parametrize("engine", ["claude", "codex"])
@pytest.mark.parametrize(
    ("role", "changes", "document"),
    [
        ("user-reply", {}, "intake-request/SKILL.md"),
        ("exec", {"担当種別": "CI修正担当"}, "delegate/references/exec-worker.md"),
    ],
)
@pytest.mark.asyncio
async def test_first_launch_and_successors_receive_startup_documents(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    record_extractor: pathlib.Path,
    engine: str,
    role: str,
    changes: dict[str, str],
    document: str,
) -> None:
    assert record_extractor.is_file()
    _recording_candidates(monkeypatch, engine)
    params = _observed_input_params(f"{role}.subagent.md", tmp_path) | changes
    async with _manager_with_fake(engine) as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        started = await agent_operations.start(str(tmp_path), subagent_md_path=role, extra_params=params)
        for _ in range(2):
            predecessor = manager.sessions[started["session_id"]]
            _complete(predecessor)
            started = await manager.start_handoff(predecessor.session_id, record_only=True)
        assert [prompt.count(_body(SERVER_PLUGIN_ROOT / "skills" / document)) for prompt in backend.prompts] == [1, 1, 1]


@pytest.mark.asyncio
async def test_worker_receives_role_document_without_server_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, record_extractor: pathlib.Path
) -> None:
    assert record_extractor.is_file()
    _recording_candidates(monkeypatch)
    same_form = "---\nmode: 入力の例\nrequired_inputs:\n- 入力の例\n---"
    params = _observed_input_params("exec.subagent.md", tmp_path) | {"固有指示": same_form}
    role = task_documents.require_role_document(SERVER_PLUGIN_ROOT, "exec").read_text(encoding="utf-8")
    declared = yaml.safe_load(role.split("---\n")[1])
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        started = await agent_operations.start(str(tmp_path), subagent_md_path="exec", extra_params=params)
        predecessor = manager.sessions[started["session_id"]]
        _complete(predecessor)
        await manager.start_handoff(predecessor.session_id, record_only=True)
        assert role in predecessor.prompt
        saved = [session.prompt for session in manager.sessions.values()]
    assert len(backend.prompts) == 2
    for prompt in backend.prompts:
        assert textwrap.indent(same_form, "  ") in prompt
        before, _, body = prompt.partition("\n---\n\n# レーン実行タスク\n")
        assert body.startswith(role.partition("\n# レーン実行タスク\n")[2])
        settings = yaml.safe_load(before.rpartition("\n---\n")[2])
        assert settings == {key: declared[key] for key in ("result_heads", "writes_worktree", "continuations", "skills")}
    assert all(role in prompt for prompt in saved)
