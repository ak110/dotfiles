import json
import pathlib

import pytest

from agent_toolkit._common.delegated_session import OWNER_SESSION_ENV
from agent_toolkit._hooks import posttooluse, work_contract
from agent_toolkit._testing.helpers import auto_message_opening_attributes
from agent_toolkit._testing.hook_output_contract import validate_hook_output
from agent_toolkit._testing.posttooluse_support import (
    _assert_tool_specific_posttooluse_registration,
    _registered_posttooluse_names,
    _run,
    _shell_payload,
)


def test_hooks_json_routes_tool_specific_processing_to_posttooluse() -> None:
    _assert_tool_specific_posttooluse_registration(_registered_posttooluse_names())


def test_posttooluse_registration_rejects_missing_webfetch() -> None:
    with pytest.raises(AssertionError):
        _assert_tool_specific_posttooluse_registration(_registered_posttooluse_names() - {"WebFetch", "*"})


@pytest.mark.parametrize("tool_name", ["Bash", "PowerShell"])
def test_persisted_shell_output_excerpt_is_replaced_by_unread_notice(tmp_path: pathlib.Path, tool_name: str) -> None:
    excerpt = "元の出力の先頭" * 100
    saved = str(tmp_path / "tool-results" / "b1.txt")
    payload = _shell_payload(
        tool_name, {"stdout": excerpt, "stderr": "警告", "persistedOutputPath": saved, "persistedOutputSize": 50000}
    )

    result = _run(payload, state_dir=tmp_path)

    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)["hookSpecificOutput"]
    assert validate_hook_output("PostToolUse", json.loads(result.stdout)) == []
    updated = output["updatedToolOutput"]
    assert excerpt not in updated["stdout"]
    assert saved in updated["stdout"] and "50000" in updated["stdout"]
    assert "絞って読んで" in updated["stdout"]
    assert "allow_large" not in updated["stdout"] and "file_path" not in updated["stdout"]
    assert {key: value for key, value in updated.items() if key != "stdout"} == {
        key: value for key, value in payload["tool_response"].items() if key != "stdout"
    }


@pytest.mark.parametrize("owner", [None, "parent"])
def test_writing_long_contract_returns_error(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], owner: str | None
) -> None:
    if owner is not None:
        monkeypatch.setenv(OWNER_SESSION_ENV, owner)
    contract = tmp_path / "work-contract.md"
    contract.write_text("長" * 4001, encoding="utf-8")
    monkeypatch.setattr(work_contract, "record_path", lambda _session: contract)
    payload = {
        "session_id": "long-contract",
        "hook_event_name": "PostToolUse",
        "tool_name": "Write",
        "tool_input": {"file_path": str(contract), "content": "本文"},
        "tool_response": {},
        "cwd": str(tmp_path),
    }
    for other in (
        {**payload, "agent_id": "child"},
        {**payload, "session_id": "read", "tool_name": "Read", "tool_input": {"file_path": str(contract)}},
        {**payload, "session_id": "shell", "tool_name": "Bash", "tool_input": {"command": f"cat {contract}"}},
    ):
        assert posttooluse.main(json.dumps(other)) == 0
        assert "4000文字" not in capsys.readouterr().out
    assert posttooluse.main(json.dumps(payload)) == 0
    output = json.loads(capsys.readouterr().out)
    assert validate_hook_output("PostToolUse", output) == []
    assert output["decision"] == "block"
    assert "作業契約が4000文字を超えています（4001文字）" in output["reason"] and str(contract) in output["reason"]


@pytest.mark.parametrize("envelope", ["ending-row", "child-body"])
@pytest.mark.parametrize("host", [{}, {"agent_id": "reviewee-child"}, {"runtime": "agy"}])
@pytest.mark.parametrize(("shell", "field"), [("Bash", "command"), ("exec_command", "cmd"), ("functions.exec_command", "cmd")])
def test_review_receipt_names_documents_from_wait_envelope(tmp_path, capsys, envelope, host, shell, field):
    root = tmp_path / "agent-basics"
    subject = root / "skills/reviewee-standards/SKILL.md"
    subject.parent.mkdir(parents=True)
    (root / "plugin.json").write_text('{"name":"agent-basics"}', encoding="utf-8")
    subject.write_text("レビューの本文\n", encoding="utf-8")
    required = ["agent-basics:review-standards/SKILL.md", "agent-basics:reviewee-standards/SKILL.md"]
    end = f"終了行: session_id=proof label=test-review status=completed read_requirements={json.dumps(required)}"
    if envelope == "child-body":
        end = f"本文開始: session_id=proof\n{end}\n本文終了: session_id=proof"
    base = {"session_id": f"wait-review-{envelope}", "cwd": str(tmp_path), **host}

    def observe(name, inputs, result):
        payload = {**base, "hook_event_name": "PostToolUse", "tool_name": name, "tool_input": inputs, "tool_response": result}
        assert posttooluse.main(json.dumps(payload)) == 0
        return capsys.readouterr().out

    early = observe(shell, {field: "atk agents wait"}, {"stdout": end})
    assert ("採否を判断する前に" in early) is (envelope == "ending-row" and bool(host))
    observe("Skill", {"skill": "agent-basics:review-standards"}, "起動")
    observe("Read", {"file_path": str(subject)}, {"file": {"content": "レビューの本文\n"}})
    subject.write_text("レビューの本文\n補足\n", encoding="utf-8")
    assert "採否を判断する前に" not in observe(shell, {field: "atk agents wait"}, {"stdout": end})


@pytest.mark.parametrize(
    ("tool_name", "response", "event"),
    [
        pytest.param("Bash", {"stdout": "短い出力"}, "PostToolUse", id="not-persisted"),
        pytest.param("Bash", {"stdout": "x", "persistedOutputPath": ""}, "PostToolUse", id="empty-path"),
        pytest.param("Read", {"stdout": "x", "persistedOutputPath": "/tmp/x.txt"}, "PostToolUse", id="other-tool"),
        pytest.param("Bash", {"stdout": "x", "persistedOutputPath": "/tmp/x.txt"}, "PostToolUseFailure", id="failure"),
    ],
)
def test_shell_output_without_persisted_path_is_left_unchanged(
    tmp_path: pathlib.Path, tool_name: str, response: dict, event: str
) -> None:
    payload = {**_shell_payload(tool_name, response), "hook_event_name": event}

    result = _run(payload, state_dir=tmp_path)

    assert result.returncode == 0, result.stderr
    assert "updatedToolOutput" not in result.stdout


@pytest.mark.parametrize(
    ("name", "content", "encoding", "warn"),
    [
        ("a.ps1", "Write-Host '日本語'\n", "utf-8", True),
        ("a.ps1", "Write-Host '日本語'\r\n", "utf-8", True),
        ("a.ps1", "Write-Host '日本語'", "utf-8", True),
        ("a.ps1.tmpl", "Write-Host 'café'\n", "utf-8", True),
        ("a.ps1", "Write-Host '日本語'\n", "utf-8-sig", False),
        ("a.ps1.tmpl", "Write-Host '日本語'\n", "utf-8-sig", False),
        ("a.ps1", "\ufeffWrite-Host '日本語'\n", "utf-8", False),
        ("a.ps1", "Write-Host 'x'\n", "utf-8", False),
        ("a.ps1.tmpl", "{{ .chezmoi.homeDir }}\n", "utf-8", False),
        ("a.txt", "日本語\n", "utf-8", False),
        ("missing.ps1", "日本語\n", None, False),
    ],
)
def test_powershell_warning_checks_saved_bom(tmp_path, name, content, encoding, warn):
    target = tmp_path / name
    if encoding:
        target.write_bytes(content.encode(encoding))
    payload = {
        "session_id": "powershell",
        "hook_event_name": "PostToolUse",
        "tool_name": "Write",
        "tool_input": {"file_path": name, "content": content},
        "cwd": str(tmp_path),
    }
    result = _run(payload)
    assert result.returncode == 0, result.stderr
    if not warn:
        assert not result.stdout
        return
    response = json.loads(result.stdout)
    context = response["hookSpecificOutput"]["additionalContext"]
    assert auto_message_opening_attributes(context) == {"source": "posttooluse", "kind": "warn"}
    assert response["systemMessage"] == context
    assert name in context
    assert "Windows PowerShell 5.1" in context
    assert "BOM付きUTF-8" in context
    assert "LF" not in context
    repeated = _run(payload)
    assert repeated.returncode == 0, repeated.stderr
    assert not repeated.stdout


def test_edit_fragment_does_not_indicate_missing_bom(tmp_path):
    (tmp_path / "a.ps1.tmpl").write_text("日本語", encoding="utf-8")
    result = _run(
        {
            "session_id": "powershell",
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": "a.ps1.tmpl", "new_string": "日本語"},
            "cwd": str(tmp_path),
        }
    )
    assert result.returncode == 0
    assert not result.stdout
