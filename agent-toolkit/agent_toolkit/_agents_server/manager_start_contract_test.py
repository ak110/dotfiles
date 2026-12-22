"""公開startから候補切替、起動済みsessionの追送、taskの記録配送へつながる契約を検証する。"""

import asyncio
import datetime
import json
import os
import pathlib
import re
import sys
from typing import Any

import pytest

from agent_toolkit._agents_server import (
    agents_wait,
    backends,
    child_environment,
    codex,
    launch_prompts,
    launch_requests,
    manager,
    mcp_tools,
    record_paths,
    session_errors,
    shared_layout,
    state,
    status_file,
)
from agent_toolkit._agents_server.tool_descriptions import StartMode
from agent_toolkit._atk import config as atk_config
from agent_toolkit._atk import managed_temp
from agent_toolkit._common import (
    atomic_file,
    connection_limit,
    delegated_session,
    display_time,
    runtime_environment,
    session_registry,
    task_documents,
    unavailable_candidates,
)
from agent_toolkit._testing import agents_server_support
from agent_toolkit._testing.helpers import delivery_payload

pytestmark = pytest.mark.usefixtures("subscription_only_backend", "agents_server_isolation")


@pytest.mark.parametrize(
    ("role", "category"),
    [
        ("exec.subagent.md", "レーン担当"),
        ("exec.subagent.md", "CI修正担当"),
        ("add-wi.subagent.md", "レーン担当"),
    ],
)
@pytest.mark.asyncio
async def test_execute_default_uses_high_effort_for_codex(tmp_path, monkeypatch, role, category):
    async def check_plugin_commands(_cwd):
        return None

    monkeypatch.setattr(launch_requests, "check_plugin_commands", check_plugin_commands)
    monkeypatch.delenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", raising=False)
    async with manager.AgentsServerManager(None) as current:

        async def codex_candidate(stage, **_kwargs):
            assert stage == "execute"
            candidates = atk_config.parse_unresolved_model_candidates(stage)
            codex_candidates = [(engine, "test", effort) for engine, _, effort in candidates if engine == "codex"]
            return codex_candidates, {}, codex_candidates[0]

        agents_server_support.install_backend(current, "codex", ObservedBackend(current.sessions, "codex"))
        monkeypatch.setattr(current, "_startup_documents", lambda *_args: [])
        monkeypatch.setattr(current, "_resolve_start_candidates", codex_candidate)
        response = await current.start(
            "execute",
            "処理",
            str(tmp_path),
            startup_document=tmp_path / role,
            startup_inputs={"担当種別": category},
        )
        assert response["engine"] == "codex"
        assert current.sessions[response["session_id"]].effort == "medium"


@pytest.mark.parametrize("first_engine,selected_engine", [("codex", "claude"), ("claude", "codex")])
@pytest.mark.asyncio
async def test_advice_request_notice_follows_selected_candidate(tmp_path, first_engine, selected_engine):
    async with manager.AgentsServerManager(None, launcher_environment={"CODEX_THREAD_ID": "parent-session"}) as current:
        session_registry.publish(
            "parent-session",
            state=session_registry.PublicationState.PENDING_RUNNING,
            engine="codex",
            cwd=str(tmp_path),
            model="gpt-6-sol",
            effort="medium",
        )

        class Unavailable(ObservedBackend):
            async def start(self, *args: Any, **kwargs: Any) -> state.SessionState:
                self.prompts.append(args[0])
                raise backends.StartCandidateUnavailable("candidateDependencyUnavailable")

        unavailable = Unavailable(current.sessions, first_engine)
        selected = ObservedBackend(current.sessions, selected_engine)
        agents_server_support.install_backend(current, first_engine, unavailable)
        agents_server_support.install_backend(current, selected_engine, selected)
        response = await current.start(f"{first_engine}:test/medium,{selected_engine}:test/medium", "処理", str(tmp_path))
        marker = 'kind="advice-request"'
        assert (marker in unavailable.prompts[0]) is (first_engine != "codex")
        assert (marker in selected.prompts[0]) is (selected_engine != "codex")
        completion = "許可された次の操作があるなら提案で止めず"
        assert (completion in selected.prompts[0]) is (selected_engine == "codex")
        assert response["engine"] == selected_engine
        if selected_engine != "codex":
            assert launch_prompts.ADVICE_REQUEST_NOTICE in selected.prompts[0]


@pytest.mark.parametrize("engine", ["claude", "codex"])
@pytest.mark.asyncio
async def test_focused_reading_notice_reaches_only_research_roles_on_claude(tmp_path, engine):
    roles = sorted((launch_prompts.PLUGIN_ROOT / "skills/delegate/roles").glob("*.subagent.md"))
    received = {}
    async with manager.AgentsServerManager(None, launcher_environment={}) as current:
        backend = ObservedBackend(current.sessions, engine)
        agents_server_support.install_backend(current, engine, backend)
        for prompt in (*map(task_documents.task_prompt_header, roles), "処理"):
            await current.start(f"{engine}:test/medium", prompt, str(tmp_path))
            received[prompt] = backend.prompts[-1]

    noticed = {prompt for prompt, body in received.items() if launch_prompts.FOCUSED_READING_NOTICE in body}
    expected = {"add-wi", "process-loop-audit", "reader-fit-review", "uwi-question-review", "wi-draft-review"}
    assert noticed == {
        task_documents.task_prompt_header(role)
        for role in roles
        if engine == "claude" and role.name.removesuffix(".subagent.md") in expected
    }
    assert len(noticed) == (len(expected) if engine == "claude" else 0)
    assert all(received[prompt].split("\n", 1)[1].startswith(launch_prompts.FOCUSED_READING_NOTICE) for prompt in noticed)
    assert all(delivery_payload(received[prompt]).startswith(prompt) for prompt in noticed)


@pytest.mark.parametrize("engine", ["claude", "codex"])
@pytest.mark.asyncio
async def test_launcher_model_reads_latest_record_without_effort(tmp_path, monkeypatch, engine):
    record = tmp_path / "parent.jsonl"
    entries = (
        [{"type": "assistant", "message": {"model": model}} for model in ("claude-opus-5", "claude-fable-5", "<synthetic>")]
        if engine == "claude"
        else [{"type": "turn_context", "payload": {"model": model}} for model in ("gpt-6-sol", "gpt-6-astra")]
    )
    record.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")
    async with manager.AgentsServerManager(None, launcher_environment={"CODEX_THREAD_ID": "parent-session"}) as current:
        monkeypatch.setattr(
            record_paths, "find_session_record", lambda *_a, **_k: record_paths.SessionRecord(engine, (record,))
        )
        assert current.launcher_model() == (engine, "claude-fable-5" if engine == "claude" else "gpt-6-astra")
        session_registry.publish(
            "parent-session",
            state=session_registry.PublicationState.PENDING_RUNNING,
            engine="codex",
            cwd=str(tmp_path),
            model="gpt-6-luna",
            effort="medium",
        )
        assert current.launcher_model() == ("codex", "gpt-6-luna")


@pytest.mark.asyncio
async def test_launcher_model_reads_only_the_end_of_a_growing_record(tmp_path, monkeypatch):
    record = tmp_path / "parent.jsonl"
    latest = json.dumps({"type": "assistant", "message": {"model": "claude-fable-5"}})
    record.write_text("読まない古い行\n" + latest + "\n" + '{"type": "user"}\n' + latest[:20], encoding="utf-8")
    async with manager.AgentsServerManager(None, launcher_environment={"CODEX_THREAD_ID": "parent-session"}) as current:
        monkeypatch.setattr(
            record_paths, "find_session_record", lambda *_a, **_k: record_paths.SessionRecord("claude", (record,))
        )
        assert current.launcher_model() == ("claude", "claude-fable-5")


@pytest.mark.asyncio
async def test_unreadable_launcher_record_warning_names_failed_path(tmp_path, monkeypatch, caplog):
    """記録の探索が読取で失敗した場合、警告は例外が保持する探索対象のパスを次の確認先として示す。"""
    denied = tmp_path / "projects" / "denied"

    def find_record(*_args: Any, **_kwargs: Any) -> None:
        raise PermissionError(13, "Permission denied", str(denied))

    async with manager.AgentsServerManager(None, launcher_environment={"CODEX_THREAD_ID": "parent-session"}) as current:
        monkeypatch.setattr(record_paths, "find_session_record", find_record)
        with caplog.at_level("WARNING"):
            context = current.launcher_record_context()
    assert context["status"] == "unreadable"
    messages = [record.getMessage() for record in caplog.records if "委譲元の記録" in record.getMessage()]
    assert len(messages) == 1
    assert str(denied) in messages[0]
    assert "atk agents logs" not in messages[0]


class _WindowsAccessDenied(PermissionError):
    """Windowsの`os.replace`が返すWinError 5と同じ識別値を持つ置換拒否。"""

    winerror = 5


class ObservedBackend(agents_server_support.FakeBackend):
    async def start(self, *args: Any, **kwargs: Any) -> state.SessionState:
        session = await super().start(*args, **kwargs)
        session.observe_model_output()
        session.publish_registry = True
        return session


@pytest.mark.parametrize("mode", ("explore", "delegate", "write"))
@pytest.mark.asyncio
async def test_freeform_start_appends_result_guidance_only_to_delivery(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, mode: StartMode
) -> None:
    for setting in ("CHORES_FAST", "CHORES", "WRITE"):
        monkeypatch.setenv(f"AGENT_TOOLKIT_CONFIG_{setting}_MODEL", "claude:test/medium")
    request = "原稿を確認する。\n未確認の点を挙げる。"
    async with manager.AgentsServerManager(None) as current:
        backend = ObservedBackend(current.sessions, "claude")
        agents_server_support.install_backend(current, "claude", backend)
        monkeypatch.setattr(mcp_tools, "_MANAGER", current)
        if mode == "delegate":
            whole_contract = tmp_path / "work-contract.md"
            whole_contract.write_text("目的: 原稿を確認する。\n", encoding="utf-8")
            started = await mcp_tools.start(
                cwd=str(tmp_path), mode=mode, prompt=request, model_type="chores", whole_contract_path=str(whole_contract)
            )
        else:
            started = await mcp_tools.start(cwd=str(tmp_path), mode=mode, prompt=request)

        session = current.sessions[started["session_id"]]
        assert session.launch_kind == mode
        assert session.prompt.startswith(request + "\n\n")
        delivered = delivery_payload(backend.prompts[0])
        original, heading, guidance = delivered.partition("\n\n初回依頼の返却書式:\n")
        assert original == session.prompt
        assert heading
        assert "状態: completed" in guidance.splitlines()
        assert "続行できない区分: <所定の区分>\n続行できない理由: <不足する前提と再開条件>" in guidance
        assert guidance.endswith("\n待機中: <実行識別子>")

        contract = delegated_session.prompt_own_contract_path(session.prompt, managed_temp.temp_root_path())
        assert contract is not None
        assert contract.with_name("startup-request.md").read_text(encoding="utf-8") == request + "\n"


class UnavailableProbeBackend(agents_server_support.FakeBackend):
    probe_calls = 0

    async def start(self, *args: Any, **kwargs: Any) -> state.SessionState:
        del args, kwargs
        self.probe_calls += 1
        raise backends.StartCandidateUnavailable("candidateDependencyUnavailable")


@pytest.mark.parametrize("mcp_diagnostic", ["MCP接続を回復中: agents_server", "MCP接続を回復できない: agents_server"])
@pytest.mark.asyncio
async def test_public_start_keeps_connection_and_mcp_diagnostics(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, mcp_diagnostic: str
) -> None:

    class DiagnosticBackend(ObservedBackend):
        async def start(self, *args: Any, **kwargs: Any) -> state.SessionState:
            session = await super().start(*args, **kwargs)
            session.claude_connection_diagnostics = ("接続設定の診断",)
            session.claude_mcp_diagnostics = (mcp_diagnostic,)
            return session

    async with manager.AgentsServerManager(None) as current:
        agents_server_support.install_backend(current, "claude", DiagnosticBackend(current.sessions, "claude"))
        monkeypatch.setattr(mcp_tools, "_MANAGER", current)
        response = await mcp_tools.start(
            mode="delegate",
            cwd=str(tmp_path),
            prompt="処理",
            model_type="claude:test/medium",
            model_override="user_instruction",
        )
        assert response["warnings"][:2] == ["接続設定の診断", mcp_diagnostic]
        assert len(response["warnings"]) == 3 and response["warnings"][2]["scope"] == "model-override"


@pytest.mark.parametrize("engine", ["claude", "codex"])
@pytest.mark.parametrize("mismatched_runtime", [False, True])
@pytest.mark.asyncio
async def test_public_start_classifies_dependency_import_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, engine: str, mismatched_runtime: bool
) -> None:
    """Claude依存の読込失敗を次候補へ接続し、実行系の不一致を診断し、他engineの例外境界を保つ。"""
    async with manager.AgentsServerManager(None) as current:

        class MissingDependency(agents_server_support.FakeBackend):
            calls = 0

            async def start(self, *_args: Any, **_kwargs: Any) -> state.SessionState:
                self.calls += 1
                raise ModuleNotFoundError("No module named 'claude_agent_sdk'", name="claude_agent_sdk")

        next_engine = "codex" if engine == "claude" else "claude"
        unavailable = MissingDependency(current.sessions, engine)
        selected = ObservedBackend(current.sessions, next_engine)
        agents_server_support.install_backend(current, engine, unavailable)
        agents_server_support.install_backend(current, next_engine, selected)
        monkeypatch.setattr(mcp_tools, "_MANAGER", current)
        models = {"codex": "codex:gpt-6-sol/medium", "claude": "claude:test/medium"}
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REVIEW_MODEL", f"{models[engine]},{models[next_engine]}")
        if mismatched_runtime:
            environment = tmp_path / "recreated-venv"
            environment.mkdir()
            (environment / "pyvenv.cfg").write_text("version_info = 99.1.0\n", encoding="utf-8")
            monkeypatch.setattr(sys, "prefix", str(environment))
        if engine == "codex":
            with pytest.raises(ModuleNotFoundError):
                await mcp_tools.start(mode="delegate", cwd=str(tmp_path), prompt="処理", model_type="review")
            assert not selected.start_calls and not current.sessions
        else:
            response = await mcp_tools.start(mode="delegate", cwd=str(tmp_path), prompt="処理", model_type="review")
            assert response["session_id"] == "codex-session"
            assert len(selected.start_calls) == 1
            assert "claude-session" not in current.sessions
            reason = response["excluded_candidates"][0]["reason"]
            assert "claude_agent_sdk" in reason and "ホストを再読み込み" in reason
            if mismatched_runtime:
                assert "仮想環境のPython=99.1.0" in reason and "一致しません" in reason
        assert unavailable.calls == 1


@pytest.mark.asyncio
async def test_start_advances_only_for_confirmed_prelaunch_candidate_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with manager.AgentsServerManager(None) as first:
        probe = UnavailableProbeBackend(first.sessions, "codex")
        selected = ObservedBackend(first.sessions, "claude")
        agents_server_support.install_backend(first, "codex", probe)
        agents_server_support.install_backend(first, "claude", selected)
        monkeypatch.setattr(mcp_tools, "_MANAGER", first)
        candidates = "codex:gpt-6-sol/medium,claude:test/medium"
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_FAST_MODEL", candidates)
        response = await mcp_tools.start(mode="explore", cwd=str(tmp_path), prompt="調査", model_type="chores_fast")
        assert response["session_id"] == "claude-session"
        assert response["excluded_candidates"][0]["reason"] == "candidateDependencyUnavailable"
        assert probe.probe_calls == 1
        assert not probe.start_calls
        assert len(selected.start_calls) == 1
        assert unavailable_candidates.load_unavailable_candidates(
            "chores_fast", "explore", now=datetime.datetime.now(datetime.UTC)
        )

        async with manager.AgentsServerManager(None) as second:
            second_probe = UnavailableProbeBackend(second.sessions, "codex")
            second_selected = ObservedBackend(second.sessions, "claude")
            agents_server_support.install_backend(second, "codex", second_probe)
            agents_server_support.install_backend(second, "claude", second_selected)
            monkeypatch.setattr(mcp_tools, "_MANAGER", second)
            repeated = await mcp_tools.start(mode="explore", cwd=str(tmp_path), prompt="再調査", model_type="chores_fast")
            assert repeated["session_id"] == "claude-session"
            assert not second_probe.start_calls
            assert second_probe.probe_calls == 0
            assert len(second_selected.start_calls) == 1


@pytest.mark.asyncio
async def test_engine_dependency_exhaustion_is_request_local(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with manager.AgentsServerManager(None) as current:

        class DependencyUnavailable(ObservedBackend):
            calls = 0

            async def start(self, *_args: Any, **_kwargs: Any) -> state.SessionState:
                self.calls += 1
                raise backends.StartCandidateUnavailable("dependencyUnavailable", scope="launch_engine")

        probe = DependencyUnavailable(current.sessions, "codex")
        agents_server_support.install_backend(current, "codex", probe)
        monkeypatch.setattr(mcp_tools, "_MANAGER", current)
        candidates = "codex:gpt-6-sol/medium,codex:gpt-6-astra/high"
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_FAST_MODEL", candidates)
        with pytest.raises(session_errors.ActionableRuntimeError) as raised:
            await mcp_tools.start(mode="explore", cwd=str(tmp_path), prompt="調査", model_type="chores_fast")
        message = str(raised.value)
        assert "no available model candidates" in message
        assert message.count("dependencyUnavailable") == 2
        assert raised.value.next_action
        assert probe.calls == 1
        assert not current.sessions
        assert not unavailable_candidates.load_unavailable_candidates(
            "chores_fast", "explore", now=datetime.datetime.now(datetime.UTC)
        )


async def _start_chores_task(cwd: pathlib.Path) -> dict[str, Any]:
    return await mcp_tools.start(
        cwd=str(cwd),
        subagent_md_path="add-wi",
        extra_params={
            "投入する要求": "request=github.com/example/repository=awi=起動候補の試験",
            "引き継ぎ記録先": str(cwd / "handoff.md"),
        },
    )


@pytest.mark.asyncio
async def test_prelaunch_candidate_exhaustion(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """全候補が型付きの事前判定で不成立のとき、候補ごとの理由と次の操作を公開startの失敗で返す。"""
    monkeypatch.setenv(atk_config._config_env_name("codex_payg_provider"), "unused-payg")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "0")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_WEEKLY_BUDGET_USD", "0")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_MODEL", "codex:gpt-6-sol/medium,claude:test/medium")
    async with manager.AgentsServerManager(None) as current:
        probes = {engine: UnavailableProbeBackend(current.sessions, engine) for engine in ("codex", "claude")}
        for engine, probe in probes.items():
            agents_server_support.install_backend(current, engine, probe)
        monkeypatch.setattr(mcp_tools, "_MANAGER", current)
        with pytest.raises(session_errors.ActionableRuntimeError) as raised:
            await _start_chores_task(tmp_path)
        message = agents_server_support._actionable_message(raised.value)
        assert "no available model candidates" in message
        assert message.count("candidateDependencyUnavailable") == 2
        assert all(model in message for model in ("gpt-6-sol", "test"))
        assert [probe.probe_calls for probe in probes.values()] == [1, 1]
        assert not current.sessions
        assert all(not probe.start_calls for probe in probes.values())
        recorded = unavailable_candidates.load_unavailable_candidates(
            "chores", "delegate", now=datetime.datetime.now(datetime.UTC)
        )
        assert set(recorded.values()) == {"candidateDependencyUnavailable"}
        assert {candidate[0] for candidate in recorded} == {"codex", "claude"}


class _UsageLimitedCodexClient(agents_server_support.FakeCodexClient):
    """ChatGPT認証のサブスクリプションが週次の利用上限で通常利用できない状態を返す。"""

    async def request(self, method: str, params: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        if method == "model/list":
            self.requests.append((method, params or {}))
            return {"data": [{"model": "gpt-6-sol", "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]}]}
        if method == "account/read":
            self.requests.append((method, params or {}))
            return {"account": {"type": "chatgpt"}, "workspaceRouting": {"chatgptAccountId": "fixture"}}
        if method == "account/rateLimits/read":
            self.requests.append((method, params or {}))
            return {
                "accountId": "fixture",
                "ordinaryUsageAllowed": False,
                "rateLimits": {"primary": {"usedPercent": 100, "resetsAt": 2000000000, "windowDurationMins": 10080}},
            }
        return await super().request(method, params, **kwargs)


@pytest.mark.asyncio
async def test_codex_usage_limit_without_connection_advances_to_next_engine(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codexが利用上限で試す接続先を持たない起動は、次のengineの候補で起動し、除外の理由と解除予定を応答へ載せる。"""
    monkeypatch.setenv(atk_config._config_env_name("codex_payg_provider"), "unused-payg")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "0")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_WEEKLY_BUDGET_USD", "0")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_MODEL", "codex:gpt-6-sol/medium,claude:test/medium")

    async def no_reserve_check(_model_type: str | None, *, direct: bool = False) -> None:
        return None

    # 利用上限の観測は常に記録されるため、週次の取り置きが先に止めず、利用上限の除外理由を確かめる。 pyfltr: allow-comment
    monkeypatch.setattr("agent_toolkit._agents_server.codex_weekly_reserve.check_start", no_reserve_check)
    clients: list[_UsageLimitedCodexClient] = []
    for _ in range(2):
        async with manager.AgentsServerManager(None) as current, codex.AppServerManager(current.sessions) as limited:
            client = _UsageLimitedCodexClient()
            clients.append(client)

            async def ensure_client(*_args: Any, _client: _UsageLimitedCodexClient = client, **_kwargs: Any) -> Any:
                return _client

            monkeypatch.setattr(limited, "_ensure_client", ensure_client)
            selected = ObservedBackend(current.sessions, "claude")
            agents_server_support.install_backend(current, "codex", limited)
            agents_server_support.install_backend(current, "claude", selected)
            monkeypatch.setattr(mcp_tools, "_MANAGER", current)
            response = await _start_chores_task(tmp_path)
            assert response["session_id"] == "claude-session" and response["engine"] == "claude"
            excluded = response["excluded_candidates"]
            assert [item["engine"] for item in excluded] == ["codex"]
            reason = excluded[0]["reason"]
            assert "利用上限" in reason and "上限種別=seven_day" in reason
            assert f"解除予定={display_time.format_display_time(2_000_000_000)}" in reason
            assert "他に利用可能なCodex接続先が無い" in reason
            assert len(selected.start_calls) == 1
    quota_checks = ["model/list", "config/read", "account/read", "account/rateLimits/read"]
    for client in clients:
        assert [method for method, _ in client.requests] == quota_checks


@pytest.mark.asyncio
async def test_started_session_survives_projection_failure(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """表示保存の継続失敗後も、公開応答のIDを同じsend_messageへ使える。"""
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_MODEL", "claude:test/medium")
    writer = status_file.StatusFileWriter(
        {},
        status_file.StatusFileIdentity("root-session", "root.json", "parent-thread"),
        state_root=tmp_path,
        aggregate_seconds=0,
    )
    async with manager.AgentsServerManager(writer) as current:
        backend = ObservedBackend(current.sessions, "claude")
        agents_server_support.install_backend(current, "claude", backend)
        monkeypatch.setattr(mcp_tools, "_MANAGER", current)
        writer.activate()
        original_write = status_file.atomic_write

        def reject_projection(path: pathlib.Path, content: str, **kwargs: Any) -> None:
            if path == writer.path:
                error = _WindowsAccessDenied(13, "表示ファイルの置換を拒否", str(path))
                raise error
            original_write(path, content, **kwargs)

        monkeypatch.setattr(status_file, "atomic_write", reject_projection)
        try:
            started = await mcp_tools.start(mode="delegate", cwd=str(tmp_path), prompt="処理", model_type="chores")
            assert started["session_id"] == "claude-session"
            assert started["persistence_warnings"]
            registered = session_registry.resolve(started["session_id"])
            assert registered.state == session_registry.Resolution.RUNNING
            assert registered.resume_info is not None
            assert registered.resume_info.cwd == str(tmp_path)
            record = json.loads(
                (session_registry.registry_directory() / f"{started['session_id']}.json").read_text(encoding="utf-8")
            )
            assert record["launcher_session_id"] == "parent-thread"
            sent = await mcp_tools.send_message(started["session_id"], "続ける")
            assert sent["delivery"] == "steered"
            assert backend.send_calls == 1
            assert len(backend.start_calls) == 1
        finally:
            monkeypatch.setattr(status_file, "atomic_write", original_write)
            await current.close()


@pytest.mark.parametrize("engine", ("claude", "codex", "agy"))
@pytest.mark.asyncio
async def test_registration_failure_keeps_started_session_and_recovers_on_flush(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    """開始後の登録保存だけが失敗してもIDを返し、既存flushで同じ登録を復旧する。"""
    model = "gpt-6-sol" if engine == "codex" else "test"
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_MODEL", f"{engine}:{model}/medium")
    writer = status_file.StatusFileWriter(
        {},
        status_file.StatusFileIdentity("root-session", "root.json", "parent-thread"),
        state_root=tmp_path,
        aggregate_seconds=0,
    )
    async with manager.AgentsServerManager(writer) as current:
        backend = ObservedBackend(current.sessions, engine)
        agents_server_support.install_backend(current, engine, backend)
        monkeypatch.setattr(mcp_tools, "_MANAGER", current)
        writer.activate()
        original_publish = session_registry.publish

        def refuse(*_args: Any, **_kwargs: Any) -> None:
            raise PermissionError("登録簿の置換を拒否")

        monkeypatch.setattr(session_registry, "publish", refuse)
        try:
            started = await mcp_tools.start(mode="delegate", cwd=str(tmp_path), prompt="処理", model_type="chores")
            assert started["session_id"] == f"{engine}-session"
            assert any(warning["scope"] == "registration" for warning in started["persistence_warnings"])
            monkeypatch.setattr(session_registry, "publish", original_publish)
            writer.flush()
            resolution = session_registry.resolve(started["session_id"])
            assert resolution.state == session_registry.Resolution.RUNNING
            assert resolution.resume_info is not None and resolution.resume_info.cwd == str(tmp_path)
            assert len(backend.start_calls) == 1
        finally:
            monkeypatch.setattr(session_registry, "publish", original_publish)
            await current.close()


@pytest.mark.asyncio
async def test_prelaunch_save_failure_does_not_register_an_unstarted_backend(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with manager.AgentsServerManager(None) as current:

        class RejectedBeforeStart(agents_server_support.FakeBackend):
            async def start(self, *_args: Any, **_kwargs: Any) -> state.SessionState:
                raise PermissionError("起動前の保存が不成立")

        backend = RejectedBeforeStart(current.sessions, "claude")
        agents_server_support.install_backend(current, "claude", backend)
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_MODEL", "claude:test/medium")
        monkeypatch.setattr(mcp_tools, "_MANAGER", current)
        with pytest.raises(PermissionError):
            await mcp_tools.start(mode="delegate", cwd=str(tmp_path), prompt="処理", model_type="chores")
        assert not current.sessions
        assert not backend.start_calls


class ReplaceRefusal:
    """指定先への置換だけを、Windowsの継続するアクセス拒否として共通保存の置換段階で失敗させる。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, destination: pathlib.Path) -> None:
        self.destination = destination
        self.active = True
        self.attempts: list[tuple[str, str]] = []
        self._original = os.replace
        monkeypatch.setattr(atomic_file.os, "replace", self._replace)

    def _replace(self, source: Any, target: Any) -> None:
        if not self.active or pathlib.Path(target) != self.destination:
            self._original(source, target)
            return
        self.attempts.append((str(source), str(target)))
        error = _WindowsAccessDenied(13, "アクセスが拒否されました", str(source), None, str(target))
        raise error


class TerminalBeforeResponseBackend(ObservedBackend):
    async def start(self, *args: Any, **kwargs: Any) -> state.SessionState:
        session = await super().start(*args, **kwargs)
        session.status = "completed"
        session.agent_message = "応答前に終えた報告"
        session.record_turn_completed()
        session.touch()
        return session


@pytest.mark.parametrize(
    ("file_name", "host_session_id"), (("root.json", "parent-thread"), ("delegate-host.json", "delegate-host"))
)
@pytest.mark.parametrize("terminal_before_response", (False, True))
@pytest.mark.asyncio
async def test_nested_and_early_terminal_start_preserves_registration(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    file_name: str,
    host_session_id: str,
    terminal_before_response: bool,
) -> None:
    """表示射影を一度も保存できない書込主体でも、起動結果・待機登録・終了本文の回収が同じsessionへ届く。

    root以外の書込主体（入れ子の委譲）と、応答前に終了したsessionの双方で、
    公開応答のID・cwd・委譲元と、CLI待機の登録と終了時の結果を表示ファイルから独立して扱えることを確かめる。
    """
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_MODEL", "claude:test/medium")
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    writer = status_file.StatusFileWriter(
        {},
        status_file.StatusFileIdentity("root-session", file_name, host_session_id),
        state_root=tmp_path,
        aggregate_seconds=0,
    )
    async with manager.AgentsServerManager(writer) as current:
        backend_type = TerminalBeforeResponseBackend if terminal_before_response else ObservedBackend
        backend = backend_type(current.sessions, "claude")
        agents_server_support.install_backend(current, "claude", backend)
        monkeypatch.setattr(mcp_tools, "_MANAGER", current)
        writer.activate()
        writer.path.unlink(missing_ok=True)
        refusal = ReplaceRefusal(monkeypatch, writer.path)
        try:
            started = await mcp_tools.start(mode="delegate", cwd=str(tmp_path), prompt="処理", model_type="chores")
            session_id = started["session_id"]
            assert started["status"] == ("completed" if terminal_before_response else "running")
            assert started["root_session_id"] == "root-session"
            assert {warning["scope"] for warning in started["persistence_warnings"]} == {"projection"}
            assert "同じ`session_id`" in started["next_action"]
            assert refusal.attempts and not writer.path.exists()

            record = json.loads((session_registry.registry_directory() / f"{session_id}.json").read_text(encoding="utf-8"))
            assert record["launcher_session_id"] == host_session_id
            resolution = session_registry.resolve(session_id)
            assert resolution.resume_info is not None and resolution.resume_info.cwd == str(tmp_path)
            assert (shared_layout.wait_targets_directory("root-session", file_name, tmp_path) / f"{session_id}.json").is_file()

            if not terminal_before_response:
                agents_server_support._complete(current.sessions[session_id], message="起動後に終えた報告")
            with pytest.raises(status_file.ProjectionWriteError):
                writer.flush()
            assert not writer.path.exists()

            environment = {"CLAUDE_CODE_SESSION_ID": "root-session"}
            if file_name != "root.json":
                environment["AGENT_TOOLKIT_STATUS_HOST_SESSION"] = host_session_id
            capsys.readouterr()
            code = agents_wait.wait_for_result(environment=environment, state_root=tmp_path)
            rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
            assert code == 0
            assert [(row["session_id"], row["status"]) for row in rows] == [(session_id, "completed")]
            expected = "応答前に終えた報告" if terminal_before_response else "起動後に終えた報告"
            assert expected in json.dumps(rows, ensure_ascii=False)
            assert len(backend.start_calls) == 1
        finally:
            refusal.active = False
            await current.close()


@pytest.mark.asyncio
async def test_close_during_projection_failure_still_releases_writer(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """終了時の表示保存が失敗しても、終了時の結果を残したうえで書込主体の後始末まで進む。"""
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CHORES_MODEL", "claude:test/medium")
    writer = status_file.StatusFileWriter(
        {},
        status_file.StatusFileIdentity("root-session", "root.json", "parent-thread"),
        state_root=tmp_path,
        aggregate_seconds=0,
    )
    async with manager.AgentsServerManager(writer) as current:
        agents_server_support.install_backend(current, "claude", ObservedBackend(current.sessions, "claude"))
        monkeypatch.setattr(mcp_tools, "_MANAGER", current)
        writer.activate()
        refusal = ReplaceRefusal(monkeypatch, writer.path)
        started = await mcp_tools.start(mode="delegate", cwd=str(tmp_path), prompt="処理", model_type="chores")
        close_error: OSError | None = None
        try:
            await current.close()
        except OSError as error:
            close_error = error
        finally:
            refusal.active = False
        released = writer.schedule not in state._TOUCH_LISTENERS
        if close_error is not None or not released:
            await current.close()
        result = shared_layout.results_directory("root-session", tmp_path) / f"{started['session_id']}.json"
        assert json.loads(result.read_text(encoding="utf-8"))["status"] == "interrupted"
        assert close_error is None
        assert released


@pytest.mark.parametrize("engine", ("claude", "codex"))
@pytest.mark.parametrize("record_count", (0, 1, 2))
@pytest.mark.asyncio
async def test_task_start_delivers_launcher_record_without_manual_input(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, engine: str, record_count: int
) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_EXECUTE_MODEL", "claude:test/medium")
    monkeypatch.setenv("CODEX_THREAD_ID", "direct-parent")
    async with manager.AgentsServerManager(None) as current:
        backend = ObservedBackend(current.sessions, "claude")
        agents_server_support.install_backend(current, "claude", backend)
        monkeypatch.setattr(mcp_tools, "_MANAGER", current)
        monkeypatch.delenv("CODEX_THREAD_ID")
        paths = tuple(tmp_path / f"record-{index}.jsonl" for index in range(record_count))
        for path in paths:
            path.write_text("{}\n", encoding="utf-8")
        found = record_paths.SessionRecord(engine, paths) if paths else None
        monkeypatch.setattr(record_paths, "find_session_record", lambda _session_id, **_kwargs: found)
        role = launch_requests.resolve_task_document_path("add-wi")
        started = await mcp_tools.start(
            cwd=str(tmp_path),
            subagent_md_path=str(role),
            extra_params={
                "投入する要求": "request=github.com/example/repository=awi=記録の取得",
                "引き継ぎ記録先": str(tmp_path / "handoff.md"),
            },
        )
        session = current.sessions[started["session_id"]]
        assert session.launch_kind == "delegate"
        assert session.task_role == role.name
        assert "初回依頼の返却書式:" not in delivery_payload(backend.prompts[0])
        match = re.search(
            r'<atk-auto source="agents-server" kind="launcher-record">\n(.*?)\n</atk-auto>',
            backend.prompts[0],
            re.DOTALL,
        )
        assert match is not None
        delivered = json.loads(match[1])
        assert delivered["launcher_session_id"] == "direct-parent"
        assert delivered["status"] == ("missing" if record_count == 0 else "resolved" if record_count == 1 else "ambiguous")
        if record_count == 1:
            assert delivered["record_engine"] == engine
            assert delivered["record_path"] == str(paths[0])
        else:
            assert "record_path" not in delivered


@pytest.mark.asyncio
async def test_connection_limit_filters_parent_and_grandchild_without_affecting_other_conversation(tmp_path):
    async def start(environment, candidates, expected):
        with runtime_environment.bind(runtime_environment.CallerContext(environment, tmp_path)):
            async with manager.AgentsServerManager(None) as current:
                for engine in ("codex", "claude"):
                    agents_server_support.install_backend(current, engine, ObservedBackend(current.sessions, engine))
                response = await current.start(candidates, "隔離した委譲", str(tmp_path))
                assert response["engine"] == expected
                return child_environment.inherited()

    original = dict(os.environ)
    restricted = {**original, connection_limit.ENV: "claude:subscription"}
    selection = "codex:test/medium,claude:test/medium"
    child, other = await asyncio.gather(
        start(restricted, selection, "claude"),
        start(original, selection, "codex"),
    )
    assert connection_limit.ENV not in other
    assert child[connection_limit.ENV] == "claude:subscription"
    await start(child, selection, "claude")
    with pytest.raises(ValueError, match="一致する起動候補がありません"):
        await start(child, "codex:test/medium", "codex")
