from __future__ import annotations

import json
import pathlib
import sys
from typing import Any

import pytest

from agent_toolkit._atk import (
    lane_integration_steps,
    lane_merge_queue,
    lane_push,
    lane_records,
    merge_queue_settings,
)
from agent_toolkit._atk.wi import entries, frontmatter, partial_record
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.process_flow_support import _add_awi, _create_lane, _Flow, _implement
from agent_toolkit._testing.process_flow_support import _flow as _flow

pytestmark = [
    pytest.mark.usefixtures("own_process_tree"),
    pytest.mark.cpu_limit(6.0, reason="実Gitのレーンで`--continue`提出後に返却したWIの両経路の挙動を確かめる。"),
]


def _setup_lane(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, *titles: str, pushes: bool
) -> tuple[list[str], dict[str, object], str]:
    wis = [_add_awi(flow, title) for title in titles]
    record = _create_lane(flow, "lane-01", *wis)
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", "main")
    git_repository.run_git(flow.repo, "config", "branch.main.remote", "origin")
    git_repository.run_git(flow.repo, "config", "branch.main.merge", "refs/heads/main")
    head = _implement(flow, record, wis[0])
    if pushes:
        config = merge_queue_settings.Settings([sys.executable, "-c", ""], "guide.md")
        monkeypatch.setattr(lane_merge_queue, "settings", lambda _tree, _commit: config)
        monkeypatch.setattr(
            lane_push,
            "published_base",
            lambda _tree, base: git_repository.git_output(flow.repo, "rev-parse", f"refs/heads/{base}"),
        )
        monkeypatch.setattr(lane_push, "_send", lambda *_args: None)
        monkeypatch.setattr(lane_push, "_remote_head", lambda tree, _ref: git_repository.git_output(tree, "rev-parse", "HEAD"))
    return wis, record, head


def _submit(flow: _Flow, head: str, *options: str, pushes: bool, check_only: bool = False) -> tuple[int, str, str]:
    return flow.atk(
        "lane",
        "submit",
        "--lane",
        "lane-01",
        "--reviewed-head",
        head,
        *(["--push"] if pushes else []),
        *(["--check-only"] if check_only else []),
        *options,
    )


def _state(flow: _Flow, wi: str) -> str:
    text = entries.entry_path(flow.notes, wi).read_text(encoding="utf-8")
    return str((frontmatter.parse_frontmatter(text) or ({}, ""))[0]["state"])


def _set_frontmatter(flow: _Flow, wi: str, **values: object) -> None:
    path = entries.entry_path(flow.notes, wi)
    data, body = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8")) or ({}, "")
    path.write_text(frontmatter.serialize_frontmatter(dict(data) | values, body), encoding="utf-8")
    git_repository.commit_all(flow.notes, "test: WIのfrontmatterを更新")


@pytest.mark.parametrize("pushes", [True, False], ids=["branch", "direct"])
@pytest.mark.parametrize("cooldown", [False, True], ids=["no-cooldown", "cooldown"])
def test_returned_continued_wi_ends_lane_without_reclaim_or_refusal(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, pushes: bool, cooldown: bool
) -> None:
    (first, second), record, head = _setup_lane(flow, monkeypatch, "first", "second", pushes=pushes)
    code, _, err = _submit(flow, head, "--continue", second, pushes=pushes)
    assert code == 0, err

    flow.ok("wi", "return-to-inbox", second, "--target-repo", str(flow.repo))
    if cooldown:
        _set_frontmatter(flow, second, cooldown_until="2099-01-01T00:00:00+09:00")
    record_path = pathlib.Path(str(record["record_path"]))
    assert second in lane_records.returned_at(json.loads(record_path.read_text(encoding="utf-8")))

    code, out, err = _submit(flow, head, pushes=pushes, check_only=True)
    assert code == 0, err
    checked = json.loads(out)
    assert not any("続ける" in line for line in checked["treatments"]), checked
    assert _state(flow, second) == "inbox"
    assert second in lane_records.returned_at(json.loads(record_path.read_text(encoding="utf-8")))

    for option in ("--leave", "--return"):
        for check_only in (True, False):
            code, _, err = _submit(flow, head, option, second, pushes=pushes, check_only=check_only)
            assert code == 2, err
            assert "既に`inbox`へ戻してあるので指定を外して再実行する" in err, err
            assert "まだ取り込まれていない" not in err and "割当に無いWI" not in err, err
            assert _state(flow, second) == "inbox"

    code, out, err = _submit(flow, head, pushes=pushes)
    assert code == 0, err
    result = json.loads(out)
    assert result["phase"] == ("submitted" if pushes else "integrated"), result
    expected_result = "取り込み待ち" if pushes else "取り込み完了"
    assert not any("続ける" in line for line in result["treatments"]), result
    saved_report = json.loads(pathlib.Path(result["report"]).read_text(encoding="utf-8"))
    assert not any("続ける" in line for line in saved_report["treatments"]), saved_report
    assert f"`{expected_result}`" in result["next_action"] and f"`報告: {result['report']}`" in result["next_action"], result
    assert "の残りを" not in result["next_action"], result
    assert _state(flow, second) == "inbox"
    assert second in lane_records.returned_at(json.loads(record_path.read_text(encoding="utf-8")))
    assert _state(flow, first) == ("inbox" if pushes else "adopted")


def test_explicit_continue_on_returned_wi_with_cooldown_refuses_without_suggesting_leave(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    (_first, second), record, head = _setup_lane(flow, monkeypatch, "first", "second", pushes=True)
    code, _, err = _submit(flow, head, "--continue", second, pushes=True)
    assert code == 0, err
    flow.ok("wi", "return-to-inbox", second, "--target-repo", str(flow.repo))
    _set_frontmatter(flow, second, cooldown_until="2099-01-01T00:00:00+09:00")
    record_path = pathlib.Path(str(record["record_path"]))

    for check_only in (True, False):
        code, _, err = _submit(flow, head, "--continue", second, pushes=True, check_only=check_only)
        assert code == 2, err
        assert "このレーンで続けられない" in err and "既に`inbox`へ戻してあるので`--continue`の指定を外す" in err, err
        assert "--leave" not in err, err
        assert _state(flow, second) == "inbox"
        assert second in lane_records.returned_at(json.loads(record_path.read_text(encoding="utf-8")))


@pytest.mark.parametrize("pushes", [True, False], ids=["branch", "direct"])
@pytest.mark.parametrize("change", ["adopted", "other-lane"])
def test_continued_wi_changed_elsewhere_is_not_continued_without_explicit_continue(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, pushes: bool, change: str
) -> None:
    (_first, second), _record, head = _setup_lane(flow, monkeypatch, "first", "second", pushes=pushes)
    code, _, err = _submit(flow, head, "--continue", second, pushes=pushes)
    assert code == 0, err
    if change == "adopted":
        flow.ok("wi", "adopt", second, "--note", "別件で完了", "--target-repo", str(flow.repo))
        expected_state = "adopted"
    else:
        flow.ok("wi", "return-to-inbox", second, "--target-repo", str(flow.repo))
        monkeypatch.setattr(lane_records, "lane_limit", lambda *_args, **_kwargs: 2)
        _create_lane(flow, "lane-02", second)
        expected_state = "processing"

    code, out, err = _submit(flow, head, pushes=pushes, check_only=True)
    assert code == 0 and not any("続ける" in line for line in json.loads(out)["treatments"]), (out, err)

    code, out, err = _submit(flow, head, pushes=pushes)
    assert code == 0, err
    result = json.loads(out)
    assert result["phase"] == ("submitted" if pushes else "integrated"), result
    expected_result = "取り込み待ち" if pushes else "取り込み完了"
    assert not any("続ける" in line for line in result["treatments"]), result
    assert f"`{expected_result}`" in result["next_action"] and f"`報告: {result['report']}`" in result["next_action"], result
    assert _state(flow, second) == expected_state


@pytest.mark.parametrize("pushes", [True, False], ids=["branch", "direct"])
def test_only_returned_continued_wi_is_dropped_while_other_continued_wi_stays(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, pushes: bool
) -> None:
    (_first, second, third), _record, head = _setup_lane(flow, monkeypatch, "first", "second", "third", pushes=pushes)
    code, _, err = _submit(flow, head, "--continue", second, "--continue", third, pushes=pushes)
    assert code == 0, err
    flow.ok("wi", "return-to-inbox", second, "--target-repo", str(flow.repo))
    _set_frontmatter(flow, second, cooldown_until="2099-01-01T00:00:00+09:00")

    code, out, err = _submit(flow, head, pushes=pushes, check_only=True)
    assert code == 0, err
    checked = json.loads(out)
    assert any(line.startswith(f"{third}: 続ける") for line in checked["treatments"]), checked
    assert not any(line.startswith(f"{second}: ") for line in checked["treatments"]), checked

    code, out, err = _submit(flow, head, pushes=pushes)
    assert code == 0, err
    result = json.loads(out)
    assert any(line.startswith(f"{third}: 続ける") for line in result["treatments"]), result
    assert not any(line.startswith(f"{second}: ") for line in result["treatments"]), result
    assert third in result["next_action"] and second not in result["next_action"], result
    assert _state(flow, second) == "inbox" and _state(flow, third) == "processing"


def _owner_session(flow: _Flow, wi: str) -> str:
    text = entries.entry_path(flow.notes, wi).read_text(encoding="utf-8")
    owner = (frontmatter.parse_frontmatter(text) or ({}, ""))[0].get("owner") or {}
    return str(owner.get("session", ""))


@pytest.mark.parametrize("pushes", [True, False], ids=["branch", "direct"])
@pytest.mark.parametrize("same_session", [False, True], ids=["other-session", "same-session"])
def test_returned_continued_wi_claimed_without_lane_depends_on_owner_session(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, pushes: bool, same_session: bool
) -> None:
    (_first, second), _record, head = _setup_lane(flow, monkeypatch, "first", "second", pushes=pushes)
    code, _, err = _submit(flow, head, "--continue", second, pushes=pushes)
    assert code == 0, err
    flow.ok("wi", "return-to-inbox", second, "--target-repo", str(flow.repo))

    if same_session:
        flow.ok("wi", "start-processing", second, "--target-repo", str(flow.repo))
    else:
        with monkeypatch.context() as patch:
            patch.setenv(lane_records.SESSION_ENV, "another-session")
            patch.setenv("CLAUDE_CODE_SESSION_ID", "another-session")
            flow.ok("wi", "start-processing", second, "--target-repo", str(flow.repo))
    owner_before = _owner_session(flow, second)

    code, out, err = _submit(flow, head, pushes=pushes, check_only=True)
    assert code == 0, err
    checked = json.loads(out)
    assert any(line.startswith(f"{second}: 続ける") for line in checked["treatments"]) is same_session, checked

    code, out, err = _submit(flow, head, pushes=pushes)
    assert code == 0, err
    result = json.loads(out)
    saved_report = json.loads(pathlib.Path(result["report"]).read_text(encoding="utf-8"))
    if same_session:
        assert any(line.startswith(f"{second}: 続ける") for line in result["treatments"]), result
        assert second in result["next_action"], result
    else:
        expected_result = "取り込み待ち" if pushes else "取り込み完了"
        assert not any("続ける" in line for line in result["treatments"]), result
        assert not any("続ける" in line for line in saved_report["treatments"]), saved_report
        assert f"`{expected_result}`" in result["next_action"] and f"`報告: {result['report']}`" in result["next_action"], (
            result
        )
        assert "の残りを" not in result["next_action"], result
    assert _owner_session(flow, second) == owner_before


def _assert_ended_without_continue(
    flow: _Flow, head: str, second: str, record_path: pathlib.Path, *, pushes: bool
) -> dict[str, Any]:
    code, out, err = _submit(flow, head, pushes=pushes, check_only=True)
    assert code == 0 and not any("続ける" in line for line in json.loads(out)["treatments"]), (out, err)
    assert _state(flow, second) == "inbox"

    code, out, err = _submit(flow, head, pushes=pushes)
    assert code == 0, err
    result = json.loads(out)
    expected_result = "取り込み待ち" if pushes else "取り込み完了"
    saved_report = json.loads(pathlib.Path(result["report"]).read_text(encoding="utf-8"))
    assert not any("続ける" in line for line in result["treatments"]), result
    assert not any("続ける" in line for line in saved_report["treatments"]), saved_report
    assert f"`{expected_result}`" in result["next_action"] and f"`報告: {result['report']}`" in result["next_action"], result
    assert _state(flow, second) == "inbox"
    assert second in lane_records.returned_at(json.loads(record_path.read_text(encoding="utf-8")))
    return result


def test_interrupted_branch_submit_with_completed_steps_drops_returned_continued_wi(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    (first, second, third), record, head = _setup_lane(flow, monkeypatch, "first", "second", "third", pushes=True)
    with monkeypatch.context() as patch:
        patch.setattr(lane_push, "_return", lambda *_args: (_ for _ in ()).throw(OSError("返却前に停止")))
        assert _submit(flow, head, "--continue", second, "--return", third, pushes=True)[0] == 2
    assert _state(flow, third) == "inbox"

    flow.ok("wi", "return-to-inbox", second, "--target-repo", str(flow.repo))
    record_path = pathlib.Path(str(record["record_path"]))
    calls: list[str] = []
    original_cmd = lane_integration_steps.integration_command

    def spy(rec: dict[str, Any], state: dict[str, Any], key: str, argv: list[str], cwd: pathlib.Path, **kwargs: Any) -> None:
        calls.append(key)
        original_cmd(rec, state, key, argv, cwd, **kwargs)

    monkeypatch.setattr(lane_integration_steps, "integration_command", spy)

    _assert_ended_without_continue(flow, head, second, record_path, pushes=True)
    assert _state(flow, first) == "inbox" and _state(flow, third) == "inbox"
    assert not any(key.startswith(f"wis:{third}:") for key in calls), calls


def test_interrupted_branch_submit_before_finish_drops_returned_continued_wi(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    (first, second), record, head = _setup_lane(flow, monkeypatch, "first", "second", pushes=True)
    with monkeypatch.context() as patch:
        patch.setattr(lane_push, "_finish", lambda *_args: (_ for _ in ()).throw(OSError("記録前に停止")))
        assert _submit(flow, head, "--continue", second, pushes=True)[0] == 2

    flow.ok("wi", "return-to-inbox", second, "--target-repo", str(flow.repo))
    record_path = pathlib.Path(str(record["record_path"]))

    _assert_ended_without_continue(flow, head, second, record_path, pushes=True)
    assert _state(flow, first) == "inbox"


def test_interrupted_direct_submit_at_git_integrated_drops_returned_continued_wi(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    (first, second), record, head = _setup_lane(flow, monkeypatch, "first", "second", pushes=False)
    original_cmd = lane_integration_steps.integration_command
    failed_once = False

    def fail_on_adopt(
        rec: dict[str, Any], state: dict[str, Any], key: str, argv: list[str], cwd: pathlib.Path, **kwargs: Any
    ) -> None:
        nonlocal failed_once
        if not failed_once and key == f"wis:{first}:0":
            failed_once = True
            raise OSError("採否コマンドで停止")
        original_cmd(rec, state, key, argv, cwd, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(lane_integration_steps, "integration_command", fail_on_adopt)
        assert _submit(flow, head, "--continue", second, pushes=False)[0] == 2
    record_path = pathlib.Path(str(record["record_path"]))
    assert json.loads(record_path.read_text(encoding="utf-8"))["integration"]["phase"] == "git-integrated"

    flow.ok("wi", "return-to-inbox", second, "--target-repo", str(flow.repo))
    calls: list[str] = []

    def spy(rec: dict[str, Any], state: dict[str, Any], key: str, argv: list[str], cwd: pathlib.Path, **kwargs: Any) -> None:
        calls.append(key)
        original_cmd(rec, state, key, argv, cwd, **kwargs)

    monkeypatch.setattr(lane_integration_steps, "integration_command", spy)

    _assert_ended_without_continue(flow, head, second, record_path, pushes=False)
    assert _state(flow, first) == "adopted"
    assert calls.count(f"wis:{first}:0") == 1, calls


def test_interrupted_direct_submit_keeps_other_continued_wi_across_reruns(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    (first, second, third), _record, head = _setup_lane(flow, monkeypatch, "first", "second", "third", pushes=False)
    original_cmd = lane_integration_steps.integration_command
    failed_once = False

    def fail_on_adopt(
        rec: dict[str, Any], state: dict[str, Any], key: str, argv: list[str], cwd: pathlib.Path, **kwargs: Any
    ) -> None:
        nonlocal failed_once
        if not failed_once and key == f"wis:{first}:0":
            failed_once = True
            raise OSError("採否コマンドで停止")
        original_cmd(rec, state, key, argv, cwd, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(lane_integration_steps, "integration_command", fail_on_adopt)
        assert _submit(flow, head, "--continue", second, "--continue", third, pushes=False)[0] == 2

    flow.ok("wi", "return-to-inbox", second, "--target-repo", str(flow.repo))
    for _ in range(2):
        code, out, err = _submit(flow, head, pushes=False)
        assert code == 0, err
        result = json.loads(out)
        assert any(line.startswith(f"{third}: 続ける") for line in result["treatments"]), result
        assert not any(line.startswith(f"{second}: ") for line in result["treatments"]), result
        assert third in result["next_action"] and second not in result["next_action"], result
    assert _state(flow, first) == "adopted" and _state(flow, second) == "inbox" and _state(flow, third) == "processing"


def test_interrupted_direct_submit_records_partial_result_for_returned_continued_wi(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    (first, second), record, _first_head = _setup_lane(flow, monkeypatch, "first", "second", pushes=False)
    head = _implement(flow, record, second)
    original_cmd = lane_integration_steps.integration_command
    failed_once = False

    def fail_on_partial(
        rec: dict[str, Any], state: dict[str, Any], key: str, argv: list[str], cwd: pathlib.Path, **kwargs: Any
    ) -> None:
        nonlocal failed_once
        if not failed_once and key == f"partial-record:{second}":
            failed_once = True
            raise OSError("途中成果の記録で停止")
        original_cmd(rec, state, key, argv, cwd, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(lane_integration_steps, "integration_command", fail_on_partial)
        assert _submit(flow, head, "--continue", second, pushes=False)[0] == 2

    flow.ok("wi", "return-to-inbox", second, "--target-repo", str(flow.repo))
    record_path = pathlib.Path(str(record["record_path"]))
    _assert_ended_without_continue(flow, head, second, record_path, pushes=False)
    assert head in partial_record.heads(entries.entry_path(flow.notes, second).read_text(encoding="utf-8"))
    assert _state(flow, first) == "adopted"
