"""スキルの未起動の案内（原因分析の記述・是正の分類・外部資料からのAWI起草）をhookの入出力で確かめる。  pyfltr: allow-comment

案内は発行元（`source`）の属性の数で数え、文面は期待値に使わない。
起動の観測はPostToolUse、案内はPreToolUseとStopの実際の入口を通す。
"""

from __future__ import annotations

import json
import pathlib
import shlex

import pytest

from agent_toolkit._common.full_reads import shell_full_reads
from agent_toolkit._hooks import termination_evidence
from agent_toolkit._testing.pretooluse_support import _run, _run_hook_in_process, _run_posttooluse

_SESSION = "7d0e6f3a-55c1-4a8e-9f4e-2b8c1d0a9e11"
_ROOT_CAUSE = "bugfix-root-cause"
_CORRECTION = "bugfix-correction"
_CLASSIFICATION = "correction-classification-missing"
_INTAKE = "intake-request-launch"
_PUBLISH = "publish-changes-launch"
_RECORD = "correction-record"
_START = "mcp__plugin_agent-toolkit_agents_server__start"
_REPORT = "mcp__plugin_agent-toolkit_agents_server__send_to_user"
_UTTERANCE = "src/example.py の戻り値が違います。条件を確かめて直してください。"
_SKILL_BODY = "---\nname: {name}\n---\n\n# {name}\n\n手順の本文。\n"


def _assistant(*blocks: dict) -> dict:
    return {"type": "assistant", "message": {"content": list(blocks)}}


def _call(name: str, args: dict, identifier: str) -> dict:
    return _assistant({"type": "tool_use", "name": name, "id": identifier, "input": args})


def _result(identifier: str, *, failed: bool = False) -> dict:
    return {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "tool_use_id": identifier, "is_error": failed}]},
    }


def _count(text: str, source: str) -> int:
    return text.count(f'source="{source}"')


class Case:
    def __init__(self, directory: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.directory = directory
        self.path = directory / "transcript.jsonl"
        self.path.touch()
        monkeypatch.setenv("XDG_STATE_HOME", str(directory / "state"))
        monkeypatch.setenv("XDG_CACHE_HOME", str(directory / "cache"))
        monkeypatch.setenv("LOCALAPPDATA", str(directory / "state"))
        monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)

    def base(self, **extra: object) -> dict:
        return {"session_id": _SESSION, "transcript_path": str(self.path), "cwd": str(self.directory), **extra}

    def append(self, *entries: dict) -> None:
        with self.path.open("a", encoding="utf-8") as stream:
            for entry in entries:
                stream.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def turn(self, identifier: str, response: str | None = None) -> None:
        human = {"type": "user", "origin": {"kind": "human"}, "message": {"content": _UTTERANCE}, "uuid": identifier}
        self.append(human, *([_assistant({"type": "text", "text": response})] if response is not None else []))

    def skill_file(self, plugin: str, skill: str) -> pathlib.Path:
        root = self.directory / "plugins" / plugin
        manifest = root / ".claude-plugin" / "plugin.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({"name": plugin}), encoding="utf-8")
        path = root / "skills" / skill / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_SKILL_BODY.format(name=skill), encoding="utf-8")
        return path

    def pre(self, tool_name: str, tool_input: dict, **extra: object) -> str:
        response = _run({**self.base(**extra), "tool_name": tool_name, "tool_input": tool_input}, {})
        assert response.returncode == 0 and not response.stderr
        output = json.loads(response.stdout) if response.stdout else {}
        hook_output = output.get("hookSpecificOutput", {})
        assert hook_output.get("permissionDecision") != "deny"
        return hook_output.get("additionalContext", "")

    def post(self, tool_name: str, tool_input: dict, tool_response: object, **extra: object) -> None:
        payload = {
            **self.base(**extra),
            "hook_event_name": "PostToolUse",
            "tool_name": tool_name,
            "tool_input": tool_input,
            "tool_response": tool_response,
        }
        payload.setdefault("tool_use_id", f"post-{tool_name}")
        assert _run_posttooluse(payload, {}).returncode == 0

    def stop(self, last_message: str) -> dict:
        payload = {**self.base(), "hook_event_name": "Stop", "last_assistant_message": last_message}
        response = _run_hook_in_process("stop", payload, {})
        assert response.returncode == 0
        return json.loads(response.stdout) if response.stdout.strip() else {}

    def compact(self) -> None:
        payload = {**self.base(), "hook_event_name": "SessionStart", "source": "compact"}
        assert _run_hook_in_process("rules_context", payload, {}).returncode == 0

    def launch(self, prompt: str, work: str | None) -> None:
        self.append({"type": "user", "origin": {"kind": "human"}, "message": {"content": prompt}, "uuid": prompt[:8]})
        termination_evidence.observe_user(json.dumps({**self.base(), "prompt": prompt}), named_work=work)

    def start_skill(self, skill: str, *, tool_use_id: str = "skill-call") -> None:
        """REPLの内側の呼び出しはセッション記録に残さず、PostToolUseだけで再現する。  pyfltr: allow-comment"""
        if not tool_use_id.startswith("repl_"):
            self.append(_call("Skill", {"skill": skill}, tool_use_id), _result(tool_use_id))
        response = {"success": True, "commandName": skill}
        self.post("Skill", {"skill": skill}, response, tool_use_id=tool_use_id)


_ROOT_CAUSE_WRITES = {
    "write": ("Write", lambda path: {"file_path": str(path), "content": "# 件名\n\n## 原因分析\n\n- 期待: 値\n"}),
    "edit": ("Edit", lambda path: {"file_path": str(path), "old_string": "本文", "new_string": "## 原因分析\n本文"}),
    "bash": ("Bash", lambda path: {"command": f"cat > {shlex.quote(str(path))} <<'EOF'\n## 原因分析\nEOF"}),
}


@pytest.mark.parametrize("caller", ["toolu_", "repl_"])
@pytest.mark.parametrize("form", sorted(_ROOT_CAUSE_WRITES))
def test_root_cause_without_bugfix_warns_once_per_context(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, form: str, caller: str
) -> None:
    case = Case(tmp_path, monkeypatch)
    target = tmp_path / "awi.md"
    target.write_text("本文\n", encoding="utf-8")
    tool, build = _ROOT_CAUSE_WRITES[form]
    assert _count(case.pre(tool, build(target), tool_use_id=f"{caller}1"), _ROOT_CAUSE) == 1
    assert _count(case.pre(tool, build(target), tool_use_id=f"{caller}2"), _ROOT_CAUSE) == 0
    case.compact()
    assert _count(case.pre(tool, build(target), tool_use_id=f"{caller}3"), _ROOT_CAUSE) == 1


@pytest.mark.parametrize(
    ("content", "warned"),
    [
        ("## 原因分析 \n", True),
        ("### 原因分析\n", False),
        ("## 原因分析の例\n", False),
        ("本文の中の ## 原因分析\n", False),
        ("## 調査結果\n", False),
    ],
)
def test_only_root_cause_heading_line_counts(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, content: str, warned: bool
) -> None:
    case = Case(tmp_path, monkeypatch)
    written = case.pre("Write", {"file_path": str(tmp_path / "awi.md"), "content": content})
    assert _count(written, _ROOT_CAUSE) == int(warned)


@pytest.mark.parametrize("route", ["skill", "repl_skill", "short_name", "read", "codex_read"])
def test_started_bugfix_suppresses_root_cause_notice(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    case = Case(tmp_path, monkeypatch)
    skill = case.skill_file("agent-basics", "bugfix")
    if route == "skill":
        case.start_skill("agent-basics:bugfix")
    elif route == "repl_skill":
        case.start_skill("agent-basics:bugfix", tool_use_id="repl_1")
    elif route == "short_name":
        case.start_skill("bugfix")
    elif route == "read":
        case.post("Read", {"file_path": str(skill)}, {"file": {"content": skill.read_text(encoding="utf-8")}})
    else:
        case.post("Bash", {"command": f"cat -- {shlex.quote(str(skill))}"}, skill.read_text(encoding="utf-8"), turn_id="t1")
    written = case.pre("Write", {"file_path": str(tmp_path / "awi.md"), "content": "## 原因分析\n"})
    assert _count(written, _ROOT_CAUSE) == 0


def test_bugfix_started_before_compaction_no_longer_counts(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = Case(tmp_path, monkeypatch)
    case.start_skill("agent-basics:bugfix")
    write = {"file_path": str(tmp_path / "awi.md"), "content": "## 原因分析\n"}
    assert _count(case.pre("Write", write), _ROOT_CAUSE) == 0
    case.compact()
    assert _count(case.pre("Write", write), _ROOT_CAUSE) == 1


@pytest.mark.parametrize("route", ["partial_read", "other_skill", "other_subject"])
def test_reads_and_starts_that_are_not_bugfix_starts_keep_the_notice(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    case = Case(tmp_path, monkeypatch)
    skill = case.skill_file("agent-basics", "bugfix")
    if route == "partial_read":
        text = skill.read_text(encoding="utf-8")
        case.post("Bash", {"command": f"sed -n 1,2p {shlex.quote(str(skill))}"}, "\n".join(text.splitlines()[:2]))
    elif route == "other_skill":
        case.start_skill("agent-basics:writing-standards")
    else:
        case.post("Skill", {"skill": "agent-basics:bugfix"}, {"success": True}, agent_id="child")
    written = case.pre("Write", {"file_path": str(tmp_path / "awi.md"), "content": "## 原因分析\n"})
    assert _count(written, _ROOT_CAUSE) == 1


def test_correction_without_bugfix_warns_once_per_utterance(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = Case(tmp_path, monkeypatch)
    case.turn("h1", "発話の理解: 戻り値の指摘\n分類: 是正・要望")
    assert _count(case.pre("Bash", {"command": "ls"}), _CORRECTION) == 1
    assert _count(case.pre("Bash", {"command": "ls"}), _CORRECTION) == 0
    assert _CORRECTION not in json.dumps(case.stop("修正しました。"), ensure_ascii=False)
    case.turn("h2", "分類: 是正")
    assert _count(case.pre("Bash", {"command": "ls"}), _CORRECTION) == 1


@pytest.mark.parametrize("route", ["skill", "repl_skill"])
def test_bugfix_after_latest_utterance_suppresses_correction_notice(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    case = Case(tmp_path, monkeypatch)
    case.turn("h1", "分類: 是正")
    case.start_skill("agent-basics:bugfix", tool_use_id="repl_1" if route == "repl_skill" else "skill-call")
    assert _count(case.pre("Bash", {"command": "ls"}), _CORRECTION) == 0
    assert _CORRECTION not in json.dumps(case.stop("分類: 是正"), ensure_ascii=False)


@pytest.mark.parametrize("route", ["skill", "repl_skill"])
def test_bugfix_for_an_earlier_correction_does_not_cover_a_new_one(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    case = Case(tmp_path, monkeypatch)
    case.turn("h1", "分類: 是正")
    case.start_skill("agent-basics:bugfix", tool_use_id="repl_1" if route == "repl_skill" else "skill-call")
    case.turn("h2", "分類: 是正")
    assert _count(case.pre("Bash", {"command": "ls"}), _CORRECTION) == 1


def test_launching_bugfix_itself_is_not_warned(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = Case(tmp_path, monkeypatch)
    case.turn("h1", "分類: 是正")
    assert _count(case.pre("Skill", {"skill": "agent-basics:bugfix"}), _CORRECTION) == 0
    assert _count(case.pre("REPL", {"code": "await tools.Skill({skill: 'agent-basics:bugfix'})"}), _CORRECTION) == 0


@pytest.mark.parametrize(
    "response",
    [
        "分類: 要望",
        "作業を続けています。次はテストを実行します。",
        "> 分類: 是正",
        "~~~text\n分類: 是正\n~~~",
        "返信は是正と書く",
        None,
    ],
)
def test_responses_without_a_correction_classification_are_not_warned(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, response: str | None
) -> None:
    case = Case(tmp_path, monkeypatch)
    case.turn("h1", response)
    assert _count(case.pre("Bash", {"command": "ls"}), _CORRECTION) == 0
    assert _CORRECTION not in json.dumps(case.stop(response or "作業を続けます。"), ensure_ascii=False)


def test_latest_classification_line_decides(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = Case(tmp_path, monkeypatch)
    case.turn("h1", "分類: 是正")
    case.append(_assistant({"type": "text", "text": "分類: 要望"}))
    assert _count(case.pre("Bash", {"command": "ls"}), _CORRECTION) == 0


def test_send_to_user_classification_is_warned(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = Case(tmp_path, monkeypatch)
    case.turn("h1")
    receipt = _result("report")
    receipt["message"]["content"][0]["content"] = [{"type": "text", "text": '{"ok":true}'}]
    case.append(_call(_REPORT, {"message": "発話の理解: 戻り値の指摘\n分類: 是正"}, "report"), receipt)
    assert _count(case.pre("Bash", {"command": "ls"}), _CORRECTION) == 1


def _reply(case: Case, identifier: str, response: str, *, confirmed: bool = True) -> None:
    receipt = _result(identifier, failed=not confirmed)
    receipt["message"]["content"][0]["content"] = [{"type": "text", "text": '{"ok":true}' if confirmed else '{"ok":false}'}]
    case.append(_call(_REPORT, {"message": response}, identifier), receipt)


def test_delivered_reply_without_classification_warns_once_for_each_utterance(tmp_path, monkeypatch):
    case = Case(tmp_path, monkeypatch)
    for human_id in ("h1", "h2"):
        case.turn(human_id)
        _reply(case, human_id, "発話の理解: 戻り値についての指摘です。")
        warning = case.pre("Bash", {"command": "ls"})
        assert _count(warning, _CLASSIFICATION) == 1
        assert _count(warning, _CORRECTION) == 0
        assert _count(case.pre("Bash", {"command": "ls"}), _CLASSIFICATION) == 0
        assert _CLASSIFICATION not in json.dumps(case.stop("確認しました。"))


def test_missing_classification_does_not_borrow_prior_turn_or_prevent_repair(tmp_path, monkeypatch):
    case = Case(tmp_path, monkeypatch)
    case.turn("h1")
    _reply(case, "r1", "発話の理解: 質問です。\n分類: 質問")
    assert _count(case.pre("Bash", {"command": "ls"}), _CLASSIFICATION) == 0
    case.turn("h2")
    _reply(case, "r2", "発話の理解: 戻り値が違うという指摘です。\n> 分類: 是正")
    assert _count(case.pre("Bash", {"command": "ls"}), _CLASSIFICATION) == 1
    _reply(case, "r3", "発話の理解: 戻り値が違うという指摘です。\n分類: 是正")
    warning = case.pre("Bash", {"command": "ls"})
    assert _count(warning, _CLASSIFICATION) == 0
    assert _count(warning, _CORRECTION) == 1


@pytest.mark.parametrize(
    ("command", "count"),
    [
        (
            {
                "message": {
                    "content": "<command-name>/compact</command-name>\n            <command-message>compact</command-message>\n"
                    "            <command-args></command-args>"
                }
            },
            0,
        ),
        (
            {
                "message": {
                    "content": "<command-message>agent-toolkit:atk-mode</command-message>\n"
                    "<command-name>/agent-toolkit:atk-mode</command-name>"
                },
                "origin": {"kind": "human"},
            },
            1,
        ),
    ],
    ids=["built-in", "typed-skill"],
)
def test_argumentless_builtin_command_is_not_an_utterance_unlike_a_typed_skill(tmp_path, monkeypatch, command, count):
    case = Case(tmp_path, monkeypatch)
    case.turn("h1")
    _reply(case, "r1", "発話の理解: 質問です。\n分類: 質問")
    case.append({"type": "user", "uuid": "command", **command})
    case.compact()
    result = case.stop("会話を圧縮して続けます。")
    assert _count(result.get("hookSpecificOutput", {}).get("additionalContext", ""), _CLASSIFICATION) == count


def test_missing_classification_does_not_warn_before_a_reply_is_delivered(tmp_path, monkeypatch):
    case = Case(tmp_path, monkeypatch)
    case.turn("h1", "調べています。")
    case.append(_call(_REPORT, {"message": "発話の理解: 質問です。"}, "pending"))
    assert _count(case.pre("Bash", {"command": "ls"}), _CLASSIFICATION) == 0
    _reply(case, "failed", "発話の理解: 質問です。", confirmed=False)
    assert _count(case.pre("Bash", {"command": "ls"}), _CLASSIFICATION) == 0


@pytest.mark.parametrize(("response", "count"), [("ご質問の答えです。", 1), ("分類: 質問\nご質問の答えです。", 0), ("…", 0)])
def test_first_reply_in_final_answer_checks_classification_without_blocking(tmp_path, monkeypatch, response, count):
    case = Case(tmp_path, monkeypatch)
    case.turn("h1")
    result = case.stop(response)
    assert result.get("decision") != "block"
    assert _count(result.get("hookSpecificOutput", {}).get("additionalContext", ""), _CLASSIFICATION) == count


def test_missing_classification_does_not_warn_on_other_hosts_or_in_subagents(tmp_path, monkeypatch):
    case = Case(tmp_path, monkeypatch)
    case.turn("h1")
    _reply(case, "r1", "発話の理解: 質問です。")
    for extra in ({"agent_id": "child"}, {"turn_id": "t1"}, {"runtime": "agy"}):
        assert _count(case.pre("Bash", {"command": "ls"}, **extra), _CLASSIFICATION) == 0


def test_stop_warns_without_blocking_and_only_once(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = Case(tmp_path, monkeypatch)
    case.turn("h1")
    result = case.stop("発話の理解: 戻り値の指摘\n分類: 是正\n直しました。")
    assert result.get("decision") != "block"
    assert _count(result.get("hookSpecificOutput", {}).get("additionalContext", ""), _CORRECTION) == 1
    case.append(_assistant({"type": "text", "text": "分類: 是正"}))
    assert _count(case.pre("Bash", {"command": "ls"}), _CORRECTION) == 0


def test_codex_and_subagents_are_not_warned_for_corrections(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = Case(tmp_path, monkeypatch)
    case.turn("h1", "分類: 是正")
    assert _count(case.pre("Bash", {"command": "ls"}, agent_id="child"), _CORRECTION) == 0
    assert _count(case.pre("Bash", {"command": "ls"}, turn_id="t1"), _CORRECTION) == 0


def test_correction_record_and_bugfix_notices_do_not_share_one_operation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = Case(tmp_path, monkeypatch)
    case.turn("h1", "分類: 是正")
    delegated = case.pre(_START, {"mode": "delegate", "prompt": f"是正「{_UTTERANCE}」を実施してください。"})
    assert (_count(delegated, _RECORD), _count(delegated, _CORRECTION)) == (1, 0)
    assert _count(case.pre("Bash", {"command": "ls"}), _CORRECTION) == 1


def test_root_cause_and_correction_notices_do_not_share_one_operation(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = Case(tmp_path, monkeypatch)
    case.turn("h1", "分類: 是正")
    written = case.pre("Write", {"file_path": str(tmp_path / "awi.md"), "content": "## 原因分析\n"})
    assert (_count(written, _ROOT_CAUSE), _count(written, _CORRECTION)) == (1, 0)


_URL_PROMPT = "/add-awi-by-user https://x.com/example/status/1 の主張を取り込むAWIを作って"
_LOCAL_PROMPT = "/add-awi-by-user 発話だけの要求をAWIにして"
_ADD = {"command": "atk wi add --dry-run --source=add-awi-by-user draft.md"}


@pytest.mark.parametrize("prompt", [_URL_PROMPT, _LOCAL_PROMPT])
def test_missing_intake_request_warns_once_per_launch(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, prompt: str
) -> None:
    case = Case(tmp_path, monkeypatch)
    case.launch(prompt, "add-awi-by-user")
    assert _count(case.pre("Bash", _ADD), _INTAKE) == 1
    assert _count(case.pre("Bash", {"command": "atk wi add draft.md"}), _INTAKE) == 0
    case.launch(prompt + "（2件目）", "add-awi-by-user")
    assert _count(case.pre("Bash", _ADD), _INTAKE) == 1


@pytest.mark.parametrize("launcher", ["/opt/atk", "A=/opt/atk; $A", 'A=/opt/atk; "$A"'])
def test_intake_notice_detects_known_bash_launcher(tmp_path, monkeypatch, launcher):
    case = Case(tmp_path, monkeypatch)
    case.launch(_LOCAL_PROMPT, "add-awi-by-user")
    result = _run({**case.base(), "tool_name": "Bash", "tool_input": {"command": f"{launcher} wi add --dry-run draft.md"}}, {})
    assert result.returncode == 0 and not result.stderr
    output = json.loads(result.stdout)
    hook_output = output["hookSpecificOutput"]
    assert hook_output.get("permissionDecision") != "deny"
    assert _count(hook_output["additionalContext"], _INTAKE) == 1
    for message in (hook_output["additionalContext"], output["systemMessage"]):
        assert "エージェントは`agent-toolkit:intake-request`を起動" in message


def test_prompt_requests_intake_only_until_skill_is_started(tmp_path, monkeypatch):
    case = Case(tmp_path, monkeypatch)
    case.launch(_LOCAL_PROMPT, "add-awi-by-user")
    needed = "依頼の方針を組む前に"

    def prompt(text):
        result = _run_hook_in_process(
            "user_prompt_submit",
            {
                **case.base(),
                "hook_event_name": "UserPromptSubmit",
                "prompt": text,
            },
            {},
        )
        assert result.returncode == 0
        return result.stdout

    assert needed in prompt("これも対象に入れて")
    case.start_skill("agent-toolkit:intake-request")
    assert needed not in prompt("こちらは既存のままで")


def test_bash_push_warns_once_without_a_permission_decision(tmp_path, monkeypatch):
    case = Case(tmp_path, monkeypatch)
    call = {**case.base(), "tool_name": "Bash", "tool_input": {"command": "git -C . push origin HEAD"}}
    result = _run(call, {})
    assert result.returncode == 0 and not result.stderr
    output = json.loads(result.stdout) if result.stdout else {}
    hook = output.get("hookSpecificOutput", {})
    assert "permissionDecision" not in hook
    assert _count(hook.get("additionalContext", ""), _PUBLISH) == 1
    assert "agent-toolkit:publish-changes" in hook["additionalContext"]
    assert "CI" in hook["additionalContext"] and "レビュー" in hook["additionalContext"]
    case.turn("new-message")
    case.compact()
    assert _count(case.pre("Bash", {"command": "git push origin other"}), _PUBLISH) == 0


def test_publish_skill_notice_does_not_change_an_existing_denial(tmp_path, monkeypatch):
    from agent_toolkit._hooks.pretooluse import dispatch

    case = Case(tmp_path, monkeypatch)
    call = {**case.base(), "tool_name": "Bash", "tool_input": {"command": "git push origin HEAD"}}
    with monkeypatch.context() as patch:
        patch.setattr(dispatch.repository_protection, "check", lambda *_args: "synthetic existing denial")
        result = _run(call, {})
    assert result.returncode == 0 and not result.stderr
    hook = json.loads(result.stdout)["hookSpecificOutput"]
    assert hook["permissionDecision"] == "deny"
    assert "synthetic existing denial" in hook["permissionDecisionReason"]
    assert _count(hook.get("additionalContext", ""), _PUBLISH) == 0
    assert _count(case.pre("Bash", call["tool_input"]), _PUBLISH) == 1


@pytest.mark.parametrize(
    "command",
    [
        "git push --help",
        "git --help push",
        "git --version push",
        "git --exec-path push",
        "git --html-path push",
        "git --man-path push",
        "git --info-path push",
        "git --list-cmds=main push",
        "git push --dry-run origin HEAD",
        "git push -n origin HEAD",
        "git push -vn origin HEAD",
        "echo 'git push origin HEAD'",
        "git commit -m 'git push origin HEAD'",
        "gh pr merge 1",
    ],
)
def test_only_a_real_shaped_bash_push_requests_the_publish_skill(tmp_path, monkeypatch, command):
    case = Case(tmp_path, monkeypatch)
    assert _count(case.pre("Bash", {"command": command}), _PUBLISH) == 0
    assert _count(case.pre("Bash", {"command": "git push origin HEAD"}), _PUBLISH) == 1


@pytest.mark.parametrize(
    "command",
    [
        "git push origin HEAD &",
        "git push -von origin HEAD",
        "git push -vo --dry-run origin HEAD",
        "git push -o --dry-run origin HEAD",
        "git -C --help push origin HEAD",
        "git --exec-path=/opt/git push origin HEAD",
    ],
)
def test_publish_notice_handles_background_and_options_with_values(tmp_path, monkeypatch, command):
    case = Case(tmp_path, monkeypatch)
    assert _count(case.pre("Bash", {"command": command}), _PUBLISH) == 1


@pytest.mark.parametrize("caller", ["child", "delegated", "autonomous", "run_skill"])
def test_publish_skill_notice_applies_only_to_interactive_main(tmp_path, monkeypatch, caller):
    from agent_toolkit._common import session_state

    case = Case(tmp_path, monkeypatch)
    extra = {"agent_id": "child"} if caller == "child" else {}
    if caller == "delegated":
        monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "owner")
    elif caller == "autonomous":
        session_state.update_state(_SESSION, session_state.set_process_wi_invoked)
    elif caller == "run_skill":
        from agent_toolkit._atk.run_skill_state import RUN_ID_ENV

        monkeypatch.setenv(RUN_ID_ENV, "1" * 32)
        assert not session_state.read_state(_SESSION).get(session_state.PROCESS_WI_STATE_KEY)
    assert _count(case.pre("Bash", {"command": "git push origin HEAD"}, **extra), _PUBLISH) == 0


@pytest.mark.parametrize("route", ["skill", "full_read"])
def test_recorded_publish_skill_suppresses_push_notice(tmp_path, monkeypatch, route):
    case = Case(tmp_path, monkeypatch)
    if route == "skill":
        case.start_skill("agent-toolkit:publish-changes")
    else:
        skill = case.skill_file("agent-toolkit", "publish-changes")
        case.post("Bash", {"command": f"cat -- {shlex.quote(str(skill))}"}, skill.read_text(encoding="utf-8"), turn_id="p")
    case.compact()
    assert _count(case.pre("Bash", {"command": "git push origin HEAD"}), _PUBLISH) == 0


@pytest.mark.parametrize("other", ["other-plugin:publish-changes", "publish-changes", "publish-aichat2", "child"])
def test_unrelated_skill_evidence_does_not_suppress_publish_notice(tmp_path, monkeypatch, other):
    case = Case(tmp_path, monkeypatch)
    if other == "child":
        case.post("Skill", {"skill": "agent-toolkit:publish-changes"}, {"success": True}, agent_id=other)
    else:
        case.start_skill(other)
    assert _count(case.pre("Bash", {"command": "git push origin HEAD"}), _PUBLISH) == 1


@pytest.mark.parametrize("route", ["skill", "repl_skill", "codex_read"])
def test_intake_request_after_launch_suppresses_the_notice(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    case = Case(tmp_path, monkeypatch)
    skill = case.skill_file("agent-toolkit", "intake-request")
    case.launch(_URL_PROMPT, "add-awi-by-user")
    if route == "codex_read":
        case.append(_assistant({"type": "text", "text": "読みます。"}))
        case.post("Bash", {"command": f"cat -- {shlex.quote(str(skill))}"}, skill.read_text(encoding="utf-8"), turn_id="t1")
    else:
        case.start_skill("agent-toolkit:intake-request", tool_use_id="repl_1" if route == "repl_skill" else "skill-call")
    assert _count(case.pre("Bash", _ADD), _INTAKE) == 0


def test_intake_request_before_the_launch_does_not_count(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = Case(tmp_path, monkeypatch)
    case.launch("/add-awi-by-user 前の要求", "add-awi-by-user")
    case.start_skill("agent-toolkit:intake-request")
    case.launch(_URL_PROMPT, "add-awi-by-user")
    assert _count(case.pre("Bash", _ADD), _INTAKE) == 1


@pytest.mark.parametrize(
    ("operand", "omit_intake", "observed"),
    [
        ("{intake-request,confirm-with-user,host-codex}", False, 3),
        ("{intake-request,confirm-with-user,host-codex}", True, 2),
        ("'{intake-request,confirm-with-user,host-codex}'", False, 0),
        ("{intake-request\\,confirm-with-user,host-codex}", False, 0),
        ("{intake-request,{confirm-with-user,host-codex}}", False, 0),
        ("{1..3}", False, 0),
    ],
)
def test_cat_brace_reads_start_only_skills_whose_full_body_was_returned(tmp_path, monkeypatch, operand, omit_intake, observed):
    case = Case(tmp_path, monkeypatch)
    names = ("intake-request", "confirm-with-user", "host-codex")
    paths = [case.skill_file("agent-toolkit", name) for name in names]
    case.launch(_URL_PROMPT, "add-awi-by-user")
    command = f"cat -- {paths[0].parents[1].relative_to(tmp_path).as_posix()}/{operand}/SKILL.md"
    text = "".join(path.read_text(encoding="utf-8") for path in paths[int(omit_intake) :])
    assert list(shell_full_reads(command, str(tmp_path), text, lambda _: True)) == paths[int(omit_intake) :][:observed]
    case.post("Bash", {"command": command}, text, turn_id="brace-read")
    assert _count(case.pre("Bash", _ADD), _INTAKE) == (observed != 3)


@pytest.mark.parametrize(
    ("prompt", "work", "command"),
    [
        (_LOCAL_PROMPT, "add-awi-by-user", "if false; then A=/x/atk; fi; $A wi add draft.md"),
        (_LOCAL_PROMPT, "add-awi-by-user", "A=/x/atk; A=/x/other; $A wi add draft.md"),
        (_URL_PROMPT.replace("add-awi-by-user", "implement"), "implement", _ADD["command"]),
        (_URL_PROMPT, "add-awi-by-user", "atk wi list"),
        (_URL_PROMPT, "add-awi-by-user", "atk wi add --help"),
        (_URL_PROMPT, "add-awi-by-user", "echo atk wi add"),
    ],
)
def test_intake_notice_requires_named_work_and_known_wi_add(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, prompt: str, work: str, command: str
) -> None:
    case = Case(tmp_path, monkeypatch)
    case.launch(prompt, work)
    assert _count(case.pre("Bash", {"command": command}), _INTAKE) == 0


_FETCH = "fetch-sources-x-post"
_X_POST = "https://x.com/example/status/2130248604271161623"


@pytest.mark.parametrize(
    "url",
    [
        _X_POST,
        "https://twitter.com/example/status/2130248604271161623/photo/1",
        "https://api.fxtwitter.com/2/status/2130248604271161623",
        "https://api.fxtwitter.com/example/status/2130248604271161623",
    ],
)
@pytest.mark.parametrize("caller", ["toolu_", "repl_"])
def test_x_post_fetch_without_fetch_sources_warns_without_blocking(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, url: str, caller: str
) -> None:
    case = Case(tmp_path, monkeypatch)
    fetch = {"url": url, "prompt": "本文を返して"}
    warned = case.pre("WebFetch", fetch, tool_use_id=f"{caller}1")
    assert _count(warned, _FETCH) == 1
    assert "/2/thread/2130248604271161623" in warned
    assert _count(case.pre("WebFetch", fetch, tool_use_id=f"{caller}2"), _FETCH) == 0


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/status/2130248604271161623",
        "https://x.com/example",
        "https://api.fxtwitter.com/",
        "https://notx.com/example/status/2130248604271161623",
    ],
)
def test_other_urls_do_not_warn(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    case = Case(tmp_path, monkeypatch)
    assert _count(case.pre("WebFetch", {"url": url, "prompt": "本文"}), _FETCH) == 0


@pytest.mark.parametrize("route", ["skill", "short_name", "repl_skill", "read"])
def test_fetch_sources_started_by_same_actor_suppresses_x_post_notice(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    case = Case(tmp_path, monkeypatch)
    if route == "read":
        skill = case.skill_file("agent-basics", "fetch-sources")
        case.post("Read", {"file_path": str(skill)}, {"file": {"content": skill.read_text(encoding="utf-8")}})
    else:
        name = "fetch-sources" if route == "short_name" else "agent-basics:fetch-sources"
        case.start_skill(name, tool_use_id="repl_1" if route == "repl_skill" else "skill-call")
    assert _count(case.pre("WebFetch", {"url": _X_POST, "prompt": "本文"}, tool_use_id="repl_2"), _FETCH) == 0


def test_x_post_notice_is_judged_per_actor(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = Case(tmp_path, monkeypatch)
    fetch = {"url": _X_POST, "prompt": "本文"}
    case.start_skill("agent-basics:fetch-sources")
    assert _count(case.pre("WebFetch", fetch), _FETCH) == 0
    assert _count(case.pre("WebFetch", fetch, agent_id="sub-1"), _FETCH) == 1
    case.post("Skill", {"skill": "agent-basics:fetch-sources"}, {"success": True}, agent_id="sub-2")
    assert _count(case.pre("WebFetch", fetch, agent_id="sub-2"), _FETCH) == 0


def test_active_correction_span_persists_until_prevention_is_reported(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_toolkit._hooks import skill_launch_advisor

    case = Case(tmp_path, monkeypatch)
    case.turn("h1", "分類: 是正")
    case.turn("h2", "分類: 承認\n再発防止: 自動検出: 試験を追加した")
    path = case.base()["transcript_path"]
    span = skill_launch_advisor.active_correction_span(path)
    assert span is not None
    assert span.human_id == "h1"
    case.turn("h3", "分類: 承認")
    assert skill_launch_advisor.active_correction_span(path) is None


_DRAFT_WI = "draft-wi-unread-add"


@pytest.mark.parametrize(
    ("command", "warned"),
    [
        ("atk wi add --body-file /tmp/awi.md --source agent", True),
        ("atk wi add --type awi --body-file /tmp/awi.md", True),
        ("atk wi add --dry-run --body-file /tmp/awi.md", False),
        ("atk wi add --type uwi --body-file /tmp/report.md --question-type report", False),
        ("atk wi add --type=uwi --body-file /tmp/report.md", False),
        ("atk wi add --type uwi --question-file /tmp/question.json", False),
        ("atk wi add --help", False),
        ("atk wi edit 20261214-000000-001.md --body-file /tmp/awi.md", False),
    ],
)
def test_awi_save_without_draft_wi_warns_with_recovery(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, command: str, warned: bool
) -> None:
    case = Case(tmp_path, monkeypatch)
    text = case.pre("Bash", {"command": command})
    assert _count(text, _DRAFT_WI) == int(warned)
    if warned:
        assert "直接起草と独立した検収の選択" in text and "add-awi-by-user" in text and "atk wi edit" in text


def test_awi_save_notice_is_once_per_context_and_returns_after_compaction(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = Case(tmp_path, monkeypatch)
    command = {"command": "atk wi add --body-file /tmp/awi.md"}
    assert _count(case.pre("Bash", command, tool_use_id="toolu_1"), _DRAFT_WI) == 1
    assert _count(case.pre("Bash", command, tool_use_id="toolu_2"), _DRAFT_WI) == 0
    case.compact()
    assert _count(case.pre("Bash", command, tool_use_id="toolu_3"), _DRAFT_WI) == 1


@pytest.mark.parametrize("route", ["skill", "short_name", "read"])
def test_started_draft_wi_suppresses_the_awi_save_notice(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    case = Case(tmp_path, monkeypatch)
    skill = case.skill_file("agent-toolkit", "draft-wi")
    if route == "skill":
        case.start_skill("agent-toolkit:draft-wi")
    elif route == "short_name":
        case.start_skill("draft-wi")
    else:
        case.post("Read", {"file_path": str(skill)}, {"file": {"content": skill.read_text(encoding="utf-8")}})
    assert _count(case.pre("Bash", {"command": "atk wi add --body-file /tmp/awi.md"}), _DRAFT_WI) == 0


def test_draft_wi_started_by_another_subject_does_not_suppress_the_notice(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = Case(tmp_path, monkeypatch)
    case.post("Skill", {"skill": "agent-toolkit:draft-wi"}, {"success": True}, agent_id="child")
    assert _count(case.pre("Bash", {"command": "atk wi add --body-file /tmp/awi.md"}), _DRAFT_WI) == 1
