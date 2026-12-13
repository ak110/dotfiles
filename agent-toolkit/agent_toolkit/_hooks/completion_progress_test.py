import json
from pathlib import Path

import pytest

from agent_toolkit._atk import managed_temp
from agent_toolkit._common import mcp_environment, send_to_user
from agent_toolkit._hooks import completion_report_gate, run_skill_report_gate, stop
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.hook_output_contract import validate_hook_output
from agent_toolkit._testing.termination_evidence_support import (
    _register_child,
    _tool,
    human_input,
    public_decision,
    stop_payload,
)
from agent_toolkit._testing.termination_evidence_support import isolated_session as isolated_session

_REPORT = f"## 作業完了報告\n\n依頼を保存した。\n\n### 成果\n- 原稿を登録した。\n\n{send_to_user.COMPLETION_ENDING}"
_SESSION = "evidence-test"


def _stop(directory: Path, capsys: pytest.CaptureFixture[str], text: str, *, codex: bool, active: bool = False) -> dict:
    capsys.readouterr()
    payload = json.loads(stop_payload(directory, text, codex=codex))
    payload["stop_hook_active"] = active
    assert stop.main(json.dumps(payload)) == 0
    result = json.loads(capsys.readouterr().out)
    assert not validate_hook_output("Stop", result, host="codex" if codex else "claude-code")
    return result


def _shell(directory: Path, command: str, identifier: str = "save", *, codex: bool = False, code: int = 0) -> None:
    _tool(directory, identifier, "Bash", {"command": command}, {"exit_code": code}, codex=codex)


@pytest.mark.parametrize("codex", [True, False])
def test_recovery_then_report_without_repeating(tmp_path, capsys, codex):
    human_input(tmp_path, "first", "介入。伝言を送って")
    _shell(tmp_path, "atk wi process-loop tell 依頼", "tell", codex=codex, code=2)
    first = _stop(tmp_path, capsys, "送れなかった。", codex=codex)
    assert first["decision"] == "block" and "bugfix" in first["reason"]
    assert "decision" not in _stop(tmp_path, capsys, "未送信です。", codex=codex, active=True)
    _shell(tmp_path, "atk wi add --body-file request.md", codex=codex)
    second = _stop(tmp_path, capsys, "## 作業完了報告", codex=codex, active=True)
    assert second["decision"] == "block" and "作業完了報告" in second["reason"]
    assert "decision" not in _stop(tmp_path, capsys, _REPORT, codex=codex, active=True)


@pytest.mark.parametrize(
    ("command", "code"),
    [
        ("atk wi list", 0),
        ("atk wi add --dry-run", 0),
        ("atk wi edit --help", 0),
        ("atk wi add", 2),
        ("atk wi process-loop tell --status msg-1", 2),
        ("git commit --dry-run", 0),
        ("git add README", 0),
        ("false && atk wi add || true", 0),
    ],
)
def test_no_confirmed_delivery_obligation(tmp_path, capsys, command, code):
    human_input(tmp_path, "first", "介入について調べて")
    _shell(tmp_path, command, code=code)
    assert "decision" not in _stop(tmp_path, capsys, "確認した。", codex=False)


@pytest.mark.parametrize(
    ("text", "owed"),
    [
        (_REPORT, False),
        (_REPORT.replace("作業完了報告", "完了報告"), True),
        ("## 作業完了報告\n### 成果\n" + send_to_user.COMPLETION_ENDING, True),
        ("## 作業完了報告\n保存した。\n### 成果\n### 残件\nなし", True),
        ("途中報告", True),
    ],
)
def test_report_candidate_is_not_a_receipt(tmp_path, capsys, text, owed):
    human_input(tmp_path, "first", "実装して")
    _shell(tmp_path, "git commit -m 変更")
    assert ("decision" in _stop(tmp_path, capsys, text, codex=True)) is owed
    if not owed:
        assert _stop(tmp_path, capsys, "まだ途中です。", codex=True)["decision"] == "block"


@pytest.mark.parametrize("action", ["blocked", "cancel", "replace"])
def test_verified_termination_exception(tmp_path, capsys, action):
    human_input(tmp_path, "first", "介入して")
    _shell(tmp_path, "atk wi process-loop tell 依頼", "refusal", code=2)
    if action != "blocked":
        human_input(tmp_path, "second", "中止して")
    status, error = public_decision(
        tmp_path,
        dict(session_id=_SESSION, work_id="work-1", action=action, reason="続行できない", input_id="second", call_id="refusal"),
    )
    assert status == 0, error
    assert "decision" not in _stop(tmp_path, capsys, "未送信。", codex=False)


def test_unverified_work_precedes_report(tmp_path, capsys):
    human_input(tmp_path, "first", "実装して")
    _shell(tmp_path, "git commit -m 実装")
    contract = managed_temp.resolve_session_temp(_SESSION) / "work-contract.md"
    contract.write_text("## 完遂事項\n- 未検証: 公開入口\n", encoding="utf-8")
    assert "未検証" in _stop(tmp_path, capsys, "反映した。", codex=True)["reason"]
    contract.write_text("## 完遂事項\n", encoding="utf-8")
    assert "作業完了報告" in _stop(tmp_path, capsys, "検証した。", codex=True, active=True)["reason"]


@pytest.mark.parametrize("case", ["same", "previous", "failed", "draft", "other", "preflight", "alternate", "empty", "plain"])
def test_only_successful_report_after_result_counts(tmp_path, capsys, case):
    human_input(tmp_path, "first", "WIを登録して")
    _shell(tmp_path, "atk wi add --body-file request.md")
    report = _REPORT
    if case in {"alternate", "empty"}:
        report = "## 完了報告\n\n依頼を保存した。\n\n### 見送り\n\n- 現物での確認は未確認。"
        if case == "empty":
            report = report.replace("- 現物での確認は未確認。", "")
    if case == "plain":
        report = "依頼を保存した。"
    tool = send_to_user.CLAUDE_TOOL_NAME
    entries = [
        {
            "type": "assistant",
            "message": {
                "content": [
                    dict(
                        type="tool_use",
                        id="send",
                        name=tool + ("_preflight" if case == "preflight" else ""),
                        input={"kind": "completion", "message": report},
                    )
                ]
            },
        }
    ]
    if case != "draft":
        entries.append(
            {
                "type": "user",
                "message": {
                    "content": [dict(type="tool_result", tool_use_id="send", content=json.dumps({"ok": case != "failed"}))]
                },
            }
        )
    if case == "previous":
        entries.append({"type": "user", "message": {"content": "別の依頼"}})
    if case == "other":
        entries.append({"type": "user", "message": {"content": [dict(type="tool_result", tool_use_id="save", content="成功")]}})
    (tmp_path / "transcript.jsonl").write_text("".join(json.dumps(x) + "\n" for x in entries), encoding="utf-8")
    assert ("decision" in _stop(tmp_path, capsys, "…", codex=False)) is (case not in {"same", "alternate", "plain"})


@pytest.mark.usefixtures("leaf_git_commands")
@pytest.mark.parametrize("codex", [False, True])
def test_saved_run_report_needs_filename_only(tmp_path, capsys, monkeypatch, codex):
    human_input(tmp_path, "first", "介入。登録して")
    _shell(tmp_path, "atk wi add --body-file request.md", codex=codex)
    notes = git_repository.init_repository(tmp_path / "notes")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv(run_skill_report_gate.RUN_ID_ENV, "run-1")
    monkeypatch.setenv(mcp_environment.SESSION_START_INPUT_ENV, json.dumps({"skill": "intervene"}))
    missing = _stop(tmp_path, capsys, "…", codex=codex)
    assert missing["decision"] == "block" and "run_skill_report_gate" not in str(missing)
    path = notes / "2026/12/20261212-123456-001.md"
    path.parent.mkdir(parents=True)
    path.write_text(
        "---\nstate: inbox\ntype: uwi\nsource: run-skill\nscope: agent-toolkit:intervene\n"
        "run_skill_report: true\nrun_skill_run_id: run-1\n---\n報告\n",
        encoding="utf-8",
    )
    git_repository.commit_all(notes, "報告")
    assert "作り直さず" in _stop(tmp_path, capsys, "登録した。", codex=codex, active=True)["reason"]
    assert "decision" not in _stop(tmp_path, capsys, path.name, codex=codex, active=True)
    assert completion_report_gate.completion_prerequisite(json.loads(stop_payload(tmp_path, "")), _SESSION, path.name) is None


@pytest.mark.parametrize("codex", [False, True])
def test_uncollected_delegate_and_active_background_wait(tmp_path, capsys, codex):
    human_input(tmp_path, "first", "調査を依頼して結果を確認して")
    _register_child("main")
    if not codex:
        payload = json.loads(stop_payload(tmp_path, "調査待ちです。"))
        payload["background_tasks"] = [{"id": "task-1", "type": "Bash", "status": "running"}]
        assert "decision" not in stop.evaluate(json.dumps(payload))
    assert "child-1" in _stop(tmp_path, capsys, "依頼した。", codex=codex)["reason"]


def test_previous_result_does_not_force_report_for_a_new_question(tmp_path, capsys):
    human_input(tmp_path, "first", "計画を作って")
    _shell(tmp_path, "atk run-script wi-processing-list-create -- --name plan")
    assert "decision" not in _stop(tmp_path, capsys, _REPORT, codex=False)
    human_input(tmp_path, "second", "この言葉の意味は？")
    assert "decision" not in _stop(tmp_path, capsys, "作業項目のことです。", codex=False)


def test_codex_unknown_exit_cannot_prove_a_save(tmp_path, capsys):
    human_input(tmp_path, "first", "介入して")
    _tool(tmp_path, "unknown", "Bash", {"command": "atk wi add --body-file file.md"}, "成功: 保存した。", codex=True)
    assert "decision" not in _stop(tmp_path, capsys, "受け付けた。", codex=True)


def test_no_report_loop_while_work_is_unresolved(tmp_path, capsys, monkeypatch):
    human_input(tmp_path, "first", "介入。元の指摘を確認して")
    _shell(tmp_path, "atk wi add --body-file request.md")
    contract = managed_temp.resolve_session_temp(_SESSION) / "work-contract.md"
    contract.write_text("## 完遂事項\n- 未処理の是正: 保存の失敗\n", encoding="utf-8")
    monkeypatch.setenv(run_skill_report_gate.RUN_ID_ENV, "run-1")
    monkeypatch.setenv(mcp_environment.SESSION_START_INPUT_ENV, json.dumps({"skill": "intervene"}))
    assert "bugfix" in _stop(tmp_path, capsys, "受け付けた。", codex=True)["reason"]
    assert not _stop(tmp_path, capsys, "引き続き確認中。", codex=True, active=True)
