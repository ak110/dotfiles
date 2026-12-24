"""`_agents_server/retained_results.py`の振る舞いを検証する。"""

from __future__ import annotations

import json
import pathlib

from agent_toolkit._agents_server import (
    retained_results,
    shared_layout,
)
from agent_toolkit._common import registry_index
from agent_toolkit._testing import agents_wait_support, legacy_status_files


def test_unreadable_legacy_slot_does_not_hide_a_later_end(tmp_path: pathlib.Path) -> None:
    path = shared_layout.results_directory("root", tmp_path) / "child.json"
    path.parent.mkdir(parents=True)
    path.write_text("{", encoding="utf-8")
    finalized = "2026-11-21T00:02:00Z"
    body = {"status": "completed", "agent_message": "後の結果", "turn_seq": 2, "finalized_at": finalized}

    legacy_status_files.publish_result(path, body)
    observed = retained_results.read_retained_result(
        "root", "child", tmp_path, expected_turn_seq=2, expected_finalized_at=finalized
    )
    assert observed == body
    assert agents_wait_support.take_result("root", "child", "root.json", state_root=tmp_path) == (
        {"status": "completed", "agent_message": "後の結果"},
        None,
    )
    assert path.read_text(encoding="utf-8") == "{"


def test_invalid_status_shape_does_not_hide_usable_result(tmp_path: pathlib.Path) -> None:
    path = shared_layout.results_directory("root", tmp_path) / "child.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"status":[]}', encoding="utf-8")
    payload = {
        "status": "completed",
        "agent_message": "後の結果",
        "turn_seq": 2,
        "finalized_at": "2026-11-21T00:02:00Z",
    }
    legacy_status_files.publish_result(path, payload)
    assert retained_results.read_retained_result("root", "child", tmp_path) == payload
    assert path.read_text(encoding="utf-8") == '{"status":[]}'


def test_take_reports_path_of_unreadable_separate_result(tmp_path: pathlib.Path) -> None:
    directory = shared_layout.results_directory("root", tmp_path)
    directory.mkdir(parents=True)
    bad = directory / "child.2-bad.json"
    bad.write_text("{", encoding="utf-8")

    result, error = agents_wait_support.take_result("root", "child", "root.json", state_root=tmp_path)
    assert result is None and error is not None and str(bad) in error
    assert bad.read_text(encoding="utf-8") == "{"


def test_take_result_checks_owner_and_consumes_once(tmp_path: pathlib.Path) -> None:
    directory = shared_layout.results_directory("root-session", tmp_path)
    directory.mkdir(parents=True)
    result_path = directory / "child-session.json"
    result_path.write_text(
        json.dumps(
            {
                "status": "completed",
                "agent_message": "完了",
                "owner_status_file": "delegate.json",
                "turn_seq": 7,
                "finalized_at": "2026-10-03T00:00:00Z",
                "future_internal": "公開しない",
            }
        ),
        encoding="utf-8",
    )

    assert agents_wait_support.take_result(
        "root-session",
        "child-session",
        "root.json",
        state_root=tmp_path,
    ) == (None, None)
    assert result_path.exists()
    assert agents_wait_support.take_result(
        "root-session",
        "child-session",
        "delegate.json",
        state_root=tmp_path,
    ) == ({"status": "completed", "agent_message": "完了"}, None)
    assert agents_wait_support.take_result(
        "root-session",
        "child-session",
        "delegate.json",
        state_root=tmp_path,
    ) == (None, None)


def test_result_collected_requires_published_end_to_be_taken(tmp_path: pathlib.Path) -> None:
    """レーン回収が使う回収済みの判定は、公開した終了turnの原本を回収した後だけ成立する。"""
    path = shared_layout.results_directory("root", tmp_path) / "child.json"
    path.parent.mkdir(parents=True)
    body = {"status": "completed", "agent_message": "完了", "turn_seq": 3, "finalized_at": "2026-11-24T00:00:00Z"}

    assert not registry_index.result_collected("child", 3, state_root=tmp_path)
    legacy_status_files.publish_result(path, body)
    assert not registry_index.result_collected("child", 3, state_root=tmp_path)
    taken, _ = agents_wait_support.take_result("root", "child", "root.json", state_root=tmp_path)
    assert taken == {"status": "completed", "agent_message": "完了"}
    assert registry_index.result_collected("child", 3, state_root=tmp_path)
    assert not registry_index.result_collected("child", 4, state_root=tmp_path)
