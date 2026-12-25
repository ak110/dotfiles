import json
import pathlib
import subprocess
import uuid
from typing import Any

import pytest

from agent_toolkit._atk.managed_temp.creation import resolve_session_temp
from agent_toolkit._common import completion_exit, session_state, uwi_watch
from agent_toolkit._common.send_to_user import COMPLETION_ENDING
from agent_toolkit._hooks import completion_waits, stop, user_prompt_submit
from agent_toolkit._testing import isolation
from agent_toolkit._testing.helpers import repl_send_to_user_entries
from agent_toolkit._testing.pretooluse_support import _run

_LAUNCH = "a" * 32
_SEND = "mcp__plugin_agent-toolkit_agents_server__send_to_user"
_QUEUED = {"type": "attachment", "attachment": {"type": "queued_command", "prompt": "続き", "origin": {"kind": "human"}}}
_COMPACT = "mcp__plugin_agent-toolkit_agents_server__compact_conversation"


@pytest.fixture(autouse=True)
def _dialogue(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    for name in ("AGENT_TOOLKIT_DELEGATED_SESSION", "AGENT_TOOLKIT_OWNER_SESSION", "AGENT_TOOLKIT_RUN_SKILL_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv(completion_exit.DISABLE_ENV, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv(completion_exit.LAUNCH_ENV, _LAUNCH)


def _human(text: str) -> dict[str, Any]:
    name, _, arguments = text.removeprefix("/").partition(" ")
    if text.startswith("/"):
        text = (
            f"<command-message>{name}</command-message>\n<command-name>/{name}</command-name>\n"
            f"<command-args>{arguments}</command-args>"
        )
    message = {"role": "user", "content": text}
    return {"type": "user", "uuid": str(uuid.uuid4()), "origin": {"kind": "human"}, "message": message}


def _call(name: str, arguments: dict[str, Any], *, ok: bool = True) -> list[dict[str, Any]]:
    identifier = uuid.uuid4().hex
    use = {"type": "tool_use", "id": identifier, "name": name, "input": arguments}
    reply = json.dumps({"ok": ok, "id": "b" * 32})
    result = {
        "type": "tool_result",
        "tool_use_id": identifier,
        "is_error": not ok,
        "content": [{"type": "text", "text": reply}],
    }
    return [{"type": "assistant", "message": {"content": [use]}}, {"type": "user", "message": {"content": [result]}}]


def _report(*, ok: bool = True) -> list[dict[str, Any]]:
    return _call(_SEND, {"kind": "completion", "message": "結論。"}, ok=ok)


class _Conversation:
    def __init__(self, directory: pathlib.Path) -> None:
        self.session = str(uuid.uuid4())
        self.path = directory / f"{self.session}.jsonl"
        self.rows: list[dict[str, Any]] = []

    def submit(self, text: str) -> None:
        self.rows.append(_human(text))
        user_prompt_submit.main(json.dumps({"session_id": self.session, "prompt": text}))

    def stop(self, answer: str = "終わりました。", **payload: Any) -> dict[str, Any]:
        ended = {"content": [{"type": "text", "text": answer}], "stop_reason": "end_turn"}
        rows = [*self.rows, {"type": "assistant", "message": ended}]
        self.path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        given = {"session_id": self.session, "transcript_path": str(self.path), "background_tasks": []}
        return dict(stop.evaluate(json.dumps({**given, "last_assistant_message": answer, **payload})))

    def request_exit(self) -> pathlib.Path:
        path = completion_exit.state_path(_LAUNCH)
        assert path is not None
        path.parent.mkdir(parents=True, exist_ok=True)
        completion_exit.write_state(path, {"status": "requested", "session": self.session})
        return path


@pytest.fixture(name="conversation")
def _conversation(tmp_path: pathlib.Path) -> _Conversation:
    return _Conversation(tmp_path)


@pytest.mark.parametrize(
    "command",
    [
        "/atk-mode",
        "/atk-mode 今どういう条件?",
        "/agent-toolkit:atk-mode intervene 伝えて",
        "/add-awi-by-user 要望",
        "/implement 直して",
        "/process-user-comments",
        "/intervene 伝えて",
    ],
)
def test_a_dialogue_continues_once_and_exits_after_the_report(conversation: _Conversation, command: str) -> None:
    conversation.submit(command)
    settled = '<event kind="repl-eval" at="2026-12-25T00:00:00.000Z" eval="1" ms="1" status="settled"></event>'
    conversation.rows.append({"type": "queue-operation", "operation": "enqueue", "content": settled})
    forgotten = conversation.stop()
    assert forgotten["decision"] == "block" and "完了報告" in forgotten["reason"]
    assert "decision" not in conversation.stop(stop_hook_active=True), "同じ発話では繰り返さない"

    conversation.submit("続けて")
    assert conversation.stop()["decision"] == "block", "次の発話では改めて確かめる"

    conversation.rows += _report()
    state = conversation.request_exit()
    assert "decision" not in conversation.stop()
    approved = completion_exit.read_state(state)
    assert approved["status"] == "approved"
    assert completion_exit.reports(conversation.rows)[approved["call"]] == f"結論。\n\n{COMPLETION_ENDING}"


@pytest.mark.parametrize("text", ["これも [Image #1]", ""])
@pytest.mark.parametrize("interrupting", [False, True])
def test_an_input_with_an_image_needs_its_own_report(conversation: _Conversation, text: str, interrupting: bool) -> None:
    conversation.submit("/atk-mode 質問")
    conversation.rows += _report()
    content = [*([{"type": "text", "text": text}] if text else []), {"type": "image", "source": {}}]
    entry = {**_human(""), "message": {"role": "user", "content": content}}
    if interrupting:
        queued = {"type": "queued_command", "prompt": content, "origin": {"kind": "human"}}
        entry = {"type": "attachment", "uuid": str(uuid.uuid4()), "attachment": queued}
    conversation.rows.append(entry)
    skill = [{"type": "text", "text": "スキルの本文"}]
    conversation.rows.append({**_human(""), "isMeta": True, "message": {"role": "user", "content": skill}})
    conversation.rows += _call("Bash", {"command": "true"})
    assert conversation.stop()["decision"] == "block"
    assert "decision" not in conversation.stop()


@pytest.mark.parametrize("command", ["/atk-mode process-wi", "/process-loop", "/export-session", "ふつうの依頼"])
def test_other_conversations_are_not_urged(conversation: _Conversation, command: str) -> None:
    conversation.submit(command)
    assert "decision" not in conversation.stop()


@pytest.mark.parametrize("name", ["CLAUDE_CODE_ENTRYPOINT", "AGENT_TOOLKIT_DELEGATED_SESSION"])
def test_a_headless_or_delegated_session_is_not_urged(
    conversation: _Conversation, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    conversation.submit("/atk-mode")
    monkeypatch.setenv(name, "sdk-cli" if name == "CLAUDE_CODE_ENTRYPOINT" else "1")
    assert "decision" not in conversation.stop()


@pytest.mark.parametrize("wait", ["background", "delegation", "compaction", "question", "queued-input"])
def test_waiting_neither_urges_nor_exits(conversation: _Conversation, monkeypatch: pytest.MonkeyPatch, wait: str) -> None:
    conversation.submit("/atk-mode")
    payload: dict[str, Any] = {}
    if wait == "background":
        payload["background_tasks"] = [{"id": "b1", "type": "shell", "status": "running"}]
    elif wait == "delegation":
        monkeypatch.setattr(completion_waits, "has_running_delegations", lambda _session: True)
    elif wait == "compaction":
        conversation.rows += _call(_COMPACT, {})
    elif wait == "queued-input":
        conversation.rows.append({"type": "queue-operation", "operation": "enqueue", "content": "/implement 続き"})
    else:
        uwi_watch.add(conversation.session, ["20260101-000000-001.md"])
    assert "decision" not in conversation.stop(**payload)

    conversation.rows += _report()
    state = conversation.request_exit()
    assert "decision" not in conversation.stop(**payload)
    assert not state.exists()


@pytest.mark.parametrize(
    ("case", "approved"),
    [
        ("report", True),
        ("repl", True),
        ("ordinary-conversation", True),
        ("failed", False),
        ("later-input", False),
        ("not-completion", False),
        ("other-session", False),
        ("kept", False),
        ("run-skill", False),
        ("process-wi", False),
    ],
)
def test_only_a_delivered_report_of_this_turn_exits(
    conversation: _Conversation, monkeypatch: pytest.MonkeyPatch, case: str, approved: bool
) -> None:
    conversation.submit({"ordinary-conversation": "依頼", "process-wi": "/atk-mode process-wi"}.get(case, "/atk-mode"))
    if case == "repl":
        conversation.rows += repl_send_to_user_entries("call-a", {"kind": "completion", "message": "結論。"}, ok=True)
    elif case == "not-completion":
        conversation.rows += _call(_SEND, {"message": "途中"})
    else:
        conversation.rows += _report(ok=case != "failed")
    if case == "later-input":
        conversation.rows.append(_QUEUED)
    state = conversation.request_exit()
    if case == "other-session":
        completion_exit.write_state(state, {"status": "requested", "session": "other"})
    if case == "kept":
        monkeypatch.setenv(completion_exit.DISABLE_ENV, "1")
    if case == "run-skill":
        monkeypatch.setenv("AGENT_TOOLKIT_RUN_SKILL_ID", "run-1")
    conversation.stop()
    assert (completion_exit.read_state(state).get("status") == "approved") is approved


@pytest.mark.parametrize("arrived", ["during-the-turn", "next-turn"])
def test_a_report_sent_before_a_background_result_is_not_enough(conversation: _Conversation, arrived: str) -> None:
    conversation.submit("/atk-mode")
    conversation.rows += _report()
    notice = "<task-notification><task-id>b1</task-id></task-notification>"
    if arrived == "next-turn":
        running = [{"id": "b1", "type": "shell", "status": "running"}]
        assert "decision" not in conversation.stop(background_tasks=running)
        conversation.rows.append({"type": "user", "uuid": "n1", "message": {"role": "user", "content": notice}})
    else:
        queued = {"type": "queued_command", "commandMode": "task-notification", "prompt": notice}
        conversation.rows.append({"type": "attachment", "attachment": queued})
    assert conversation.stop()["decision"] == "block"
    conversation.rows += _report()
    state = conversation.request_exit()
    assert "decision" not in conversation.stop()
    assert completion_exit.read_state(state)["status"] == "approved"


def test_an_approval_is_withdrawn_when_the_turn_goes_on(conversation: _Conversation) -> None:
    conversation.submit("/atk-mode")
    conversation.rows += _report()
    state = conversation.request_exit()
    conversation.stop()
    conversation.stop(background_tasks=[{"id": "b1", "type": "shell", "status": "running"}])
    assert not state.exists()


@pytest.mark.parametrize("removed", [True, False])
def test_scheduled_tasks_hold_the_exit_once(conversation: _Conversation, removed: bool) -> None:
    conversation.submit("/atk-mode")
    conversation.rows += _report()
    state = conversation.request_exit()
    held = conversation.stop(session_crons=[{"id": "c1"}])
    assert "送り直さない" in held["systemMessage"]
    assert "systemMessage" not in conversation.stop(session_crons=[] if removed else [{"id": "c1"}])
    assert completion_exit.read_state(state).get("status") == ("approved" if removed else None)


def test_a_report_in_the_answer_is_enough_when_the_screen_refuses(conversation: _Conversation) -> None:
    conversation.submit("/atk-mode")
    answer = f"結論。\n\n{COMPLETION_ENDING}"
    assert conversation.stop(answer)["decision"] == "block"
    conversation.submit("続けて")
    conversation.rows += _report(ok=False)
    assert "decision" not in conversation.stop(answer)


@pytest.mark.parametrize(
    ("answer", "blocked"),
    [("終わりました。", True), (f"結論。\n\n{COMPLETION_ENDING}", False), ("**Q1** - どちらにしますか？", False)],
)
def test_codex_is_urged_once_per_turn(conversation: _Conversation, answer: str, blocked: bool) -> None:
    turn = {"turn_id": "turn-1"}
    user_prompt_submit.main(json.dumps({"session_id": conversation.session, "prompt": "$atk-mode 依頼", **turn}))
    assert ("decision" in conversation.stop(answer, **turn)) is blocked
    assert "decision" not in conversation.stop(answer, **turn)


def test_the_last_command_decides_how_the_conversation_ends(conversation: _Conversation) -> None:
    for command, expected in (
        ("/atk-mode", True),
        ("/atk-mode process-wi", False),
        ("ふつうの発話", False),
        ("/implement", True),
    ):
        conversation.submit(command)
        assert session_state.ends_with_report(session_state.read_state(conversation.session)) is expected


def test_an_unresolved_correction_holds_only_the_first_completion_report(conversation: _Conversation) -> None:
    conversation.submit("そこは違う")
    conversation.stop("分類: 是正")
    directory = resolve_session_temp(conversation.session)
    origin = directory / "correction.md"
    origin.write_text(f"出所: claude:{conversation.session}:1\n", encoding="utf-8")
    (directory / "work-contract.md").write_text(f"## 完遂事項\n\n- 未処理の是正: 直す（{origin}）\n", encoding="utf-8")

    def send(**extra: str) -> dict[str, Any]:
        given = {"session_id": conversation.session, "transcript_path": str(conversation.path), "tool_name": _SEND}
        result = _run({**given, "tool_input": {"message": "直した。", **extra}})
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)["hookSpecificOutput"]

    assert send()["permissionDecision"] == "allow"
    held = send(kind="completion")
    assert held["permissionDecision"] == "deny"
    assert "未処理の是正" in held["permissionDecisionReason"] and "body_ref" in held["permissionDecisionReason"]
    assert send(kind="completion")["permissionDecision"] == "allow"


_HOOKS = pathlib.Path(__file__).resolve().parents[2] / "hooks"
_SCREEN = """
import * as fs from "node:fs";
const [module, step, session] = process.argv.slice(1);
const { register, requestCompletionExit } = await import(module);
const handlers = {}, commands = [];
register((event, ...rest) => { handlers[event] = rest.at(-1); });
const $ = {
  env: { get: async (name) => process.env[name] },
  fs: {
    exists: async (path) => fs.existsSync(path),
    read: async (path) => fs.readFileSync(path, "utf-8"),
    write: async (path, text) => fs.writeFileSync(path, text),
  },
  session: { id: async () => session, surfaces: async () => ["terminal"] },
  state: { get: async () => ({ value: undefined }) },
  ui: { toast: (text) => commands.push(text) },
  command: { run: async ({ command }) => commands.push(command) },
};
if (step !== "turn-end") await requestCompletionExit($, session);
if (step.startsWith("approve")) {
  const input = { text: "続き", origin: { kind: "composer" } };
  if (step === "approve-after-input") await handlers["prompt.submit"]($, input, async () => ({}));
  const { CLAUDE_CONFIG_DIR: root, AGENT_TOOLKIT_COMPLETION_LAUNCH_ID: launch } = process.env;
  const path = `${root}/agent-toolkit-function-hooks/completion-exit-${launch}.txt`;
  fs.writeFileSync(path, JSON.stringify({ status: "approved", session }));
}
if (step !== "report") await handlers["turn.complete"]($, { isAborted: false }, async () => ({}));
process.stdout.write(JSON.stringify(commands));
"""


def _screen(step: str, session: str, config: pathlib.Path) -> list[str]:
    completed = subprocess.run(
        ["node", "--input-type=module", "-e", _SCREEN, (_HOOKS / "session_exit.ts").as_uri(), step, session],
        capture_output=True,
        check=False,
        encoding="utf-8",
        timeout=60,
        env=isolation.build_host_environ() | {"CLAUDE_CONFIG_DIR": str(config), completion_exit.LAUNCH_ENV: _LAUNCH},
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


@pytest.mark.parametrize("running", [False, True])
def test_the_report_alone_closes_the_terminal_after_the_turn(
    conversation: _Conversation, tmp_path: pathlib.Path, running: bool
) -> None:
    assert "await requestCompletionExit($, sessionId)" in (_HOOKS / "ui_requests.tsx").read_text(encoding="utf-8")
    (tmp_path / "agent-toolkit-function-hooks").mkdir()
    conversation.submit("/atk-mode 今どういう条件?")
    conversation.rows += _report()
    assert _screen("report", conversation.session, tmp_path) == []
    conversation.stop(background_tasks=[{"id": "b1", "type": "shell", "status": "running"}] if running else [])
    assert _screen("turn-end", conversation.session, tmp_path) == ([] if running else ["exit"])


@pytest.mark.parametrize(("step", "commands"), [("approve", ["exit"]), ("approve-after-input", [])])
def test_an_approval_written_after_a_new_input_does_not_exit(tmp_path: pathlib.Path, step: str, commands: list[str]) -> None:
    (tmp_path / "agent-toolkit-function-hooks").mkdir()
    assert _screen(step, "session", tmp_path) == commands
