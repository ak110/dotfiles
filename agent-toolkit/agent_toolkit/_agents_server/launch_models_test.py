import datetime
import time

import pytest

from agent_toolkit._agents_server import engine_availability, gemini, launch_models, manager
from agent_toolkit._atk import (
    codex_connection,
    config_resolution,
    config_settings,
    config_stage_models,
    payg_launch,
    usage_control,
    usage_materials,
)
from agent_toolkit._common import codex_models, model_catalog, stop_reasons, usage_settings
from agent_toolkit._testing.agents_server_support import FakeBackend, UnavailableStartBackend, _complete, _install_backend

pytestmark = pytest.mark.usefixtures("agents_server_isolation", "subscription_only_backend")


@pytest.mark.parametrize("last", ["subscription", "credits"])
@pytest.mark.asyncio
async def test_agy_reselection_stops_at_the_first_revisited_connection(monkeypatch, last):
    order = iter(("subscription", "credits", last))

    def select(*_):
        return next(order, None) or pytest.fail("再訪後も接続の選び直しが続いた")

    monkeypatch.setattr(launch_models, "connection", select)
    candidate = ("agy", "gemini-4-neon", "medium")
    models = launch_models.LaunchModels("execute", explicit=True)
    attempts = models.attempts([candidate], "all", {}, set(), lambda _: pytest.fail("unexpected backend"))
    assert [item async for item in attempts] == [(0, candidate, candidate, config_stage_models.connection_scope("agy", last))]


@pytest.mark.asyncio
@pytest.mark.parametrize(("origin", "expected"), [("decision", "agy"), ("user", "claude"), ("explicit", "claude")])
async def test_only_automatic_choice_can_downgrade(monkeypatch, tmp_path, origin, expected):
    monkeypatch.setattr(
        config_resolution,
        "stage_model_candidates",
        lambda stage, **_kwargs: ("agy:gemini-4-neon/medium,claude:opus/medium", origin),
    )
    monkeypatch.setitem(config_stage_models.MODEL_CATALOGS, "agy", lambda: {"gemini-helium": ["medium"]})
    async with manager.AgentsServerManager() as owner:
        agy = FakeBackend(owner.sessions, "agy")
        _install_backend(owner, "agy", agy)
        _install_backend(owner, "claude", FakeBackend(owner.sessions, "claude"))
        result = await owner.start("execute", "調査", str(tmp_path))
        assert result["engine"] == expected
        assert agy.start_calls == ([("gemini-helium", "medium", "delegate")] if expected == "agy" else [])


@pytest.mark.asyncio
async def test_default_and_empty_product(monkeypatch, tmp_path):
    monkeypatch.setitem(config_settings.MODEL_DEFAULTS, "write_model", "agy:gemini-4-neon/medium")
    monkeypatch.setattr(
        config_resolution, "stage_model_candidates", lambda stage, **_kwargs: ("agy:gemini-4-neon/medium", "initial")
    )
    monkeypatch.setitem(config_stage_models.MODEL_CATALOGS, "agy", lambda: {"gemini-helium": ["medium"]})
    async with manager.AgentsServerManager() as owner:
        agy = FakeBackend(owner.sessions, "agy")
        _install_backend(owner, "agy", agy)
        _install_backend(owner, "claude", FakeBackend(owner.sessions, "claude"))
        result = await owner.start("write", "執筆", str(tmp_path))
        assert result["model"] == "gemini-helium"
        monkeypatch.setattr(
            config_resolution,
            "stage_model_candidates",
            lambda stage, **_kwargs: ("agy:gemini-4-neon/medium,claude:opus/medium", "decision"),
        )
        monkeypatch.setitem(config_stage_models.MODEL_CATALOGS, "agy", lambda: {"other": None})
        result = await owner.start("execute", "調査", str(tmp_path))
        assert result["engine"] == "claude"
        assert len(agy.start_calls) == 1


@pytest.mark.asyncio
async def test_metered_provider_catalog_returns_to_newest(monkeypatch, tmp_path):
    monkeypatch.setattr(
        config_resolution, "stage_model_candidates", lambda stage, **_kwargs: ("codex:gpt-7-astra/medium", "decision")
    )
    monkeypatch.setattr(config_resolution, "prefer_metered", lambda *args: True)
    monkeypatch.setattr(payg_launch, "available", lambda *args: True)
    monkeypatch.setattr(config_stage_models, "reference", lambda engine, kind: "metered")
    monkeypatch.setattr(codex_connection, "configured_provider", lambda kind: "metered")
    names = ["gpt-6-astra", "gpt-6.1-astra", "gpt-8-sol"]
    commands = []

    def catalog(command, *, environment):
        commands.append(command)
        return [{"model": name, "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]} for name in names]

    monkeypatch.setattr(codex_models, "list_models_at", catalog)
    async with manager.AgentsServerManager() as owner:
        backend = FakeBackend(owner.sessions, "codex")
        _install_backend(owner, "codex", backend)
        first = await owner.start("execute", "調査", str(tmp_path))
        assert first["model"] == "gpt-6.1-astra"
        names.append("gpt-7-astra")
        now = time.time()
        monkeypatch.setattr(model_catalog.time, "time", lambda: now + 3601)
        second = await owner.start("execute", "再開", str(tmp_path))
        assert second["model"] == "gpt-7-astra"
        assert len(commands) == 2 and all('model_provider="metered"' in command for command in commands)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("engine", "error"),
    [
        ("codex", {"message": '{"error":{"param":"model"}}', "codexErrorInfo": "other"}),
        ("agy", {"message": "unknown model: missing"}),
        ("claude", {"apiErrorStatus": 404, "message": "not_found_error: model: missing"}),
    ],
)
async def test_rejection_crosses_stage_not_account_or_payment(tmp_path, monkeypatch, engine, error):
    identity = {"account": "alice"}
    monkeypatch.setattr(usage_settings, "read_metadata", lambda _: identity)
    async with manager.AgentsServerManager() as owner:
        backend = UnavailableStartBackend(owner.sessions, engine, error)
        _install_backend(owner, engine, backend)
        other = "claude" if engine != "claude" else "codex"
        _install_backend(owner, other, FakeBackend(owner.sessions, other))
        candidates = f"{engine}:missing/medium,{other}:another/medium"
        for effort in ("medium", "high"):
            result = await owner.start(candidates.replace("missing/medium", f"missing/{effort}"), "調査", str(tmp_path))
            assert result["engine"] == other
            assert result["excluded_candidates"][0]["reason"] == "modelRejected"
        assert len(backend.start_calls) == 1
        scope = model_catalog.scope(engine)
        assert stop_reasons.rejected_models(scope) == {"missing"}
        assert not stop_reasons.rejected_models(model_catalog.scope(engine, "payg"))
        identity["account"] = "bob"
        await owner.start(candidates, "別のアカウント", str(tmp_path))
        assert len(backend.start_calls) == 2


def test_rejection_lifetime_and_catalog_refresh():
    scope = model_catalog.scope("agy")
    now = datetime.datetime.now(datetime.UTC)
    for name, hours in [("old", 25), ("new", 23)]:
        stop_reasons.record(
            "execute",
            "delegate",
            ("agy", name, "medium"),
            "modelRejected",
            now=now - datetime.timedelta(hours=hours),
            scope=scope,
        )
    assert stop_reasons.rejected_models(scope) == {"new"}
    model_catalog.save(scope, {"new": None}, started=now.timestamp())
    assert not stop_reasons.rejected_models(scope)


def test_model_specific_signal_required():
    assert engine_availability.model_rejection({"apiErrorStatus": 404, "message": "not_found_error: endpoint"}) is None
    assert engine_availability.model_rejection({"apiErrorStatus": 429, "message": "invalid model"}) is None
    assert (
        launch_models.alternatives(
            ("agy", "gemini-5-neon", "medium"), {"gemini-4-neon": None, "gemini-4-hydrogen": None}, set(), replace=True
        )[0][1]
        == "gemini-4-neon"
    )


def test_gemini_catalog_scoped_to_key_and_separate_from_subscription(monkeypatch):
    import subprocess

    from agent_toolkit._common import effort

    calls = []

    def run(command, **kwargs):
        key = kwargs["env"].get("GEMINI_API_KEY")
        calls.append(key)
        name = "gemini-4-hydrogen" if key == "first" else "gemini-4-neon"
        return subprocess.CompletedProcess(command, 0, stdout=f"{name}-medium\tGemini")

    monkeypatch.setattr(effort.process_tree, "run_with_timeout", run)
    monkeypatch.setattr(effort.antigravity_cli, "binary", lambda env: "agy")
    monkeypatch.setenv("GEMINI_API_KEY", "inherited")
    monkeypatch.setattr(config_stage_models, "reference", lambda engine, kind: "first")
    assert config_stage_models.connection_catalog("agy", "credits", fetch=True) == {"gemini-4-hydrogen": ["medium"]}
    assert config_stage_models.connection_catalog("agy", "subscription", fetch=True) == {"gemini-4-neon": ["medium"]}
    monkeypatch.setattr(config_stage_models, "reference", lambda engine, kind: "second")
    assert config_stage_models.connection_catalog("agy", "credits", fetch=True) == {"gemini-4-neon": ["medium"]}
    assert calls == ["first", None, "second"]


@pytest.mark.asyncio
async def test_rejected_claude_uses_next_default_before_other_product(monkeypatch, tmp_path):
    class Backend(FakeBackend):
        async def start(self, *args, **kwargs):
            session = await super().start(*args, **kwargs)
            if session.model == "opus[1m]":
                _complete(session, message="", error={"apiErrorStatus": 400, "message": "invalid model: opus"})
            return session

    monkeypatch.setattr(
        config_resolution,
        "stage_model_candidates",
        lambda stage, **_kwargs: ("claude:opus[1m]/medium,codex:astra/medium", "decision"),
    )
    async with manager.AgentsServerManager() as owner:
        backend = Backend(owner.sessions, "claude")
        _install_backend(owner, "claude", backend)
        for _ in range(2):
            result = await owner.start("execute", "調査", str(tmp_path))
            assert result["model"] == "sonnet[1m]"
        assert [call[0] for call in backend.start_calls] == ["opus[1m]", "sonnet[1m]", "sonnet[1m]"]


@pytest.mark.parametrize("field", ["message", "stderr"])
def test_missing_effort_is_not_model_rejection(field):
    message = 'invalid model selection (--model "gemini-3.8-flash" --effort ""): --model gemini-3.8-flash requires --effort'
    assert engine_availability.model_rejection({field: message}) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["agy:gemini-4-neon/medium", "claude:missing/medium"])
async def test_exhausted_host_override_uses_decision_on_same_start(tmp_path, monkeypatch, first):
    config_settings.save_config({**config_settings.load_config(), "execute_models": first})
    decision = "agy:gemini-4-hydrogen/medium"
    monkeypatch.setattr(config_resolution, "_allocated_stage_candidates", lambda *_: decision)
    monkeypatch.setattr(config_stage_models.effort, "fetch_agy_models", lambda: {"gemini-4-hydrogen": ["medium"]})
    assert config_resolution.stage_model_candidates("execute") == (first, "user")
    async with manager.AgentsServerManager() as owner:
        agy = FakeBackend(owner.sessions, "agy")
        _install_backend(owner, "agy", agy)
        error = {"apiErrorStatus": 404, "message": "not_found_error: model: missing"}
        _install_backend(owner, "claude", UnavailableStartBackend(owner.sessions, "claude", error))
        result = await owner.start("execute", "調査", str(tmp_path))
        assert result["model"] == "gemini-4-hydrogen"
        assert config_resolution.stage_model_candidates("execute") == (
            f"{decision},codex:astra/medium,claude:opus[1m]/medium,claude:sonnet[1m]/medium",
            "decision",
        )
        assert len(agy.start_calls) == 1


@pytest.mark.asyncio
async def test_effort_error_at_start_does_not_exclude_model(tmp_path):
    class Backend(FakeBackend):
        async def start(self, *args, **kwargs):
            raise ValueError('invalid model selection (--model "gemini-3.8-flash" --effort ""): requires --effort')

    async with manager.AgentsServerManager() as owner:
        _install_backend(owner, "agy", Backend(owner.sessions, "agy"))
        _install_backend(owner, "claude", FakeBackend(owner.sessions, "claude"))
        result = await owner.start("agy:gemini-3.8-flash/medium,claude:sonnet/medium", "調査", str(tmp_path))
        assert result["engine"] == "claude"
        assert not stop_reasons.rejected_models(model_catalog.scope("agy"))


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["start", "conversation"])
async def test_model_rejected_on_credits_is_avoided_only_on_credits(tmp_path, monkeypatch, when):
    connections = []

    class Backend(FakeBackend):
        async def start(self, *args, **kwargs):
            session = await super().start(*args, **kwargs)
            connection = gemini.start_order(session.model, session.effort)[0]
            connections.append(connection)
            session.gemini_connection = connection if connection != "subscription" else None
            if connection == "credits":
                if when == "start":
                    self.sessions.pop(session.session_id)
                    raise ValueError("unknown model: gemini-4-neon")
                _complete(session, message="", error={"message": "unknown model: gemini-4-neon"})
            return session

    config_settings.save_config({**config_settings.load_config(), "gemini_credits_api_key": "dummy-credits"})
    usage_materials.synchronize(usage_control.local_store())
    monkeypatch.setattr(config_resolution, "agy_payg_ready", lambda _model: False)
    candidates = "agy:gemini-4-neon/medium,claude:sonnet/medium"
    async with manager.AgentsServerManager() as owner:
        agy = Backend(owner.sessions, "agy")
        _install_backend(owner, "agy", agy)
        _install_backend(owner, "claude", FakeBackend(owner.sessions, "claude"))
        assert (await owner.start(candidates, "調査", str(tmp_path)))["engine"] == "claude"
        result = await owner.start(candidates, "調査", str(tmp_path))
        assert (result["engine"], result["model"]) == ("agy", "gemini-4-neon"), "サブスクの枠でもモデルが外れた"
        assert connections == ["credits", "subscription"], "クレジットで断られたモデルを、次の起動でもクレジットで選んだ"
