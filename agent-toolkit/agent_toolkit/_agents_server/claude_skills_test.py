from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit._agents_server import claude, claude_skills, launch_requests, session_handoff
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._common import host_homes, task_documents
from agent_toolkit._testing.agents_server_support import _observed_input_params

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
    assert options.skills is None and options.disallowed_tools == []


def test_unreadable_inventory_leaves_the_list_whole(tmp_path: pathlib.Path, project: pathlib.Path) -> None:
    (host_homes.claude_config_dir() / "plugins" / "installed_plugins.json").write_text("{", encoding="utf-8")
    options = claude._build_options(str(project), "model", "high", handoff_prompt=_exec_prompt(tmp_path))
    assert options.skills is None


def test_declared_skills_exist_in_the_distribution() -> None:
    root = pathlib.Path(claude_skills.__file__).parents[2]
    for document in task_documents.role_documents(root):
        declaration = task_documents.read_declaration(document)
        assert isinstance(declaration, task_documents.TaskDocumentDeclaration)
        for name in declaration.skills or ():
            plugin, _, skill = name.partition(":")
            assert (root.parent / plugin / "skills" / skill / "SKILL.md").is_file(), name
