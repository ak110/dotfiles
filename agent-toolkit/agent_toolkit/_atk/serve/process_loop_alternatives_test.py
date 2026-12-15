"""process-loop画面の代替候補が、起動の候補選択と同じくagyの特典で起動できる候補を示すことを検証する。

2026-12-15、Gemini系の週枠0%で特典を使えるagyの候補が、画面では使えない候補として消えた。  pyfltr: allow-comment
"""

import datetime
import types

import pytest

from agent_toolkit._atk import claude_connection, codex_connection, config, config_resolution, usage_control
from agent_toolkit._atk.serve import process_loop_status as status
from agent_toolkit._common import antigravity_cli, unavailable_candidates

_CANDIDATE = ("agy", "gemini-4-neon", "medium")


@pytest.fixture(name="agy_quota_exhausted")
def _agy_quota_exhausted(monkeypatch: pytest.MonkeyPatch) -> float:
    now = datetime.datetime.now(datetime.UTC)
    monkeypatch.setattr(config, "parse_unresolved_model_candidates", lambda *_a, **_kw: [_CANDIDATE])
    monkeypatch.setattr(claude_connection, "candidates", lambda _role: types.SimpleNamespace(connections=[]))
    monkeypatch.setattr(codex_connection, "provider_entries", lambda _role: [])
    monkeypatch.setattr(codex_connection, "managed", lambda: True)
    for stage in ("execute", "review", "review_fast", "chores", "chores_fast", "write"):
        unavailable_candidates.record_unavailable_candidate(
            stage,
            "delegate",
            _CANDIDATE,
            antigravity_cli.describe_quota("Third-party quota reached.", now + datetime.timedelta(days=3)),
            now=now,
            retain_until=now + datetime.timedelta(days=3),
        )
    return now.timestamp()


@pytest.mark.usefixtures("agents_server_isolation")
@pytest.mark.parametrize(("credits", "expected"), [(True, ["Agy・クレジット"]), (False, [])], ids=["credits", "no-credits"])
def test_agy_candidate_that_starts_with_credits_is_shown(
    monkeypatch: pytest.MonkeyPatch, agy_quota_exhausted: float, credits: bool, expected: list[str]
) -> None:
    monkeypatch.setattr(config_resolution, "resolve_mutable_setting", lambda _key: "key" if credits else "")
    monkeypatch.setattr(usage_control, "credits_available", bool)
    alternatives = status._alternatives({"Claude": False, "Codex": False}, agy_quota_exhausted)
    assert alternatives["execute"] == expected
