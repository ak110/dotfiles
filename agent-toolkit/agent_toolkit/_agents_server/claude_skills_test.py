from __future__ import annotations

import json
import pathlib
from typing import Any

import claude_agent_sdk
import pytest

from agent_toolkit._agents_server import claude, claude_skills, launch_requests, result_projection, session_handoff, wait_output
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._common import host_homes, session_registry, task_documents
from agent_toolkit._testing import legacy_registry
from agent_toolkit._testing.agents_server_support import _observed_input_params
from agent_toolkit._testing.agents_server_support_claude import QueueClaudeClient, ResultMessage

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


def _skill(root: pathlib.Path, name: str, title: str | None = None) -> None:
    path = root / "skills" / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: {title or name}\ndescription: 確認用\n---\n", encoding="utf-8")


@pytest.fixture(name="project")
def _project(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    config = tmp_path / "claude-home"
    monkeypatch.setattr(host_homes, "claude_config_dir", lambda *_args, **_kwargs: config)
    _skill(config, "personal")
    for plugin in ("design", "agent-toolkit"):
        _skill(tmp_path / plugin, f"{plugin}-skill")
    inventory = config / "plugins" / "installed_plugins.json"
    inventory.parent.mkdir(parents=True)
    entries = {f"{name}@market": [{"installPath": str(tmp_path / name)}] for name in ("design", "agent-toolkit")}
    inventory.write_text(json.dumps({"plugins": entries}), encoding="utf-8")
    repository = tmp_path / "repository"
    (repository / ".git").mkdir(parents=True)
    _skill(repository / ".claude", "verify", title="verify-app")
    _skill(repository / ".claude", "bad(name)")
    command = repository / ".claude" / "commands" / "ops" / "deploy.md"
    command.parent.mkdir(parents=True)
    command.write_text("配備する\n", encoding="utf-8")
    _skill(tmp_path / ".claude", "outside")
    nested = repository / "packages" / "app"
    nested.mkdir(parents=True)
    return nested


def _exec_prompt(tmp_path: pathlib.Path) -> str:
    document = task_documents.require_role_document(pathlib.Path(claude_skills.__file__).parents[2], "exec")
    params = _observed_input_params("exec.subagent.md", tmp_path) | {"担当種別": "CI修正担当"}
    return launch_requests.task_document_request(str(document), params)[1]


@pytest.mark.parametrize(
    ("role", "ttl"),
    [("process-loop-audit", "5m"), ("wi-draft-review", "5m"), ("add-wi", None), ("exec", None), ("exec-review", None)],
)
def test_only_roles_without_long_pauses_use_the_short_prompt_cache(project: pathlib.Path, role: str, ttl: str | None) -> None:
    document = task_documents.require_role_document(pathlib.Path(claude_skills.__file__).parents[2], role)
    prompt = f"{task_documents.task_prompt_header(document)}\n入力:\n"
    options = claude._build_options(str(project), "model", "high", "saved-session", handoff_prompt=prompt)
    assert options.env.get("CLAUDE_CODE_PROMPT_CACHE_TTL") == ttl
    assert options.env["CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL"] == "1h"


def test_declared_role_keeps_every_skill_outside_our_plugins(tmp_path: pathlib.Path, project: pathlib.Path) -> None:
    options = claude._build_options(str(project), "model", "high", handoff_prompt=_exec_prompt(tmp_path))
    names = set(options.skills)
    assert {"personal", "design:design-skill", "verify", "verify-app", "ops:deploy"} <= names
    assert {"agent-basics:coding-standards", "agent-toolkit:run-commands"} <= names
    assert names.isdisjoint({"agent-toolkit:atk-mode", "agent-toolkit:agent-toolkit-skill", "outside", "bad(name)"})
    assert options.disallowed_tools == list(claude_skills.UNUSED_TOOLS)


def test_handoff_prompt_keeps_the_declared_skills(tmp_path: pathlib.Path) -> None:
    prompt = _exec_prompt(tmp_path)
    predecessor = SessionState("predecessor", str(tmp_path), prompt=prompt, model_type="execute")
    conversation = tmp_path / "conversation.md"
    conversation.write_text("会話", encoding="utf-8")
    successor = session_handoff.compose_prompt(predecessor, conversation, (conversation,))
    declared = claude_skills.role_skills(prompt)
    assert successor != prompt
    assert declared and claude_skills.role_skills(successor) == declared


@pytest.mark.parametrize("prompt", ["自由本文の委譲", ""])
def test_launch_without_declaration_is_not_filtered(project: pathlib.Path, prompt: str) -> None:
    options = claude._build_options(str(project), "model", "high", handoff_prompt=prompt)
    assert options.skills is None and options.disallowed_tools == list(claude_skills.UNUSED_TOOLS)


@pytest.mark.parametrize("inventory", ["{", "{}", '{"plugins":{"design@market":[{}]}}'])
def test_unreadable_inventory_leaves_the_list_whole(tmp_path: pathlib.Path, project: pathlib.Path, inventory: str) -> None:
    (host_homes.claude_config_dir() / "plugins" / "installed_plugins.json").write_text(inventory, encoding="utf-8")
    options = claude._build_options(str(project), "model", "high", handoff_prompt=_exec_prompt(tmp_path))
    assert options.skills is None


def _delegate_roles() -> list[str]:
    root = pathlib.Path(claude_skills.__file__).parents[2]
    return [
        document.name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX)
        for document in task_documents.role_documents(root)
        if isinstance(declaration := task_documents.read_declaration(document), task_documents.TaskDocumentDeclaration)
        and declaration.launch_kind == "delegate"
    ]


@pytest.mark.parametrize("role", _delegate_roles())
def test_every_delegate_role_lists_only_its_own_skills_from_our_plugins(project: pathlib.Path, role: str) -> None:
    root = pathlib.Path(claude_skills.__file__).parents[2]
    prompt = f"{task_documents.task_prompt_header(task_documents.require_role_document(root, role))}\n入力:\n"
    options = claude._build_options(str(project), "model", "high", handoff_prompt=prompt)
    declared = claude_skills.role_skills(prompt)
    assert declared is not None
    assert {name for name in options.skills if name.startswith(("agent-toolkit:", "agent-basics:"))} == set(declared)
    assert "personal" in options.skills


def test_declared_skills_exist_in_the_distribution() -> None:
    root = pathlib.Path(claude_skills.__file__).parents[2]
    for document in task_documents.role_documents(root):
        declaration = task_documents.read_declaration(document)
        assert isinstance(declaration, task_documents.TaskDocumentDeclaration)
        for name in declaration.skills or ():
            plugin, _, skill = name.partition(":")
            assert (root.parent / plugin / "skills" / skill / "SKILL.md").is_file(), name


@pytest.mark.parametrize("label", ["lane-01-exec-review", "lane-01-reader-fit-review"])
def test_receipt_asks_only_other_recipients_to_open_documents(tmp_path: pathlib.Path, label: str) -> None:
    worker, orchestrator = "6e52e871-44ac-4011-a502-97e16b3a7b0b", "3f74bbd3-197f-4df8-85d1-a4b9c258d840"
    for session_id, prompt in ((worker, _exec_prompt(tmp_path)), (orchestrator, "WIを処理せよ")):
        legacy_registry.publish(
            session_id,
            state=legacy_registry.PublicationState.PENDING_RUNNING,
            cwd=str(tmp_path),
            turn_seq=1,
            launch_info=session_registry.LaunchInfo(prompt=prompt),
        )
    result = result_projection.with_result_next_action(
        {"status": "completed", "agent_message": "指摘1件\n気付いた改善点: 記録する"}, label
    )
    shown = result_projection.concise_review_receipt(result, worker)
    assert "read_requirements" not in shown
    assert "採否を確定" in shown["next_action"]
    for text in (shown["next_action"], wait_output.notice_next_action(label, worker)):
        assert "agent-basics:" not in text
        assert "受領" not in text
    assert result_projection.concise_review_receipt(result, orchestrator) == result
    assert "agent-basics:review-standards" in wait_output.notice_next_action(label, orchestrator)


@pytest.mark.usefixtures("subscription_only_backend")
@pytest.mark.asyncio
async def test_first_launch_reads_the_role_from_the_unwrapped_request(tmp_path: pathlib.Path, project: pathlib.Path) -> None:
    prompt = _exec_prompt(tmp_path)
    started = []

    def client(options: Any) -> QueueClaudeClient:
        started.append(options)
        return QueueClaudeClient(
            [[claude_agent_sdk.SystemMessage("init", {"session_id": "launch"}), ResultMessage("状態: completed\n結果: 完了")]]
        )

    async with claude.ClaudeServerManager(client_factory=client) as backend:
        await backend.start(launch_requests.wrap_delivery_body(prompt), str(project), request_prompt=prompt)
    assert "agent-basics:coding-standards" in started[0].skills
    assert started[0].disallowed_tools == list(claude_skills.UNUSED_TOOLS)
