from __future__ import annotations

from agent_toolkit._atk.wi import priority


def test_missing_or_unknown_priority_is_normal() -> None:
    assert priority.priority_of({}) == "normal"
    assert priority.priority_of({"priority": "high"}) == "normal"


def test_reason_reads_last_nonempty_body_section_instead_of_legacy_metadata() -> None:
    metadata = {"priority": "urgent", "priority_impact": "停止"}
    assert priority.reason_of(metadata, "## 優先の根拠\n\n") is None
    assert priority.reason_of(metadata, "## 優先の根拠\n\n以前の理由\n\n## 優先の根拠\n\n現在の理由") == "現在の理由"
    assert priority.reason_of({}, "## 優先の根拠\n\n現在の理由") is None


def test_legacy_urgent_remains_selectable_without_a_body_section() -> None:
    metadata = {"priority": "urgent", "priority_impact": "停止", "priority_evidence": "ログ", "priority_release": "配布"}
    assert priority.reason_of(metadata, "# 旧項目") == "停止\nログ\n配布"
    assert priority.reason_of(metadata, "## 優先の根拠\n\n") is None
