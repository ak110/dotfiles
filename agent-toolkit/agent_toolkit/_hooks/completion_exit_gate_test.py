"""完了報告の送達後に自動終了の要求を呼ばずに終えるターンの遮断を、発話とStopのhookの入出力で確かめる。  pyfltr: allow-comment

実例（`add-awi-by-user`の明示の起動、同じ作業への追加の要件、回答済みの質問、完了報告の送達、終了要求なし）を縮約した。
"""

import json
import pathlib

import pytest

from agent_toolkit._common import completion_exit, session_state
from agent_toolkit._hooks import stop, user_prompt_submit
from agent_toolkit._hooks.termination_evidence_state import STATE_KEY

_SESSION = "completion-exit-gate"
_SEND = "mcp__plugin_agent-toolkit_agents_server__send_to_user"


def _human(text: str) -> dict:
    return {"type": "user", "origin": {"kind": "human"}, "message": {"content": text}}


def _queued(text: str) -> dict:
    return {
        "type": "attachment",
        "uuid": "queued",
        "attachment": {"type": "queued_command", "prompt": text, "origin": {"kind": "human"}},
    }


def _call(call: str, name: str, args: dict, result: str, *, error: bool = False) -> list[dict]:
    return [
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": call, "name": name, "input": args}]}},
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": call, "content": result, "is_error": error}]},
        },
    ]


def _report(call: str, *, ok: bool = True) -> list[dict]:
    return _call(call, _SEND, {"kind": "completion", "message": "AWIを1件登録した。"}, json.dumps({"id": "x", "ok": ok}))


def _question(call: str) -> list[dict]:
    return _call(call, "AskUserQuestion", {"questions": [{"question": "方針は合っていますか？"}]}, "回答: はい")


def _bash(call: str, command: str) -> list[dict]:
    return _call(call, "Bash", {"command": command}, "")


def _write(path: pathlib.Path, entries: list[dict]) -> None:
    with path.open("a", encoding="utf-8") as stream:
        stream.writelines(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries)


def _prompt(path: pathlib.Path, text: str, capsys: pytest.CaptureFixture[str]) -> None:
    payload = {"session_id": _SESSION, "cwd": "/", "prompt": text, "transcript_path": str(path)}
    assert user_prompt_submit.main(json.dumps(payload)) == 0
    capsys.readouterr()
    _write(path, [_human(text)])


def _stop(path: pathlib.Path, **extra: object) -> stop.StopHookResult:
    payload = {"session_id": _SESSION, "transcript_path": str(path), "stop_hook_active": False, "last_assistant_message": "…"}
    return stop.evaluate(json.dumps({**payload, **extra}))


@pytest.fixture(name="transcript")
def _transcript(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
    for key in ("AGENT_TOOLKIT_DELEGATED_SESSION", "AGENT_TOOLKIT_OWNER_SESSION"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv(completion_exit.DISABLE_ENV, raising=False)
    monkeypatch.setenv(completion_exit.LAUNCH_ENV, "a" * 32)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    for name in stop.CHECK_MODULE_NAMES:
        if name != "completion_exit_gate":
            monkeypatch.setattr(
                stop.importlib.import_module(f"agent_toolkit._hooks.{name}"), "evaluate", lambda *_a, **_k: ("approve", "")
            )
    path = tmp_path / "transcript.jsonl"
    path.write_text(json.dumps({"type": "system", "subtype": "init"}) + "\n", encoding="utf-8")
    return path


def _example(
    path: pathlib.Path, capsys: pytest.CaptureFixture[str], *, launch: str = "/agent-toolkit:atk-mode add-awi-by-user 直して"
) -> None:
    _prompt(path, launch, capsys)
    _write(
        path, [_queued("完成条件は手段に依存しないものであるべき"), *_question("ask"), *_bash("save", "atk wi add draft.md")]
    )


@pytest.mark.parametrize(
    "launch", ["/agent-toolkit:atk-mode add-awi-by-user 直して", "/atk-mode implement 直して", "/process-user-comments"]
)
def test_blocks_until_exit_is_requested(transcript, capsys, launch):
    _example(transcript, capsys, launch=launch)
    _write(transcript, _report("report"))

    blocked = _stop(transcript)
    assert blocked.get("decision") == "block"
    assert "atk agents-exit-session --after-completion" in str(blocked["reason"])
    assert "terminalSequence" not in blocked
    # 遮断を受けた続きのStopでは重ねて止めない。 pyfltr: allow-comment
    assert "decision" not in _stop(transcript, stop_hook_active=True)

    _write(transcript, _bash("exit", "atk agents-exit-session --after-completion"))
    assert "decision" not in _stop(transcript)


@pytest.mark.parametrize(
    "case",
    [
        "failed-delivery",
        "no-delivery",
        "other-work",
        "unnamed",
        "finished-before",
        "question-after-report",
        "unanswered-question",
        "uwi-saved",
        "compaction-reserved",
        "recorded-wait",
        "unknown-state",
        "direct-launch",
        "keep-session",
        "subagent",
    ],
)
def test_does_not_block(transcript, capsys, monkeypatch, case):
    if case == "other-work":
        _example(transcript, capsys, launch="/atk-mode process-wi")
    elif case == "unnamed":
        _prompt(transcript, "この設定を直して", capsys)
    else:
        _example(transcript, capsys)
    if case == "finished-before":
        # 名指しした作業の報告を送った後、起動なしで別の作業へ移った。 pyfltr: allow-comment
        _write(transcript, _report("first"))
        _prompt(transcript, "別件で、READMEの誤字を直して", capsys)
    if case == "unanswered-question":
        _write(
            transcript,
            [
                {
                    "type": "assistant",
                    "message": {"content": [{"type": "tool_use", "id": "open", "name": "AskUserQuestion", "input": {}}]},
                }
            ],
        )
    if case == "uwi-saved":
        _write(transcript, _bash("uwi", "atk wi add --type uwi --question-type confirm draft.md"))
    if case != "no-delivery":
        _write(transcript, _report("report", ok=case != "failed-delivery"))
    if case == "compaction-reserved":
        # 完了報告の後に圧縮を予約して会話を続ける。 pyfltr: allow-comment
        reserve = 'tools["mcp__plugin_agent-toolkit_agents_server__compact_conversation"]({resume: true})'
        _write(transcript, _call("compact", "REPL", {"code": reserve}, ""))
    if case == "question-after-report":
        _write(transcript, _question("after"))
    if case == "recorded-wait":

        def wait(state: dict) -> dict:
            state[STATE_KEY]["works"]["work-9"] = {"decisions": [{"action": "wait"}]}
            state[STATE_KEY]["current_work"] = "work-9"
            return state

        session_state.update_state(_SESSION, wait)
    if case == "unknown-state":

        def drop(state: dict) -> dict:
            del state[STATE_KEY]["works"]
            return state

        session_state.update_state(_SESSION, drop)
    if case == "direct-launch":
        monkeypatch.delenv(completion_exit.LAUNCH_ENV)
    if case == "keep-session":
        monkeypatch.setenv(completion_exit.DISABLE_ENV, "1")

    result = _stop(transcript, **({"agent_id": "child"} if case == "subagent" else {}))
    assert "decision" not in result


@pytest.mark.parametrize(
    "call",
    [
        ("Bash", {"command": "rg -n mcp__plugin_agent-toolkit_agents_server__compact_conversation agent-toolkit"}),
        ("Read", {"file_path": "/repo/agent-toolkit/hooks/compact_conversation.ts"}),
        ("REPL", {"code": 'await searchTools("mcp__plugin_agent-toolkit_agents_server__compact_conversation")'}),
    ],
)
def test_blocks_when_compaction_is_only_mentioned(transcript, capsys, call):
    # 圧縮の予約の名前を含むだけの呼び出しは予約ではないため、終了要求を求める。 pyfltr: allow-comment
    _example(transcript, capsys)
    _write(transcript, [*_report("report"), *_call("mention", call[0], call[1], "")])
    assert _stop(transcript).get("decision") == "block"


def test_direct_compaction_call_is_a_wait(transcript, capsys):
    _example(transcript, capsys)
    tool = "mcp__plugin_agent-toolkit_agents_server__compact_conversation"
    _write(transcript, [*_report("report"), *_call("compact", tool, {"resume": True}, "")])
    assert "decision" not in _stop(transcript)
