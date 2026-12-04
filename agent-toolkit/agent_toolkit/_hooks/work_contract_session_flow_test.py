"""公開hookから既存の作業契約の本文を通知する流れを確認する。"""

from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit._agents_server import delegation_ownership, launch_requests
from agent_toolkit._common import session_activity, session_registry, state_paths
from agent_toolkit._hooks import pretooluse, progress_self_check, rules_context, user_prompt_submit, work_contract
from agent_toolkit._testing.pretooluse_support import _run_hook_in_process as run_hook


@pytest.fixture(autouse=True)
def _disable_live_review_host_for_contract_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_activity, "host_process", lambda: None)


def _publish_launch(
    session_id: str, whole: pathlib.Path, handoff: pathlib.Path | None = None, *, launcher: str | None = None
) -> None:
    """`agents_server`が委譲先を起動した時と同じ起動入力（全体作業契約の全文と引き継ぎ記録先）を登録簿へ置く。"""
    prompt = launch_requests.whole_contract_reference(whole_contract_path=str(whole))
    if handoff is not None:
        prompt = launch_requests.handoff_notice(handoff, whole.parent) + "\n\n" + prompt
    session_registry.publish(
        session_id,
        state=session_registry.PublicationState.RESULT_COMPLETED,
        engine="claude",
        cwd=str(whole.parent),
        launch_info=session_registry.LaunchInfo(prompt=prompt),
        launcher_session_id=launcher,
    )


@pytest.mark.parametrize("codex", [False, True])
def test_user_prompt_delivers_contract_metadata_only_when_version_changes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, codex: bool
) -> None:
    path = tmp_path / "work-contract.md"
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.setattr(work_contract, "record_path", lambda _session: path)
    monkeypatch.setattr(user_prompt_submit.termination_evidence, "observe_user", lambda *_args: None)
    extra = {"turn_id": "turn"} if codex else {}
    session = "contract-body-" + ("codex" if codex else "claude")
    for turn, version in enumerate(("A全体", "A全体", "B全体", "A全体")):
        path.write_text(f"目的: {version}の完了\n", encoding="utf-8")
        result = run_hook(
            "user_prompt_submit", {"session_id": session, "hook_event_name": "UserPromptSubmit", "prompt": "状況は？", **extra}
        )
        assert result.returncode == 0
        context = (
            (json.loads(result.stdout) if result.stdout else {}).get("hookSpecificOutput", {}).get("additionalContext", "")
        )
        assert (str(path) in context) is (turn != 1)
        assert ("発話の理解" in context) is (turn == 0)
        assert f"目的: {version}の完了" not in context
    machine = run_hook(
        "user_prompt_submit",
        {
            "session_id": session,
            "hook_event_name": "UserPromptSubmit",
            "prompt": '<atk-auto source="agents-server" kind="delivery">追送</atk-auto>',
            **extra,
        },
    )
    if machine.stdout.strip():
        machine_context = json.loads(machine.stdout).get("hookSpecificOutput", {}).get("additionalContext", "")
        assert str(path) not in machine_context


def test_compaction_delivers_the_contract_reference(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "work-contract.md"
    path.write_text("目的: A全体\n", encoding="utf-8")
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.setattr(work_contract, "record_path", lambda _session: path)
    assert rules_context.main(json.dumps({"hook_event_name": "SessionStart", "source": "compact", "session_id": "s"})) == 0
    output = capsys.readouterr().out
    assert "目的: A全体" not in output
    context = json.loads(output)["hookSpecificOutput"]["additionalContext"]
    assert str(path) in context and "作業契約の原本を読み取りツールで全文読み" in context
    assert "「更新する時点」" in context
    assert "`agent-toolkit/skills/work-contract/references/continuing-work.md`「追加入力の統合」" in context


@pytest.mark.parametrize("initial_prompt", [None, "調査を進めて", '<atk-auto source="process-loop">/goal 作業</atk-auto>'])
@pytest.mark.cpu_limit(
    3.75,
    reason=(
        "不在から作成後、追加入力と圧縮までの公開Pre7回/User/Startで作成案内の解除を検証する（Linux限定再確認"
        "のCPU合計最大1.697秒）。"
    ),
)
def test_missing_contract_public_hook_flow(tmp_path, monkeypatch, capsys, initial_prompt):
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    path = tmp_path / "work-contract.md"
    monkeypatch.setattr(work_contract, "record_path", lambda *_args: path)
    session = "missing-public-flow"

    def operation():
        assert (
            pretooluse.main(json.dumps({"session_id": session, "tool_name": "Skill", "tool_input": {"skill": "unknown"}})) == 0
        )
        return capsys.readouterr().out

    if initial_prompt is not None:
        assert user_prompt_submit.main(json.dumps({"session_id": session, "prompt": initial_prompt})) == 0
        capsys.readouterr()
    output = operation()
    assert str(path) not in output
    assert "「作成と所有」" not in output
    assert "事実回答では作成しない" not in output
    assert "作業契約が未作成" not in operation()
    assert user_prompt_submit.main(json.dumps({"session_id": session, "prompt": "続きを進めて"})) == 0
    capsys.readouterr()
    assert str(path) not in operation()
    assert "作業契約が未作成" not in operation()
    assert rules_context.main(json.dumps({"hook_event_name": "SessionStart", "source": "compact", "session_id": session})) == 0
    capsys.readouterr()
    assert str(path) not in operation()
    assert "作業契約が未作成" not in operation()
    path.write_text("目的: 継続\n", encoding="utf-8")
    assert user_prompt_submit.main(json.dumps({"session_id": session, "prompt": "続けて"})) == 0
    capsys.readouterr()
    assert "作業契約が未作成" not in operation()


@pytest.mark.parametrize("env", ["AGENT_TOOLKIT_OWNER_SESSION", "AGENT_TOOLKIT_DELEGATED_SESSION"])
def test_delegated_public_hook_has_no_missing_notice(tmp_path, monkeypatch, capsys, env):
    monkeypatch.setenv(env, "1")
    monkeypatch.setattr(work_contract, "record_path", lambda *_args: tmp_path / "work-contract.md")
    assert pretooluse.main(json.dumps({"session_id": "delegated", "tool_name": "Skill", "tool_input": {}})) == 0
    assert "作業契約が未作成" not in capsys.readouterr().out


@pytest.mark.parametrize("codex", [False, True])
def test_delegated_contract_update_and_compact_guide_current_input(tmp_path, monkeypatch, codex):
    """起動入力に入れた版から更新された全体作業契約を、本文を配らずに版ごとに1回案内し、圧縮後は所在を示す。"""
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    path = tmp_path / "whole.md"
    path.write_text("# 目的\n継続する\n", encoding="utf-8")
    handoff = tmp_path / "handoff.md"
    sid = "whole-update-" + str(codex)
    _publish_launch(sid, path, handoff)
    extra = {"turn_id": "turn"} if codex else {}
    operation = {"session_id": sid, "tool_name": "Judge", "tool_input": {}, **extra}
    assert "全体作業契約が起動後に更新された" not in run_hook("pretooluse", operation).stdout
    path.write_text("# 目的\n継続する\n## 守る制約\n### 暫定規範\n契約専用の新規則\n", encoding="utf-8")
    updated = run_hook("pretooluse", operation)
    assert updated.returncode == 0
    assert "全体作業契約が起動後に更新された" in updated.stdout
    assert str(path) in updated.stdout and "契約専用の新規則" not in updated.stdout
    assert "「暫定規範」" in updated.stdout
    assert 'permissionDecision": "deny' not in updated.stdout
    assert "全体作業契約が起動後に更新された" not in run_hook("pretooluse", operation).stdout
    compact = run_hook("rules_context", {"session_id": sid, "hook_event_name": "SessionStart", "source": "compact", **extra})
    assert compact.returncode == 0
    assert f"全体作業契約`{path}`" in compact.stdout and str(handoff) not in compact.stdout
    handoff.write_text("引き継ぎの本文。\n", encoding="utf-8")
    compact = run_hook("rules_context", {"session_id": sid, "hook_event_name": "SessionStart", "source": "compact", **extra})
    assert compact.returncode == 0
    assert f"全体作業契約`{path}`" in compact.stdout and f"自身の引き継ぎ記録`{handoff}`" in compact.stdout
    assert "引き継ぎの本文" not in compact.stdout
    assert "契約専用の新規則" not in compact.stdout
    path.write_text("# 目的\n## 守る制約\n### 暫定規範\n次の訂正を適用する\n", encoding="utf-8")
    reupdated = run_hook("pretooluse", operation)
    assert reupdated.returncode == 0
    assert "全体作業契約が起動後に更新された" in reupdated.stdout
    assert "次の訂正を適用する" not in reupdated.stdout
    assert "全体作業契約が起動後に更新された" not in run_hook("pretooluse", operation).stdout


@pytest.mark.parametrize("baseline_matches", [True, False])
def test_contract_notice_limits_comparison_only_with_verified_start(tmp_path, monkeypatch, baseline_matches):
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    path = tmp_path / "whole.md"
    baseline = "## 目的\n継続する\n\n## 守る制約\n### 暫定規範\npushしない\n\n## 進捗\n"
    path.write_text(baseline + "未着手\n", encoding="utf-8")
    sid = f"contract-sections-{baseline_matches}"
    _publish_launch(sid, path)
    if not baseline_matches:
        path.write_text(baseline + "起動直後の進捗\n", encoding="utf-8")
    operation = {"session_id": sid, "tool_name": "Judge", "tool_input": {}}
    expected = "全体作業契約が起動後に更新された"
    assert (expected in run_hook("pretooluse", operation).stdout) is not baseline_matches
    path.write_text(baseline + "点検済み\n", encoding="utf-8")
    assert (work_contract.delegated_notice(sid) is not None) is not baseline_matches
    path.write_text(baseline.replace("pushしない", "承認を確認する"), encoding="utf-8")
    assert work_contract.delegated_notice(sid) is not None


@pytest.mark.parametrize("variant", ["unique", "missing", "duplicate"])
def test_reverting_to_an_earlier_contract_notifies_again(tmp_path, monkeypatch, variant):
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    path = tmp_path / "whole.md"
    rule = "## 守る制約\n公開しない。\n\n"
    suffix = rule if variant == "unique" else rule * 2 if variant == "duplicate" else ""
    original = "## 目的\n継続する。\n\n" + suffix + "## 進捗\n未着手。\n"
    path.write_text(original, encoding="utf-8")
    sid = f"reverted-contract-{variant}"
    _publish_launch(sid, path)
    operation = {"session_id": sid, "tool_name": "Judge", "tool_input": {}}
    warning = "全体作業契約が起動後に更新された"
    assert warning not in run_hook("pretooluse", operation).stdout
    updated = original.replace("未着手", "調査済み")
    path.write_text(updated, encoding="utf-8")
    assert (warning in run_hook("pretooluse", operation).stdout) is (variant != "unique")
    if variant == "unique":
        updated = updated.replace("公開しない", "認可後に公開する")
        path.write_text(updated, encoding="utf-8")
        assert warning in run_hook("pretooluse", operation).stdout
    for body in (original, updated):
        path.write_text(body, encoding="utf-8")
        assert warning in run_hook("pretooluse", operation).stdout
        assert warning not in run_hook("pretooluse", operation).stdout


def test_progress_contract_length_follows_registered_ownership(tmp_path, monkeypatch):
    monkeypatch.setattr(state_paths, "state_dir", lambda: tmp_path)
    short = tmp_path / "own.md"
    short.write_text("全体作業契約は別に保管する\n", encoding="utf-8")
    monkeypatch.setattr(work_contract, "record_path", lambda _: short)
    current, outgoing = tmp_path / "current.md", tmp_path / "outgoing.md"
    for path in (current, outgoing):
        path.write_text("長" * 4001, encoding="utf-8")
    _publish_launch("previous-child", current, launcher="previous")
    _publish_launch("current-child", current, launcher="current")
    _publish_launch("outgoing-child", outgoing, launcher="current")
    assert delegation_ownership.move(
        "previous-child", previous="previous", successor="current", source=("previous", "previous.json")
    )
    assert delegation_ownership.move(
        "outgoing-child", previous="current", successor="other", source=("current", "current.json")
    )
    assert not progress_self_check._contract_notice("previous", include_corrections=True)
    body = progress_self_check._contract_notice("current", include_corrections=True)
    assert body.count("作業契約が4000文字を超えています") == 1
    assert str(current) in body
    assert str(outgoing) not in body
    assert str(outgoing) in progress_self_check._contract_notice("other", include_corrections=True)


def test_updated_contract_never_blocks_artifact_edit(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    sid = "whole-file-read"
    path = tmp_path / "whole.md"
    path.write_text("旧契約\n", encoding="utf-8")
    _publish_launch(sid, path, tmp_path / "handoff.md")
    path.write_text("現行契約\n新しい条件\n", encoding="utf-8")
    payload = {"session_id": sid, "cwd": str(tmp_path)}
    first = run_hook("pretooluse", {**payload, "tool_name": "Judge", "tool_input": {}})
    assert "全体作業契約が起動後に更新された" in first.stdout
    operation = {**payload, "tool_name": "Write", "tool_input": {"file_path": str(tmp_path / "artifact.md"), "content": "本文"}}
    edited = run_hook("pretooluse", operation)
    assert edited.returncode == 0
    assert 'permissionDecision": "deny' not in edited.stdout


def test_delegate_outside_registry_gets_no_contract_notice(monkeypatch):
    """登録簿に無い委譲先（組み込みの委譲機能の子など）へは、全体作業契約の案内と圧縮後の所在を出さない。"""
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    operation = {"session_id": "unregistered-delegate", "tool_name": "Judge", "tool_input": {}}
    assert "全体作業契約" not in run_hook("pretooluse", operation).stdout
    compact = run_hook(
        "rules_context", {"session_id": "unregistered-delegate", "hook_event_name": "SessionStart", "source": "compact"}
    )
    assert str(rules_context.SUBAGENT_PLAYBOOK_PATH) in compact.stdout
    assert "全体作業契約`" not in compact.stdout and "引き継ぎ記録`" not in compact.stdout


@pytest.mark.parametrize("mode", ["unreadable", "missing-delegate"])
def test_contract_diagnostic_reaches_public_response(tmp_path, monkeypatch, capsys, mode):
    path = tmp_path / "work-contract.md"
    monkeypatch.setattr(work_contract, "record_path", lambda *_args: path)
    if mode == "missing-delegate":
        monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
        path.write_text("目的: 全体\n", encoding="utf-8")
        _publish_launch("missing-delegate", path)
        path.unlink()
        assert pretooluse.main(json.dumps({"session_id": "missing-delegate", "tool_name": "Judge", "tool_input": {}})) == 0
    else:
        monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
        monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
        path.write_bytes(b"\xff")
        monkeypatch.setattr(rules_context.managed_temp, "resolve_session_temp", lambda *_args: tmp_path)
        assert (
            rules_context.main(
                json.dumps({"hook_event_name": "SessionStart", "source": "compact", "session_id": "unreadable-contract"})
            )
            == 0
        )
    context = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert str(path) in context
    assert {"unreadable": "UnicodeDecodeError", "missing-delegate": "委譲元"}[mode] in context
    if mode == "missing-delegate":
        assert "原本の所在と読取可能性を確認してください" in context
        assert "全文読み" not in context


def test_compaction_oversized_contract_delivers_location(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    path = tmp_path / "work-contract.md"
    path.write_text("要件" * 6000, encoding="utf-8")
    monkeypatch.setattr(work_contract, "record_path", lambda *_args: path)
    monkeypatch.setattr(rules_context.managed_temp, "resolve_session_temp", lambda *_args: tmp_path)
    assert (
        rules_context.main(json.dumps({"hook_event_name": "SessionStart", "source": "compact", "session_id": "large-contract"}))
        == 0
    )
    context = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert work_contract.short_notice(path) in context
    assert "原本から戻せる履歴を除いてください" in context
    assert "要件" * 10 not in context
