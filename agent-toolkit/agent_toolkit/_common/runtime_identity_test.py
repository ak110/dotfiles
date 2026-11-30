import pytest

from agent_toolkit._common.runtime_identity import (
    RuntimeIdentity,
    distinct_identities,
    latest_identity,
    observed_model,
)


@pytest.mark.parametrize(
    "entry,runtime,expected",
    [
        ({"type": "assistant", "message": {"model": "claude-fable-5"}}, "claude", "claude-fable-5"),
        ({"type": "assistant", "message": {"model": "<synthetic>"}}, "claude", None),
        ({"type": "user", "message": {"model": "claude-fable-5"}}, "claude", None),
        ({"type": "turn_context", "payload": {"model": "gpt-6.1-sol"}}, "codex", "gpt-6.1-sol"),
        ({"type": "event_msg", "payload": {"model": "gpt-6.1-sol"}}, "codex", None),
        ({"step_update": {"model": "gemini-test"}}, "agy", "gemini-test"),
        (
            {"opencode_source": {"table": "message", "data": {"role": "assistant", "providerID": "local", "modelID": "test"}}},
            "opencode",
            "local/test",
        ),
    ],
)
def test_observed_model_does_not_require_effort(entry, runtime, expected):
    assert observed_model(entry, runtime) == expected


def test_runtime_identity_keeps_source_and_machine_value() -> None:
    identity = RuntimeIdentity("codex", "gpt-6.1-sol", "high", "observed")

    assert identity.machine == "codex:gpt-6.1-sol/high"
    assert identity.public()["source"] == "observed"


def _claude_line(model: str, effort: str | None) -> dict:
    """Claude Code 2.1.291の記録のassistant行（`message.model`と最上位の`effort`）を返す。"""
    return {"type": "assistant", "version": "2.1.291", "effort": effort, "message": {"model": model, "content": []}}


def _codex_turn_context(model: str, effort: str) -> dict:
    """Codex 0.160.1の記録の`turn_context`行を返す。最上位の`type`が`turn_context`で、`payload`は`type`を持たない。"""
    return {"type": "turn_context", "payload": {"cwd": "/work", "model": model, "effort": effort, "summary": "auto"}}


def test_claude_record_observations_pair_message_model_with_top_level_effort() -> None:
    """Claude Codeの記録から組を取り、合成した応答の行（`<synthetic>`、`effort`がnull）を除く。"""
    records = [
        {"type": "user", "message": {"content": "依頼"}},
        _claude_line("claude-opus-5-5", "medium"),
        _claude_line("<synthetic>", None),
        _claude_line("claude-sonnet-5-5", "high"),
    ]

    assert [item.machine for item in distinct_identities(records, "claude")] == [
        "claude:claude-opus-5-5/medium",
        "claude:claude-sonnet-5-5/high",
    ]


def test_codex_record_observations_keep_all_pairs_and_latest_before_line() -> None:
    records = [
        _codex_turn_context("gpt-6-sol", "high"),
        _codex_turn_context("gpt-6-sol", "high"),
        _codex_turn_context("gpt-6-astra", "xhigh"),
        {"type": "event_msg", "payload": {"type": "token_count"}},
    ]

    assert [item.machine for item in distinct_identities(records, "codex")] == [
        "codex:gpt-6-sol/high",
        "codex:gpt-6-astra/xhigh",
    ]
    latest = latest_identity(records, "codex", before_line=2)
    assert latest is not None and latest[0] == 2 and latest[1].model == "gpt-6-sol"


@pytest.mark.parametrize("variant", ["high", None, ""])
def test_opencode_sqlite_identity_uses_only_assistant_observations(variant: str | None) -> None:
    records = [
        {"type": "agent_toolkit_input", "model": "requested/model", "variant": "high"},
        {
            "opencode_source": {
                "table": "message",
                "data": {"role": "user", "modelID": "unobserved", "providerID": "local", "variant": "high"},
            }
        },
        {
            "opencode_source": {
                "table": "message",
                "data": {"role": "assistant", "modelID": "qwen/27b", "providerID": "local", "variant": variant},
            }
        },
    ]
    identities = distinct_identities(records, "opencode")
    assert [item.machine for item in identities] == (["opencode:local/qwen/27b/high"] if variant else [])
    assert all(item.source == "observed" for item in identities)
