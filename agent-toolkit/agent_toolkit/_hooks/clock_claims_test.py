"""明示された現在時刻だけを警告し、引用や正しい観測を保つ。"""

import datetime

from agent_toolkit._hooks import clock_claims


def test_masked_clock_does_not_match_quoted_or_fenced_material():
    assert clock_claims.warning(["記録に 13:5x と書いた"])
    assert clock_claims.warning(["時刻は 1x:30"])
    assert clock_claims.warning(["> 記録に 13:5x と書いた\n```\n13:5x\n```\n予定 13:50"]) is None


def test_explicit_claim_uses_matching_actor_observation(monkeypatch):
    source: dict[str, object] = {}
    monkeypatch.setattr(clock_claims, "read_state", lambda _session_id: source)
    monkeypatch.setattr(clock_claims, "update_state", lambda _session_id, modify: source.update(modify(source)))
    moment = datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")
    payload = {"session_id": "test-clock", "tool_response": {"stdout": moment}}
    text = f"dateで確認: {moment}"
    assert clock_claims.warning([text], payload)
    assert clock_claims.warning(["dateで確認: 17時48分"], payload)
    clock_claims.observe(payload, "date -Iseconds", "test-clock")
    assert clock_claims.warning([text], payload) is None
    assert clock_claims.warning([f"dateで確認: {moment[11:16]}"], payload) is None
    assert clock_claims.warning([text], {**payload, "agent_id": "other"})
    assert clock_claims.warning(["現在時刻: 2000-01-01T01:00:00+00:00"], payload)
    assert clock_claims.warning(["予定: 2000-01-01T01:00:00+00:00"], payload) is None


def test_display_format_claim_is_compared_in_local_time(monkeypatch):
    source: dict[str, object] = {}
    monkeypatch.setattr(clock_claims, "read_state", lambda _session_id: source)
    monkeypatch.setattr(clock_claims, "update_state", lambda _session_id, modify: source.update(modify(source)))
    now = datetime.datetime.now(datetime.UTC)
    payload = {"session_id": "test-clock", "tool_response": {"stdout": now.isoformat(timespec="seconds")}}
    clock_claims.observe(payload, "date -Iseconds", "test-clock")
    shown = now.astimezone().strftime("%Y-%m-%d %H:%M")
    assert clock_claims.warning([f"dateで確認: {shown}"], payload) is None
    assert clock_claims.warning([f"現在時刻: {shown}"], payload) is None
    assert clock_claims.warning(["現在時刻: 2000-01-01 10:00"], payload)


def test_notation_warning_flags_machine_time_outside_code_and_quotes():
    for text in (
        "06:49Zの決定に従う",
        "2026-11-28 08:11 UTC に確認した",
        "再開予定は 2026-12-01T04:50:00.001Z",
        "開始 13:50:05+09:00",
        "次回は 14:00 JST",
        "次回は 14:00(JST)",
    ):
        assert clock_claims.notation_warning([text]), text


def test_notation_warning_allows_display_format_ranges_and_code():
    for text in (
        "再開予定は 2026-12-01 13:50",
        "ロックの更新 2026-12-01 13:50:05",
        "13:50-14:00 の区間",
        "値は `2026-12-01T04:50:00Z` のまま保存する",
        "> 2026-12-01T04:50:00Z と記録にある",
        "```\n06:49Z\n```",
    ):
        assert clock_claims.notation_warning([text]) is None, text
