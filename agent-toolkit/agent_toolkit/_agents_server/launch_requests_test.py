from __future__ import annotations

import hashlib
import pathlib
import re
import shutil
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_toolkit._agents_server import agent_operations, launch_requests
from agent_toolkit._agents_server import plugin_root as plugin_roots
from agent_toolkit._agents_server.role_runtime import RuntimeCode
from agent_toolkit._agents_server.session_errors import StartInputError
from agent_toolkit._agents_server.state import SessionState
from agent_toolkit._atk import managed_temp
from agent_toolkit._common import agents_server_tools, startup_documents, task_documents, user_utterance
from agent_toolkit._common.next_action import NEXT_ACTION_PREFIX, ActionableError, LaunchInputError
from agent_toolkit._testing import git_repository, manager_conversation
from agent_toolkit._testing.agents_server_support import (
    _actionable_message,
    _manager_with_fake,
    _observed_input_params,
    _recording_candidates,
    _role_document_text,
    _write_declared_task_document,
)
from agent_toolkit._testing.launch_requests_support import TaskManager, _prepare_exec_review_plan

pytestmark = pytest.mark.usefixtures("agents_server_isolation")


def test_task_document_label_uses_mode_when_default_is_too_long() -> None:
    assert launch_requests.task_document_label("exec.subagent.md", {"レーン識別子": "あ" * 32}) == "task"


@pytest.mark.parametrize("stage", ["declaration", "startup", "input", "valid"])
@pytest.mark.parametrize("updated", [False, True])
@pytest.mark.parametrize("form", ["role-name", "absolute"])
@pytest.mark.asyncio
async def test_public_start_distinguishes_loaded_code_from_updated_role(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, stage: str, updated: bool, form: str
) -> None:
    document = _write_declared_task_document(tmp_path, model_type="chores")
    root = task_documents.document_plugin_root(document)
    manifest = root / ".claude-plugin/plugin.json"
    manifest.write_text('{"name":"agent-toolkit","version":"2.1.0"}', encoding="utf-8")
    runtime = RuntimeCode.capture(root)
    monkeypatch.setattr(plugin_roots, "SERVER_RUNTIME_CODE", runtime)
    monkeypatch.setattr(launch_requests.plugin_root, "SERVER_PLUGIN_ROOT", root)
    if updated:
        manifest.write_text('{"name":"agent-toolkit","version":"2.2.0"}', encoding="utf-8")
        document.write_text(_role_document_text(("対象",), optional=("新入力",), model_type="chores"), encoding="utf-8")

    def unsupported(*args: Any, **kwargs: Any) -> Any:
        raise ActionableError("更新された構文を受理できない", next_action="元の構文を確認する")

    if stage == "declaration":
        monkeypatch.setattr(launch_requests, "_task_document_declaration", unsupported)
    elif stage == "startup":
        monkeypatch.setattr(startup_documents, "compose", unsupported)
    contract = tmp_path / "work-contract.md"
    contract.write_text("# 契約\n目的: 起動診断の検証\n", encoding="utf-8")
    params = {} if stage == "input" else {"対象": "値"}
    if updated:
        params["新入力"] = "更新後に宣言された値"
    role = "declared" if form == "role-name" else str(document)
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        if stage == "valid":
            result = await agent_operations.start(
                str(tmp_path), subagent_md_path=role, extra_params=params, whole_contract_path=str(contract)
            )
            assert result["session_id"] == "codex-session"
            assert len(backend.start_calls) == 1
            return
        with pytest.raises((ActionableError, ValueError)) as rejected:
            await agent_operations.start(
                str(tmp_path), subagent_md_path=role, extra_params=params, whole_contract_path=str(contract)
            )
        assert not backend.start_calls
    message = rejected.value.message if isinstance(rejected.value, ActionableError) else str(rejected.value)
    next_action = rejected.value.next_action if isinstance(rejected.value, ActionableError) else ""
    if stage == "input":
        assert "対象" in message and "バージョン不一致" not in message
    else:
        assert f"root={str(root)!r}" in message and "2.1.0" in message
        assert "更新された構文を受理できない" in message
        assert ("バージョン不一致" in message) == updated
        assert ("役割名" in next_action) == updated
        assert "MCP" not in f"{message}{next_action}"
        assert runtime.version == "2.1.0"


@pytest.mark.asyncio
async def test_start_rejects_prompt_missing_required_input(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    task_document = task_documents.role_document_directory(tmp_path) / "task.subagent.md"
    (tmp_path / ".claude-plugin").mkdir(parents=True)
    (tmp_path / ".claude-plugin" / "plugin.json").write_text('{"name":"agent-toolkit"}', encoding="utf-8")
    task_document.parent.mkdir(parents=True)
    task_document.write_text(_role_document_text(("対象", "目的")), encoding="utf-8")
    called = False

    async def fake_start(*_args: object, **_kwargs: object) -> dict[str, Any]:
        nonlocal called
        called = True
        return {"session_id": "session", "status": "running", "label": "担当"}

    manager_conversation.use(monkeypatch, TaskManager(start=fake_start))

    with pytest.raises(ValueError, match=rf"目的.*{re.escape(str(task_document))}"):
        await agent_operations.start(str(tmp_path), subagent_md_path=str(task_document), extra_params={"対象": "値"})

    assert called is False


@pytest.mark.asyncio
async def test_start_accepts_exec_review_prompt_with_documented_input_names(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    task_document = launch_requests.resolve_task_document_path("exec-review")
    called = False
    _prepare_exec_review_plan(tmp_path)

    async def fake_start(*_args: object, **_kwargs: object) -> dict[str, Any]:
        nonlocal called
        called = True
        return {"session_id": "session", "status": "running", "label": "担当"}

    manager_conversation.use(monkeypatch, TaskManager(start=fake_start))
    extra_params = _observed_input_params(task_document.name, tmp_path)

    response = await agent_operations.start(str(tmp_path), subagent_md_path=str(task_document), extra_params=extra_params)

    assert response == {"session_id": "session", "status": "running", "label": "担当"}
    assert called is True


@pytest.mark.asyncio
async def test_start_delivers_undeclared_input_with_a_warning(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    task_document = launch_requests.resolve_task_document_path("exec")
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "session", "status": "running", "label": "担当"}))
    manager_conversation.use(monkeypatch, manager)
    extra_params = _observed_input_params(task_document.name, tmp_path) | {"追加指示": "検証はpytestで行う"}

    response = await agent_operations.start(str(tmp_path), role="exec", params=extra_params)

    (warning,) = [item["message"] for item in response["warnings"] if item["scope"] == "startup-input"]
    assert "追加指示" in warning and "固有指示" in warning
    assert "追加指示: 検証はpytestで行う" in manager.start.await_args.args[1]


@pytest.mark.parametrize("role", ["exec", "add-wi"])
@pytest.mark.parametrize("placement", ["current", "alternate", "unresolved", "sectionless"])
@pytest.mark.asyncio
async def test_start_input_rejection_points_to_owning_contract(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, role: str, placement: str
) -> None:
    source = launch_requests.plugin_root.SERVER_PLUGIN_ROOT
    root = source
    role_relative = task_documents.require_role_document(source, role).relative_to(source)
    contract_relative = role_relative.with_name(f"{role}.parent.md")
    if placement != "current":
        root = tmp_path / "other-plugin"
        for relative in (pathlib.Path(".claude-plugin/plugin.json"), role_relative):
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / relative, target)
        if placement in {"alternate", "sectionless"}:
            target = root / contract_relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / contract_relative, target)
            if placement == "sectionless":
                text = (
                    target.read_text(encoding="utf-8")
                    .replace("\n## 渡す入力\n", "\n## 引数\n")
                    .replace("\n## 入力\n", "\n## 引数\n")
                )
                target.write_text(text, encoding="utf-8")
    document = root / role_relative
    params = _observed_input_params(document.name, tmp_path)
    missing_name = {"exec": "担当種別", "add-wi": "投入する要求"}[role]
    params.pop(missing_name)
    backend = TaskManager(start=AsyncMock())
    manager_conversation.use(monkeypatch, backend)

    with pytest.raises(ActionableError) as raised:
        await agent_operations.start(str(tmp_path), subagent_md_path=str(document), extra_params=params)

    message = _actionable_message(raised.value)
    assert "必須入力が欠けています: " + missing_name in message
    assert "`atk agents start`を再発行" in message
    if placement in {"unresolved", "sectionless"}:
        assert "入力説明の起動・受領契約を解決できません" in message
        assert "役割を`起動対象:`に挙げる契約と入力の節を修復" in message
        assert "入力の意味・制約は" not in message
        if placement == "sectionless":
            assert "入力を説明するH2節" in message
    else:
        contract = root / contract_relative
        heading = {"exec": "入力", "add-wi": "入力"}[role]
        assert f"`{contract}`「{heading}」" in message
        assert missing_name in contract.read_text(encoding="utf-8")
    backend.start.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("document", "extra_params", "operation"),
    [
        ("relative.subagent.md", {}, "`--role`"),
        ("/nonexistent/missing.subagent.md", {}, "`--role`"),
        ("exec.subagent.md", {"不正 な名前": "値"}, "空白"),
    ],
    ids=["relative-path", "missing-file", "invalid-input-name"],
)
async def test_start_rejects_invalid_task_document_request_with_next_action(
    document: str,
    extra_params: dict[str, str],
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "session", "status": "running", "label": "担当"}))
    manager_conversation.use(monkeypatch, manager)
    path = str(launch_requests.resolve_task_document_path("exec")) if document == "exec.subagent.md" else document

    with pytest.raises(ValueError) as raised:
        await agent_operations.start(str(tmp_path), subagent_md_path=path, extra_params=extra_params)

    assert operation in _actionable_message(raised.value).split(NEXT_ACTION_PREFIX, 1)[1]
    assert "`delegate`" not in _actionable_message(raised.value).split(NEXT_ACTION_PREFIX, 1)[1]
    manager.start.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["role-name", "absolute-path"])
async def test_start_resolves_role_name_to_own_plugin_root(
    form: str, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    task_document = (launch_requests.resolve_task_document_path("add-wi")).resolve()
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "session", "status": "running", "label": "担当"}))
    manager_conversation.use(monkeypatch, manager)
    subagent_md_path = "add-wi" if form == "role-name" else str(task_document)

    response = await agent_operations.start(
        str(tmp_path), subagent_md_path=subagent_md_path, extra_params=_observed_input_params(task_document.name, tmp_path)
    )

    assert response == {"session_id": "session", "status": "running", "label": "担当"}
    manager.start.assert_awaited_once()
    task_prompt = manager.start.await_args.args[1]
    assert task_prompt.splitlines()[0] == f"次の文書の手順を実行せよ（出所: {task_document}）。"
    assert manager.start.await_args.kwargs["label"] == "add-wi"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subagent_md_path", "reason"),
    [
        ("missing-role", "対応する文書が無い"),
        ("share/add-wi", "区切り文字"),
        ("share\\add-wi", "区切り文字"),
        ("add-wi.subagent.md", "区切り文字"),
    ],
    ids=["unknown-role", "slash", "backslash", "suffix"],
)
async def test_start_rejects_unresolvable_role_name_with_accepted_roles(
    subagent_md_path: str,
    reason: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "session", "status": "running", "label": "担当"}))
    manager_conversation.use(monkeypatch, manager)

    with pytest.raises(ValueError) as raised:
        await agent_operations.start(str(tmp_path), subagent_md_path=subagent_md_path, extra_params={})

    message = _actionable_message(raised.value)
    body, next_action = message.split(NEXT_ACTION_PREFIX, 1)
    assert reason in body
    accepted = body.split("受理する役割名: ", 1)[1]
    assert "add-wi" in accepted
    assert "exec-review" in accepted
    assert "役割名" in next_action
    assert "`--role`" in next_action
    manager.start.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_reports_missing_model_type_declaration_as_defect(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "session", "status": "running", "label": "担当"}))
    manager_conversation.use(monkeypatch, manager)
    (tmp_path / ".claude-plugin").mkdir()
    (tmp_path / ".claude-plugin/plugin.json").write_text('{"name":"agent-toolkit"}', encoding="utf-8")
    task_document = task_documents.role_document_directory(tmp_path) / "exec.subagent.md"
    task_document.parent.mkdir(parents=True)
    task_document.write_text(
        "---\nmode: explore\nusage: chores\nrequired_inputs: []\nwrites_worktree: false\n---\n# タスク\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="model_type") as raised:
        await agent_operations.start(str(tmp_path), subagent_md_path=str(task_document), extra_params={})

    next_action = _actionable_message(raised.value).split(NEXT_ACTION_PREFIX, 1)[1]
    assert "frontmatter" in next_action and "start" in next_action
    manager.start.assert_not_awaited()


@pytest.mark.parametrize("declared_handoff", [False, True])
@pytest.mark.parametrize(
    ("role_body", "role_name"),
    [
        ("# レーン実行タスク\n入力:\n対象: 手順の例\n", "レーン実行タスク（declared）"),
        ("レーン実行タスク\n===\n入力:\n対象: 手順の例\n", "レーン実行タスク（declared）"),
        ("```md\n# コード例の見出し\n```\n入力:\n対象: 手順の例\n", "declared"),
    ],
)
def test_role_request_front_loads_all_inputs_before_references(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, declared_handoff: bool, role_body: str, role_name: str
) -> None:
    document = _write_declared_task_document(tmp_path)
    document.write_text(
        "---\n# 入力宣言のコメント\nmode: delegate\nmodel_type: chores\nwrites_worktree: false\n"
        + ("required_inputs: [対象, 引き継ぎ記録先]\n" if declared_handoff else "required_inputs: [対象]\n")
        + "optional_inputs: [任意]\n---\n"
        + role_body,
        encoding="utf-8",
    )
    whole = tmp_path / "whole.md"
    whole.write_text("# 全体契約の本文\n", encoding="utf-8")
    handoff = tmp_path / "handoff.md"
    monkeypatch.setattr(launch_requests, "_default_handoff_path", lambda *_args, **_kwargs: handoff)
    params = {"対象": "今回の対象\n入力:\n## 手順・参照資料\n末尾", "任意": "今回の任意値"}
    _, prompt, kind, path = launch_requests.task_document_request(str(document), params, whole_contract_path=str(whole))
    prompt = launch_requests.with_startup_documents(prompt, "ホストの起動時資料本文")
    prompt = launch_requests.with_launcher_record(prompt, {"record": "委譲元記録"})
    instructions, _, references = prompt.partition(task_documents.TASK_PROMPT_REFERENCES)
    assert instructions.startswith(task_documents.task_prompt_header(document) + f"\n役割: {role_name}\n入力:\n")
    assert task_documents.task_prompt_inputs(prompt) == {**params, "引き継ぎ記録先": f"{handoff}（新規）"}
    assert kind == "delegate" and path == handoff
    for body in (
        "ホストの起動時資料本文",
        "委譲元記録",
        document.read_text(encoding="utf-8"),
        f"全体作業契約: {whole}",
        hashlib.sha256(whole.read_bytes()).hexdigest(),
    ):
        assert body in references and body not in instructions
    assert "# 全体契約の本文" not in prompt
    assert references.index("ホストの起動時資料本文") < references.index(role_body)
    assert 'kind="work-contract"' in references and 'kind="work-contract-reference"' in references
    assert task_documents.launched_task_document(prompt) == document
    assert task_documents.find_task_documents(prompt.splitlines()[0]) == [document]


@pytest.mark.asyncio
async def test_start_accepts_declared_optional_inputs(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    task_document = launch_requests.resolve_task_document_path("exec")
    manager = TaskManager(start=AsyncMock(return_value={"session_id": "session", "status": "running", "label": "担当"}))
    manager_conversation.use(monkeypatch, manager)
    extra_params = _observed_input_params(task_document.name, tmp_path) | {"固有指示": "検証は1回"}

    await agent_operations.start(str(tmp_path), subagent_md_path=str(task_document), extra_params=extra_params)

    prompt = manager.start.await_args.args[1]
    assert "\n入力:\n" in prompt
    assert "追加指示:" not in prompt
    assert "固有指示: 検証は1回" in prompt
    assert manager.start.await_args.kwargs["launch_kind"] == "delegate"


@pytest.mark.asyncio
@pytest.mark.parametrize("file_input", [False, True])
@pytest.mark.parametrize("normalized_remote", [False, True])
async def test_add_wi_start_fills_a_missing_destination_from_the_working_directory(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, file_input: bool, normalized_remote: bool
) -> None:
    requirement = tmp_path / "request.md"

    def request(destination: str | None) -> str:
        field = f"- 投入先: {destination}\n" if destination is not None else ""
        text = f"# 要求\n\n{field}- 種別: AWI\n"
        if file_input:
            requirement.write_text(text, encoding="utf-8")
            return str(requirement)
        return text

    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        target = str(tmp_path)
        if normalized_remote:
            git_repository.init_repository(tmp_path)
            git_repository.run_git(tmp_path, "remote", "add", "origin", "git@github.com:example/repository.git")
            target = "github.com/example/repository"
        for written, filled in ((None, True), ("調査で確定", False), ("github.com/example/other", False)):
            response = await agent_operations.start(str(tmp_path), role="add-wi", params={"投入する要求": request(written)})
            messages = [item["message"] for item in response.get("warnings", []) if item["scope"] == "startup-input"]
            assert [message.endswith(target) for message in messages] == [True] * filled
            assert (f"投入先が書かれていない要求の既定の投入先: {target}" in backend.prompts[-1].splitlines()) == filled


@pytest.mark.asyncio
async def test_add_wi_destination_is_filled_unless_every_request_has_one(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    common = tmp_path / "common.md"
    common.write_text("投入先: github.com/example/repository\n", encoding="utf-8")
    text = "## 要求 1\n- 投入先: github.com/example/repository\n## 要求 2\n- 種別: AWI\n"
    params = {"投入する要求": text, "引き継ぎ記録先": str(tmp_path / "handoff.md")}
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        await agent_operations.start(str(tmp_path), subagent_md_path="add-wi", extra_params=params)
        assert f"投入先が書かれていない要求の既定の投入先: {tmp_path}" in backend.prompts[-1].splitlines()
        params["投入する要求"] = f"共通入力: `{common}`\n\n{text}"
        await agent_operations.start(str(tmp_path), subagent_md_path="add-wi", extra_params=params)
        assert f"投入先が書かれていない要求の既定の投入先: {tmp_path}" not in backend.prompts[-1].splitlines()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requirements", "filled"),
    [
        (["要求R1 投入先: AWI github.com/example/one", "要求R2 投入先: AWI github.com/example/two"], False),
        (["要求R1 投入先: AWI github.com/example/one", "要求R2"], True),
        (["要求1\n- 投入先: github.com/example/one", "要求（2）\n- 投入先: github.com/example/two"], False),
        (["要求1\n- 投入先: github.com/example/one", "要求（2）\n- 種別: AWI"], True),
        (["要求1: 投入先: の補完を直す"], True),
        (["R1 投入先: AWI github.com/example/one", "R2 投入先: UWI `github.com/example/two`"], False),
        (["R1 投入先: AWI github.com/example/one", "R2"], True),
        (["R1\n- 投入先: github.com/example/one", "R2\n- 種別: AWI"], True),
    ],
)
async def test_add_wi_destination_in_numbered_headings_is_not_overridden(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, requirements: list[str], filled: bool
) -> None:
    requested = tmp_path / "request.md"
    requested.write_text("# 依頼\n\n" + "".join(f"## {text}\n\n本文\n\n" for text in requirements), encoding="utf-8")
    params = {"投入する要求": str(requested), "引き継ぎ記録先": str(tmp_path / "handoff.md")}
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        await agent_operations.start(str(tmp_path), subagent_md_path="add-wi", extra_params=params)
        lines = backend.prompts[-1].splitlines()
        assert not [line for line in lines if line.startswith("投入先:")]
        assert (f"投入先が書かれていない要求の既定の投入先: {tmp_path}" in lines) == filled


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "example",
    [
        "```md\n## 要求 例\n投入先: /example\n```\n",
        "~~~md\n## 要求 例\n投入先: /example\n",
        "> 補足資料の例\n投入先: /example\n",
        "<!--\n## 要求 例\n投入先: /example\n-->\n",
    ],
    ids=["fence", "unclosed-fence", "quote", "comment"],
)
async def test_add_wi_destination_ignores_requirements_and_destinations_in_examples(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, example: str
) -> None:
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        text = "## 要求 本文\n- 種別: AWI\n\n" + example
        params = {"投入する要求": text, "引き継ぎ記録先": str(tmp_path / "handoff.md")}
        await agent_operations.start(str(tmp_path), subagent_md_path="add-wi", extra_params=params)
        assert f"投入先が書かれていない要求の既定の投入先: {tmp_path}" in backend.prompts[-1].splitlines()
        params["投入する要求"] = text.replace("- 種別:", "- 投入先: github.com/example/repository\n- 種別:")
        await agent_operations.start(str(tmp_path), subagent_md_path="add-wi", extra_params=params)
        assert f"投入先が書かれていない要求の既定の投入先: {tmp_path}" not in backend.prompts[-1].splitlines()


@pytest.mark.asyncio
async def test_add_wi_destination_is_read_only_from_an_unfenced_compact_input(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    compact = "request=github.com/example/repository=awi=検証する"
    _recording_candidates(monkeypatch)
    async with _manager_with_fake("codex") as (manager, backend):
        manager_conversation.use(monkeypatch, manager)
        params = {"投入する要求": f"```text\n{compact}\n```", "引き継ぎ記録先": str(tmp_path / "handoff.md")}
        await agent_operations.start(str(tmp_path), subagent_md_path="add-wi", extra_params=params)
        assert f"投入先が書かれていない要求の既定の投入先: {tmp_path}" in backend.prompts[-1].splitlines()
        params["投入する要求"] = compact + "\n発話: 依頼の原文"
        await agent_operations.start(str(tmp_path), subagent_md_path="add-wi", extra_params=params)
        assert f"投入先が書かれていない要求の既定の投入先: {tmp_path}" not in backend.prompts[-1].splitlines()


@pytest.mark.parametrize(
    ("label", "normalized"),
    [
        ("AWI投入前レビュー", "awi投入前レビュー"),
        ("impl-G1", "impl-g1"),
        (" wi-draft  review\n設計 ", "wi-draft-review-設計"),
        ("fix-unrequested_ui-k3", "fix-unrequested-ui-k3"),
        ("_wi__draft_ review_", "wi-draft-review"),
        ("a--b", "a--b"),
        ("_ ", ""),
        ("Ｂad", "Ｂad"),
        (None, None),
    ],
)
def test_normalize_start_label_lowers_ascii_and_joins_words(label: str | None, normalized: str | None) -> None:
    assert launch_requests.normalize_start_label(label) == normalized


def test_start_input_checks_carry_recorded_kind() -> None:
    def kind(check: Any, *args: Any, **kwargs: Any) -> str:
        with pytest.raises(StartInputError) as caught:
            check(*args, **kwargs)
        assert "うっかり防止" in caught.value.reason and "自分で進めて" in caught.value.reason
        return caught.value.kind

    assert kind(launch_requests.validate_start_inputs, "delegate", whole_contract_path="/c") == "missing_required"
    assert kind(launch_requests.validate_start_inputs, "explore", prompt="調べる", command="ls") == "other"
    assert kind(launch_requests.require_start_cwd) == "missing_required"
    assert kind(launch_requests.validate_start_label, "a--b") == "type_mismatch"
    assert kind(launch_requests.validate_model_type_for_mode, "explore", "execute") == "other"


def test_freeform_orchestrate_is_accepted_only_for_the_supervisor_launch(tmp_path: pathlib.Path) -> None:
    from agent_toolkit._atk.loop import supervisor

    arguments: dict[str, Any] = dict(supervisor.Supervisor(tmp_path / "supervisor", AsyncMock())._arguments())
    arguments = agents_server_tools.canonical_arguments(arguments)
    assert agents_server_tools.start_mode("start", arguments) == "delegate"
    arguments.pop("cwd")
    arguments.pop("claude_quota_override")
    launch_requests.validate_start_inputs("delegate", **arguments)
    for label in (None, "delegate", "audit"):
        with pytest.raises(StartInputError):
            launch_requests.validate_model_type_for_mode("delegate", "orchestrate", label=label)


@pytest.mark.parametrize(
    "guidance",
    [
        user_utterance.launch_for_uwi("20261226-115746-102.md"),
        user_utterance.launch_for_message("msg-1798259569842778503-circe-2092"),
    ],
)
def test_the_reply_delegate_command_has_an_accepted_label(guidance: str) -> None:
    label = guidance.partition("--label ")[2].split()[0]
    launch_requests.validate_start_label(label)


@pytest.mark.parametrize("with_documents", [False, True])
@pytest.mark.parametrize("with_record", [False, True])
@pytest.mark.parametrize("role", ["exec", "add-wi"])
def test_explicit_role_model_is_read_behind_inserted_materials(
    tmp_path: pathlib.Path, role: str, with_documents: bool, with_record: bool
) -> None:
    inputs = _observed_input_params(f"{role}.subagent.md", tmp_path)
    declared, prompt, _, _ = launch_requests.task_document_request(role, inputs)
    if with_documents:
        document = launch_requests.resolve_task_document_path(role)
        documents = startup_documents.compose(document, inputs) or startup_documents.render([document])
        prompt = launch_requests.with_startup_documents(prompt, f"{startup_documents.NOTICE}\n\n{documents}")
    if with_record:
        prompt = launch_requests.with_launcher_record(prompt, {"status": "missing"})
    session = SessionState(session_id="s", engine="codex", cwd=str(tmp_path), prompt=prompt)
    assert session.explicit_role_model is None
    for model_type, expected in ((declared, False), ("write", True)):
        session.model_type = model_type
        assert launch_requests.role_model_was_explicit(session) is expected, model_type


@pytest.mark.parametrize("role", ["exec", "add-wi"])
def test_unavailable_handoff_area_is_not_reported_as_missing_input(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    inputs = _observed_input_params(f"{role}.subagent.md", tmp_path)
    inputs.pop("引き継ぎ記録先", None)

    def unavailable(*_args: Any, **_kwargs: Any) -> pathlib.Path:
        raise managed_temp.ManagedTempError("一時領域を作れない", next_action="権限を確かめる")

    monkeypatch.setattr(managed_temp, "resolve_session_temp", unavailable)
    monkeypatch.setattr(managed_temp, "create_managed_temp", unavailable)
    with pytest.raises(ActionableError, match="作業記録先を用意できません") as failed:
        launch_requests.task_document_request(role, inputs)
    assert not isinstance(failed.value, LaunchInputError)
    assert "managed-temp" in failed.value.next_action
