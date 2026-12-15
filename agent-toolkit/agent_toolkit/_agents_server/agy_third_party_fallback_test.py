"""Claude・Codex・agyのGemini系が尽きた時に、工程の既定候補の末尾のagyのClaude系で起動することを検証する。

2026-12-15、agyのClaude/GPT系の枠が残っていたのに既定候補がGemini系だけで、レーンが0〜1本に落ちた。  pyfltr: allow-comment
"""

import pathlib
import time

import pytest

from agent_toolkit._atk import config, config_settings, config_stage_models
from agent_toolkit._common import antigravity_cli, usage_observation
from agent_toolkit._testing.agents_server_support import UnavailableStartBackend, _install_backend
from agent_toolkit._testing.agents_server_support_common import _manager_with_fake

pytestmark = pytest.mark.usefixtures("agents_server_isolation", "subscription_only_backend")


def _exhaust_agy_gemini(resets_at: float) -> None:
    usage_observation.observe(
        [
            usage_observation.QuotaWindow(
                "agy",
                antigravity_cli.USAGE_ACCOUNT,
                "gemini-weekly",
                100.0,
                resets_at,
                time.time(),
                duration_seconds=604_800.0,
                group="gemini-4-neon,gemini-4-hydrogen",
                limit_name="Gemini Models",
            )
        ],
        setting_signature="test",
        active_seconds=0.0,
    )


@pytest.mark.parametrize("stage", ["execute", "review", "review_fast", "chores", "chores_fast"])
@pytest.mark.asyncio
async def test_agy_claude_starts_when_every_other_default_is_exhausted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, stage: str
) -> None:
    candidates = [
        config_stage_models.parse_stage_model(raw) for raw in config_settings.MODEL_DEFAULTS[f"{stage}_model"].split(",")
    ]
    last = candidates[-1]
    assert last[0] == "agy" and last[1].startswith("claude-"), "agyのClaude系を末尾の候補に置く"
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: candidates)
    _exhaust_agy_gemini(time.time() + 3 * 86400)
    async with _manager_with_fake("agy") as (manager, agy):
        codex = UnavailableStartBackend(manager.sessions, "codex")
        claude = UnavailableStartBackend(manager.sessions, "claude", error={"message": "rate limit", "apiErrorStatus": 429})
        _install_backend(manager, "codex", codex)
        _install_backend(manager, "claude", claude)

        response = await manager.start(stage, "作業", str(tmp_path))

    assert (response["engine"], response["model"], response["effort"]) == last
    assert agy.start_calls == [(last[1], last[2], "delegate")], "Gemini系は観測した枯渇で起動を試さない"
    assert codex.start_calls and claude.start_calls
