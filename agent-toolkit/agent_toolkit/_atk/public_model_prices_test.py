import json
import os
import pathlib
import time
from typing import Any

import pytest

from agent_toolkit._atk import config_settings, public_model_prices
from agent_toolkit._atk.serve import sessions
from agent_toolkit._common import model_pricing
from agent_toolkit._testing.isolation import allow_usage_refresh

# 2026年12月23日に取得した公開データの写し。標準以外の処理の単価は、priorityだけを残した。 pyfltr: allow-comment
_PUBLIC: dict[str, dict[str, Any]] = {
    "gpt-6.2-sol": {
        "cache_creation_input_token_cost": 2.5e-06,
        "cache_creation_input_token_cost_above_12hr": 5e-06,
        "cache_creation_input_token_cost_above_12hr_above_272k_tokens": 1e-05,
        "cache_creation_input_token_cost_above_12hr_above_272k_tokens_priority": 2e-05,
        "cache_creation_input_token_cost_above_12hr_priority": 1e-05,
        "cache_creation_input_token_cost_above_272k_tokens": 5e-06,
        "cache_creation_input_token_cost_above_272k_tokens_priority": 1e-05,
        "cache_creation_input_token_cost_priority": 5e-06,
        "cache_read_input_token_cost": 1e-07,
        "cache_read_input_token_cost_above_272k_tokens": 2e-07,
        "cache_read_input_token_cost_above_272k_tokens_priority": 4e-07,
        "cache_read_input_token_cost_priority": 2e-07,
        "input_cost_per_token": 2e-06,
        "input_cost_per_token_above_272k_tokens": 4e-06,
        "input_cost_per_token_above_272k_tokens_priority": 8e-06,
        "input_cost_per_token_priority": 4e-06,
        "litellm_provider": "openai",
        "mode": "chat",
        "output_cost_per_token": 1e-05,
        "output_cost_per_token_above_272k_tokens": 1.5e-05,
        "output_cost_per_token_above_272k_tokens_priority": 3e-05,
        "output_cost_per_token_priority": 2e-05,
    },
    "claude-haiku-5-5": {
        "cache_creation_input_token_cost": 1.25e-07,
        "cache_creation_input_token_cost_above_1hr": 2e-07,
        "cache_read_input_token_cost": 1e-08,
        "input_cost_per_token": 1e-07,
        "litellm_provider": "anthropic",
        "mode": "chat",
        "output_cost_per_token": 5e-07,
        "input_cost_per_token_above_100k_tokens": 5e-07,
        "output_cost_per_token_above_100k_tokens": 2.5e-06,
        "cache_creation_input_token_cost_above_100k_tokens": 6.25e-07,
        "cache_creation_input_token_cost_above_1hr_above_100k_tokens": 1e-06,
        "cache_read_input_token_cost_above_100k_tokens": 5e-08,
    },
    "claude-opus-5-6": {
        "cache_creation_input_token_cost": 5e-06,
        "cache_creation_input_token_cost_above_1hr": 8e-06,
        "cache_read_input_token_cost": 2e-07,
        "input_cost_per_token": 4e-06,
        "litellm_provider": "anthropic",
        "mode": "chat",
        "output_cost_per_token": 2e-05,
    },
    "gemini/gemini-helium": {
        "cache_read_input_token_cost": 7.5e-08,
        "cache_read_input_token_cost_priority": 1.35e-07,
        "input_cost_per_token": 1.5e-06,
        "input_cost_per_token_priority": 2.7e-06,
        "litellm_provider": "gemini",
        "mode": "chat",
        "output_cost_per_reasoning_token": 7.5e-06,
        "output_cost_per_token": 7.5e-06,
        "output_cost_per_token_priority": 1.35e-05,
    },
}


@pytest.mark.parametrize("name", ["gpt-6.2-sol", "claude-haiku-5-5", "claude-opus-5-6", "gemini-helium"])
def test_public_prices_match_the_price_table(name: str) -> None:
    public, table = public_model_prices.parse_price(name, _PUBLIC), model_pricing.MODEL_PRICES[name]
    assert public is not None
    for tokens in (50_000, 300_000):
        usage = dict.fromkeys(model_pricing.TOKEN_COMPONENTS, tokens)
        with pytest.MonkeyPatch.context() as patch:
            patch.setitem(model_pricing.MODEL_PRICES, name, public)
            actual = [model_pricing.component_prices(name, usage, short_write_tokens=short) for short in (0, tokens)]
        assert public.long_after == table.long_after
        expected = [model_pricing.component_prices(name, usage, short_write_tokens=short) for short in (0, tokens)]
        for left, right in zip(actual, expected, strict=True):
            assert left == pytest.approx(right)


@pytest.mark.parametrize(
    ("name", "change"),
    [
        ("claude-opus-5-6", {"cache_creation_input_token_cost_above_1hr": None}),
        ("claude-opus-5-6", {"input_cost_per_token": "4e-06"}),
        ("claude-opus-5-6", {"litellm_provider": "bedrock"}),
        ("claude-haiku-5-5", {"output_cost_per_token_above_200k_tokens": 1e-05}),
        ("claude-haiku-5-5", {"cache_creation_input_token_cost_above_100k_tokens": 1e-05}),
        ("gpt-6.2-sol", {"input_cost_per_token_above_noon": 1e-05}),
        ("gpt-6.2-sol", {"tiered_pricing": []}),
        ("gemini-helium", {"output_cost_per_reasoning_token": 1e-05}),
    ],
)
def test_unreadable_public_price_stays_unknown(name: str, change: dict[str, Any]) -> None:
    key = f"gemini/{name}" if name.startswith("gemini-") else name
    assert public_model_prices.parse_price(name, _PUBLIC) is not None
    assert public_model_prices.parse_price(name, {**_PUBLIC, key: {**_PUBLIC[key], **change}}) is None
    assert public_model_prices.parse_price(name, {**_PUBLIC, key: []}) is None


@pytest.mark.parametrize("stored", ["", "[]", '{"version": 1, "attempted_at": 0, "models": {"x": {}}}'])
def test_unreadable_saved_prices_are_treated_as_none(tmp_path: pathlib.Path, stored: str) -> None:
    path = tmp_path / public_model_prices.FILENAME
    path.write_text(stored, encoding="utf-8")
    assert public_model_prices.load(path) == public_model_prices.Prices()


def test_saved_estimate_is_recalculated_after_a_public_price_is_found(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allow_usage_refresh(monkeypatch)
    state, claude, codex = tmp_path / "state", tmp_path / "claude", tmp_path / "codex"
    record = (
        codex / "sessions" / "2026" / "12" / "13" / "rollout-2026-12-13T00-00-00-019b0000-0000-7000-8000-000000000001.jsonl"
    )
    record.parent.mkdir(parents=True)
    usage = {"last_token_usage": {"input_tokens": 1_000_000}}
    entries = [
        {"type": "session_meta", "payload": {"id": "019b0000-0000-7000-8000-000000000001"}},
        {"type": "turn_context", "payload": {"model": "gpt-9-sol"}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": usage}},
    ]
    record.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")
    old = time.time_ns() - 10_000_000_000

    os.utime(record, ns=(old, old))
    answers: list[dict[str, Any] | None] = [None, {"gpt-9-sol": _PUBLIC["gpt-6.2-sol"]}]
    fetched: list[int] = []

    def fetch() -> dict[str, Any] | None:
        fetched.append(1)
        return answers.pop(0)

    context = sessions.create_context(hostname="here", claude_home=claude, codex_home=codex, state_dir=state)
    path = state / "serve" / public_model_prices.FILENAME
    prices = public_model_prices.PublicPrices(path, fetch=fetch)
    monkeypatch.setattr(context.state.family_costs, "_prices", prices)

    def cost() -> dict[str, Any]:
        result = sessions.read_local_cost(context, "codex", str(record))
        if (thread := prices._thread) is not None:
            thread.join()
        return result

    # 取れない時は単価不明のまま示し、1日のうちは取り直さない。 pyfltr: allow-comment
    assert cost()["unknown_models"] == {"gpt-9-sol": 1}
    assert cost()["unknown_models"] == {"gpt-9-sol": 1}
    assert len(fetched) == 1

    saved = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**saved, "attempted_at": time.time() - 86_401}), encoding="utf-8")
    # 直前の保存と更新時刻と大きさが同じになると、読み直しの対象にならない。 pyfltr: allow-comment
    os.utime(path, ns=(old, old))
    assert cost()["unknown_models"] == {"gpt-9-sol": 1}
    assert len(fetched) == 2
    assert cost()["estimated_usd"] == pytest.approx(4)

    restarted = sessions.create_context(hostname="here", claude_home=claude, codex_home=codex, state_dir=state)
    cached = restarted.state.family_costs.get(record)
    assert cached is not None and cached["estimated_usd"] == pytest.approx(4)
    path.unlink()
    assert restarted.state.family_costs.get(record) is None


def test_default_gemini_candidates_have_a_price() -> None:
    models = {
        candidate.removeprefix("agy:").rpartition("/")[0]
        for value in config_settings.MODEL_DEFAULTS.values()
        for candidate in value.split(",")
        if candidate.startswith("agy:gemini-")
    }
    assert models
    unpriced = {name for name in models if model_pricing.priced_name(name, model_pricing.MODEL_PRICES) is None}
    assert not unpriced, "従量課金の起動は単価表のモデルだけを使う。公式の価格ページで単価を確かめてMODEL_PRICESへ足す"
