r"""Claude Code plugin agent-toolkit: PostToolUse セッション状態の記録とplan file書式の判定。  pyfltr: allow-comment

Bash / Write / Edit / MultiEdit / apply_patch / Read / Skill / Agent / Task / AskUserQuestion / agents_server MCPの実行後に
イベントを検出し、セッション状態ファイルに記録する。
PreToolUse、UserPromptSubmitおよびStopフックが参照して判定に使う。
本モジュールは実行後の観測と警告だけを行い、操作を遮断しない。

編集入力は`_hook_tool_input`が共通の操作記録へ正規化する。
Codexから届く正規化済みの入力も同じ操作記録を使う。

検出対象:

1. plan file（`~/.claude/plans/` または
   保存済み計画root `$(atk config get private_notes)/plans/` 配下）書式の判定 (Write / Edit / MultiEdit / apply_patch)
2. write-planスキル呼び出し検出 (Skill)
3. agents_server MCP呼び出しと`atk agents wait`実行後のsession状態記録、開始・再開したsessionの待機対象登録
4. exit-sessionの実行結果に基づく`process_wi_skill_invoked`のリセット
5. 現在の計画ファイルパス記録 (Write / Edit / MultiEdit / apply_patch、plan file判定時)
   （UserPromptSubmitの命名が計画名の解決に使用）
6. Bashの背景実行、MCP呼び出しの移行通知およびAgent・Taskの背景起動が返した識別子を、
   バックグラウンドタスクの所有記録へ記録 (Bash / MCP / Agent / Task)
   PostToolUseFailure: Bash・PowerShellのバックグラウンドタスク識別子を同じ所有記録へ保存し、その他は変更せず終了
7. PermissionDenied: 承認と実入力の一致を確認するため実際の拒否を記録して終了（再試行は実行しない）
8. この会話が投入したUWIへ新たに付いた回答の通知（全ツール共通）
9. このセッションで作成または編集した計画ファイル（メイン）の絶対パス蓄積
    （編集ツールの操作記録と処理対象WI一覧の作成コマンド（旧入口を含む）の標準出力）
10. `AskUserQuestion`の自由記述の回答へ、UserPromptSubmitと同じ現物確認・内容別の注記を返す (AskUserQuestion)
    回答した問いの`確認区分`の対象が回答待ちとして登録済みなら、その回答を記録する（`_common/decision_signals.py`）
11. ホストの上限を超えて退避した出力の抜粋を、未読と保存先、次の操作を示す本文へ置き換える
    `updatedToolOutput` (Bash / PowerShell。`persisted_output`が判定する)
12. 一定間隔ごとの進捗のセルフチェック通知（全ツール共通。`progress_self_check`が判定する）
13. Codexが省略した出力へ、省略を回収する操作の通知 (Bash。`codex_truncation`が判定する)
14. 作業`implement`でマージ用AWI（`merge_branch`を持つ）の保留を解いた直後と、作業`add-awi-by-user`・
    `process-user-comments`でWIを保存・更新した直後に、完了報告の残りの工程の案内
    (Bash・PowerShell。`completion_guidance`が判定する)
15. `agent-basics:bugfix`・`agent-toolkit:intake-request`の起動の記録（以後その主体へ起動の案内を出さない）。
    スキルの入口（`SKILL.md`）の現在の全文を返した読取も起動として記録する
    (Skill / Read / Bash。`skill_launch_advisor`が判定する)。`agent-basics:fetch-sources`の起動も同じ記録へ残し、
    PreToolUseのX投稿の取得の警告が主体ごとに参照する
16. ターンの途中に届いた人の発話（セッション記録の`queued_command`）ごとに、発話の冒頭を含む「発話の理解」の通知と、
    UserPromptSubmitの通常の発話と同じ内容別の注記・作業契約の案内を1回ずつ返す
    (全ツール共通。Claude Codeのメインだけ。`queued_utterances`が判定する)
17. Codexのツール結果に含まれるAPIキーなどの値を、名前付きの印へ置き換えた本文へ差し替える`decision`と`reason`
    (全ツール共通。Claude Codeは`hooks/redact_secrets.ts`が置き換える。一覧は`_atk/secret_values.py`が集める)
"""

import json
import re
import time

from agent_toolkit._common.agents_server_tools import MCP_NAMESPACES
from agent_toolkit._hooks.bugfix_gate import QUOTED_MATERIAL_RE, observe_verification
from agent_toolkit._hooks.notice import (
    _WARN_TAG,
    begin_delivery,
    emit_response,
    new_notices,
    set_warning_session_id,
    stage_delivery,
)
from agent_toolkit._hooks.notice import formatter as _notice_formatter
lazy from agent_toolkit._atk import secret_values
lazy from agent_toolkit._atk.wi import operation_permissions
lazy from agent_toolkit._common import decision_signals, function_hook_requests, output_policy, sent_warnings
lazy from agent_toolkit._common.json_lines import split_lines
lazy from agent_toolkit._common.session_state import read_state, update_state
lazy from agent_toolkit._common.shell_segments import ExecutionSegment, extract_execution_segments
lazy from agent_toolkit._common.shell_tokens import ATK_SHELL_TOOLS, is_agents_exit_session_command, is_atk_command
lazy from agent_toolkit._common.task_stop_state import consume_completion, target_ids
lazy from agent_toolkit._common.transcript import SEND_TO_USER_TOOL_SUFFIX
lazy from agent_toolkit._hooks import agents_server_observations as _agents_server_observations
lazy from agent_toolkit._hooks import background_tasks as _background_tasks
lazy from agent_toolkit._hooks import (
    clock_claims,
    codex_truncation,
    completion_guidance,
    permission_denial_notice,
    process_wi_notifications,
    queued_utterances,
    review_receipt,
    session_title,
    skill_launch_advisor,
    termination_evidence,
)
lazy from agent_toolkit._hooks import persisted_output as _persisted_output
lazy from agent_toolkit._hooks import progress_self_check as _progress_self_check
lazy from agent_toolkit._hooks import tool_input as _hook_tool_input
lazy from agent_toolkit._hooks import upstream_notice as _upstream_notice
lazy from agent_toolkit._hooks import uwi_completion as _uwi_completion
lazy from agent_toolkit._hooks.agent_id import MAIN_AGENT_ID, is_main_agent_context, resolve_hook_agent_id
lazy from agent_toolkit._hooks.background_task_outputs import remember_bash_launch, take_completed_bash_payloads
lazy from agent_toolkit._hooks.background_tasks_constants import _TASK_STOP_SUCCESS_PREFIX
lazy from agent_toolkit._hooks.background_tasks_launches import is_background_bash_response
lazy from agent_toolkit._hooks.context_boundary import boundary_notice
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._hooks.notice_render import (
    example_scope,
    plan_file_check,
    review_receipt_materials,
    tool_result_record_failed,
    wi_filename_lookup,
)
lazy from agent_toolkit._hooks.notice_text import FREE_TEXT_ANSWER, SECRET_VALUES_REDACTED, SUBAGENT_MONITOR_LAUNCHED
lazy from agent_toolkit._hooks.response_language_advisor import deferred_language_notice
lazy from agent_toolkit._plan.path_kinds import is_plan_main_file

_HOOK_ID = "posttooluse"

_llm_notice = _notice_formatter(_HOOK_ID)


def _executable_name(token: str) -> str:
    return token.replace("\\", "/").rsplit("/", 1)[-1]


_EXAMPLE_WORDS = ("例えば", "たとえば", "例として", "その手の", "に限らず", "だけじゃない")
_INVESTIGATION_WORDS = re.compile(r"確認|調査|調べ|見直|点検|洗(?:い)?出|探し|チェック|レビュー")


def _example_scope_notice(prompt: str, source: str, *, subject: str) -> str | None:
    text = QUOTED_MATERIAL_RE.sub("", prompt)

    if not (any(word in text for word in _EXAMPLE_WORDS) or text.count("とか") >= 2):
        return None
    words = (*_EXAMPLE_WORDS, "とか") if text.count("とか") >= 2 else _EXAMPLE_WORDS
    # 引用内の句点では分けず、該当した文の表記は元の発話から取る。  pyfltr: allow-comment
    masked = QUOTED_MATERIAL_RE.sub(lambda m: " " * len(m[0]), prompt)
    sentences = [
        prompt[m.start() : m.end()].strip()
        for m in re.finditer(r"[^。？\r\n]+[。？]?", masked)
        if any(word in m[0] for word in words)
    ]
    urls = []
    materials = []
    for number, line in enumerate(prompt.splitlines(), 1):
        if re.search(r"https?://", line, re.IGNORECASE):
            urls.append(number)
        elif line.strip() and (QUOTED_MATERIAL_RE.search(line) or not any(word in line for word in words)):
            materials.append(number)
    return _notice_formatter(source)(
        example_scope(
            sentences=sentences, urls=urls, materials=materials, is_investigation=bool(_INVESTIGATION_WORDS.search(text))
        ),
        tag="notice",
        subject=subject,
    )


_WI_FILENAME = re.compile(r"(?<![0-9A-Za-z_-])\d{8}-\d{6}-\d{3}\.md(?!\.?[0-9A-Za-z_-])")


def _wi_filename_notice(prompt: str, source: str, *, subject: str) -> str | None:
    names = list(dict.fromkeys(_WI_FILENAME.findall(prompt)))
    if not names:
        return None
    return _notice_formatter(source)(wi_filename_lookup(names=names), tag="notice", subject=subject)


def content_notices(prompt: str, source: str, *, subject: str = "") -> list[str]:
    notices = (
        _example_scope_notice(prompt, source, subject=subject or prompt),
        _wi_filename_notice(prompt, source, subject=subject or prompt),
    )
    return [notice for notice in notices if notice is not None]


_ASK_USER_QUESTION_TOOL = "AskUserQuestion"
# Claude Codeが選択肢を選ばずに注記だけを残した質問へ入れる`answers`の値（2.1.283の記録で観測）。
_NOTES_ONLY_ANSWER = "(notes only)"

_MULTI_SELECT_SEPARATOR = ", "


def _reset_process_wi_invoked(state: dict) -> dict | None:
    if not state.get("process_wi_skill_invoked", False):
        return None
    state["process_wi_skill_invoked"] = False
    process_wi_notifications.clear(state)
    return state


def _response_texts(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for nested in value.values() for text in _response_texts(nested)]
    if isinstance(value, list):
        return [text for nested in value for text in _response_texts(nested)]
    return []


def _response_has_exit_invocation(value: object) -> bool:
    if isinstance(value, dict) and value.get("exit_session_invoked") is True:
        return True
    for text in _response_texts(value):
        for line in split_lines(text):
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict) and record.get("exit_session_invoked") is True:
                return True
    return False


def _record_bash_response_state(session_id: str, command: str, tool_response: object) -> None:
    segments = [segment for segment in extract_execution_segments(command) if segment.resolved and segment.tokens]
    exit_invoked = any(is_agents_exit_session_command(segment.tokens) for segment in segments)
    if exit_invoked and _response_has_exit_invocation(tool_response):
        update_state(session_id, _reset_process_wi_invoked)
    _record_created_plan_file(session_id, segments, tool_response)


_PLAN_CREATION_SCRIPT_NAME = "create_plan_files.py"
_PLAN_CREATION_RUN_SCRIPTS = {"wi-processing-list-create", "plan-create"}


def _is_plan_creation_invocation(tokens: tuple[str, ...]) -> bool:
    if "--help" in tokens or "-h" in tokens:
        return False
    if any(_PLAN_CREATION_SCRIPT_NAME in token for token in tokens):
        return True
    return is_atk_command(tokens) and len(tokens) >= 3 and tokens[1] == "run-script" and tokens[2] in _PLAN_CREATION_RUN_SCRIPTS


def _record_created_plan_file(session_id: str, segments: list[ExecutionSegment], tool_response: object) -> None:
    if not any(_is_plan_creation_invocation(segment.tokens) for segment in segments):
        return
    if isinstance(tool_response, dict):
        if tool_response.get("exit_code", 0) != 0 or tool_response.get("interrupted"):
            return
        tool_response = tool_response.get("stdout")
    for text in _response_texts(tool_response):
        for line in text.splitlines():
            candidate = line.strip()
            if candidate and is_plan_main_file(candidate):
                _record_plan_file(session_id, candidate)
                update_state(session_id, _set_plan_mode_invoked)
                return


def _set_plan_mode_invoked(state: dict) -> dict | None:
    if state.get("plan_mode_skill_invoked", False):
        return None
    state["plan_mode_skill_invoked"] = True
    return state


def _parse_hook_payload(payload: dict) -> tuple[dict, str, str, dict, str, str] | None:
    session_id = payload.get("session_id", "")
    if not isinstance(session_id, str) or not session_id:
        return None
    tool_name = payload.get("tool_name", "")
    tool_input = payload.get("tool_input") or {}
    if tool_name == "functions.exec" and is_codex_payload(payload) and isinstance(tool_input, str):
        tool_input = {"input": tool_input}
    if not isinstance(tool_input, dict):
        return None
    event_name = payload.get("hook_event_name", "")

    if event_name == "PermissionDenied":
        permission_denial_notice.record(payload, session_id, tool_name)
        operation_permissions.observe_denial(payload)
    elif event_name in {"PostToolUse", "PostToolUseFailure"}:
        if event_name == "PostToolUse" and tool_name == _ASK_USER_QUESTION_TOOL:
            operation_permissions.observe_answer(payload)
            decision_signals.record_question_answers(
                session_id, tool_input, payload.get("tool_response"), payload.get("tool_use_id")
            )
        operation_permissions.observe_result(payload)
        if not is_background_bash_response(payload):
            observe_verification(payload)
    if event_name == "PermissionDenied" or (event_name == "PostToolUseFailure" and tool_name not in ATK_SHELL_TOOLS):
        return None
    cwd_raw = payload.get("cwd", "")
    cwd = cwd_raw if isinstance(cwd_raw, str) else ""
    return payload, session_id, tool_name, tool_input, cwd, event_name


_BACKGROUND_TASK_ID_RE = re.compile(r"running in background with ID:\s*([\w-]+)")


def _background_task_id_from_response(value: object) -> str | None:
    if isinstance(value, str):
        match = _BACKGROUND_TASK_ID_RE.search(value)
        return match.group(1) if match is not None else None
    if isinstance(value, dict):
        structured_id = value.get("backgroundTaskId")
        if isinstance(structured_id, str) and structured_id:
            return structured_id
        nested_values: list[object] = list(value.values())
    elif isinstance(value, list):
        nested_values = list(value)
    else:
        return None
    for nested in nested_values:
        task_id = _background_task_id_from_response(nested)
        if task_id is not None:
            return task_id
    return None


def _structured_background_task_id(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    task_id = value.get("backgroundTaskId")
    return task_id if isinstance(task_id, str) and task_id else None


def _record_background_task_id(session_id: str, task_id: str) -> None:
    """自セッションのツール呼び出しが返したバックグラウンドタスクのIDを記録する。

    PreToolUse(TaskStop)が、停止対象が自セッションの起動したバックグラウンドタスクかを判定する入力とする。
    記録の契機は、Bashの背景実行が成功した応答と同じ指定で失敗した応答、実行上限または手動の操作で背景へ移ったBashの
    構造化`backgroundTaskId`、ホストのMCP移行通知およびAgent・Taskの背景起動が返した`agentId`とする。
    所有の根拠は自身の呼び出しが識別子を返したことであり、その呼び出しの成否は問わない。
    """

    def _append(state: dict) -> dict | None:
        recorded = state.get("background_task_ids")
        recorded = list(recorded) if isinstance(recorded, list) else []
        if task_id in recorded:
            return None
        recorded.append(task_id)
        state["background_task_ids"] = recorded
        return state

    update_state(session_id, _append)


def _free_text_answers(tool_response: object) -> list[str]:
    if not isinstance(tool_response, dict) or tool_response.get("afkTimeoutMs") is not None:
        return []
    texts: list[str] = []
    response = tool_response.get("response")
    if isinstance(response, str) and response.strip():
        texts.append(response)
    labels_by_question: dict[str, tuple[set[str], bool]] = {}
    questions = tool_response.get("questions")
    for question in questions if isinstance(questions, list) else ():
        if not isinstance(question, dict) or not isinstance(question.get("question"), str):
            continue
        options = question.get("options")
        labels = {
            option["label"]
            for option in (options if isinstance(options, list) else ())
            if isinstance(option, dict) and isinstance(option.get("label"), str)
        }
        labels_by_question[question["question"]] = (labels, question.get("multiSelect") is True)
    answers = tool_response.get("answers")
    for question_text, answer in (answers if isinstance(answers, dict) else {}).items():
        if not isinstance(answer, str) or not answer.strip() or answer == _NOTES_ONLY_ANSWER:
            continue
        labels, multi_select = labels_by_question.get(question_text, (set(), False))
        parts = answer.split(_MULTI_SELECT_SEPARATOR) if multi_select else [answer]
        free_parts = [part for part in parts if part not in labels and part.strip()]
        if free_parts:
            texts.append(_MULTI_SELECT_SEPARATOR.join(free_parts))
    annotations = tool_response.get("annotations")
    for annotation in (annotations if isinstance(annotations, dict) else {}).values():
        notes = annotation.get("notes") if isinstance(annotation, dict) else None
        if isinstance(notes, str) and notes.strip():
            texts.append(notes)
    return texts


def _record_plan_file(session_id: str, file_path: str) -> None:

    def _set_current_plan_file_path(current_state: dict) -> dict | None:
        if current_state.get("current_plan_file_path") == file_path:
            return None
        current_state["current_plan_file_path"] = file_path
        return current_state

    update_state(session_id, _set_current_plan_file_path)


def _observe_edit_tool(session_id: str, tool_name: str, tool_input: dict, cwd: str) -> list[str]:
    """編集成功後の計画ファイルを記録し、計画の構造を確かめるコマンドの案内を返す。

    ClaudeのWrite・Edit・MultiEditとCodexの成功した`apply_patch`を
    `_hook_tool_input`が共通の操作記録へ変換する。
    実ファイルの読み込みを伴う処理は、適用後に存在する対象（追加・更新・移動先）へ限定する。
    """
    operations = _hook_tool_input.parse_operations(tool_name, tool_input, cwd)
    if operations is None:
        return []
    notices: list[str] = []
    plan_mode_invoked = bool(read_state(session_id).get("plan_mode_skill_invoked", False))
    for operation in operations:
        if not operation.exists_after_apply:
            continue
        display_path = operation.display_path
        if is_plan_main_file(display_path):
            _record_plan_file(session_id, display_path)
        if plan_mode_invoked and is_plan_main_file(display_path) and operation.is_whole_write:
            notices.append(_plan_file_check_notice(_plan_main_path_for(display_path), cwd))
    return notices


def _plan_main_path_for(display_path: str) -> str:
    return display_path


def _plan_file_check_notice(file_path: str, cwd: str) -> str:
    return _llm_notice(plan_file_check(file_path=file_path, cwd=cwd), tag="notice")


def _observe_bash_tool(payload: dict, session_id: str, tool_input: dict) -> None:
    command = tool_input.get("command")
    if not isinstance(command, str) or not command:
        return
    if tool_input.get("run_in_background"):
        task_id = _background_task_id_from_response(payload.get("tool_response"))
    else:
        # 実行上限に達した前景のBashを実行ホストが背景へ移した場合も、応答は構造化`backgroundTaskId`を返す。
        # このタスクは自セッションが起動したものであり、TaskStopの所有判定へ含める。
        task_id = _structured_background_task_id(payload.get("tool_response"))
    if task_id is not None:
        _record_background_task_id(session_id, task_id)
        _remember_background_bash_launch(payload, session_id, task_id)
        if is_main_agent_context(payload):
            function_hook_requests.enqueue(session_id, "background_task", {"id": task_id, "command": command})
    response = payload.get("tool_response")
    if not isinstance(response, dict) or not (response.get("exit_code", 0) != 0 or response.get("interrupted")):
        _agents_server_observations.record_wait_observation_attempt(session_id, command, resolve_hook_agent_id(payload))
    if task_id is None:
        _record_bash_response_state(session_id, command, payload.get("tool_response"))


def _remember_background_bash_launch(payload: dict, session_id: str, task_id: str) -> None:
    if (
        resolve_hook_agent_id(payload) == MAIN_AGENT_ID
        and not is_codex_payload(payload)
        and not is_antigravity_payload(payload)
    ):
        remember_bash_launch(session_id, task_id)


def record_delivered_bash_completion(payload: dict) -> list[str]:
    if resolve_hook_agent_id(payload) != MAIN_AGENT_ID:
        return []
    materials: list[str] = []
    for completion in take_completed_bash_payloads(payload):
        materials.extend(_observe_bash_completion(completion))
    return list(dict.fromkeys(materials))


def _observe_bash_completion(payload: dict) -> list[str]:
    session_id = payload["session_id"]
    tool_input = payload["tool_input"]
    response = payload["tool_response"]
    termination_evidence.observe_tool(json.dumps(payload), after=True)
    observe_verification(payload)
    if payload["hook_event_name"] == "PostToolUseFailure":
        return []
    _record_bash_response_state(session_id, tool_input["command"], response)
    return review_receipt.observe(payload, session_id, "Bash", tool_input, payload["cwd"])


def _observe_tool(payload: dict, session_id: str, tool_name: str, tool_input: dict, cwd: str, event_name: str) -> list[str]:
    _background_tasks.observe_repl_bash(payload, completed=True)

    notice_task_id = _background_tasks.background_task_id_from_notice(payload.get("tool_response"))
    if notice_task_id is None and tool_name != "Bash" and event_name != "PostToolUseFailure":
        notice_task_id = _structured_background_task_id(payload.get("tool_response"))
    if notice_task_id is not None:
        _record_background_task_id(session_id, notice_task_id)

    notices: list[str] = []
    if event_name == "PostToolUseFailure":
        failed_task_id = (
            _background_task_id_from_response(payload.get("tool_response"))
            if tool_input.get("run_in_background")
            else _structured_background_task_id(payload.get("tool_response"))
        )
        if failed_task_id is not None:
            _record_background_task_id(session_id, failed_task_id)
            if tool_name == "Bash":
                _remember_background_bash_launch(payload, session_id, failed_task_id)
            if is_main_agent_context(payload) and isinstance(tool_input.get("command"), str):
                function_hook_requests.enqueue(
                    session_id, "background_task", {"id": failed_task_id, "command": tool_input["command"]}
                )
        return notices
    if (
        tool_name.endswith(SEND_TO_USER_TOOL_SUFFIX)
        and isinstance(tool_use_id := payload.get("tool_use_id"), str)
        and tool_use_id
    ):
        # pyfltr: allow-comment -- 送達した報告への警告は、送信結果の外の添付として届ける（`_common/sent_warnings.py`）。
        notices.extend(sent_warnings.take(session_id, tool_use_id))
    # pyfltr: allow-comment -- 容量の区切りはメイン、委譲先、組み込みの子のそれぞれに処置があるため、主体の判別は通知側が持つ。
    if notice := boundary_notice(session_id, payload):
        notices.append(_llm_notice(notice, tag="notice"))
    if is_main_agent_context(payload):
        uwi_notice = _uwi_completion.build_notice(session_id)
        if uwi_notice is not None:
            notices.append(_llm_notice(uwi_notice, tag="notice"))
        if queue_notice := process_wi_notifications.build_notice(session_id):
            text = _llm_notice(queue_notice.text, tag="notice")
            stage_delivery(
                text, session_id, "process_wi_change_notifications", "notified", queue_notice.receipt, effect="wi_queue"
            )
            if queue_notice.full_guidance:
                stage_delivery(
                    text,
                    session_id,
                    output_policy.GUIDANCE_STATE,
                    process_wi_notifications.GUIDANCE_SUBJECT,
                    process_wi_notifications.GUIDANCE_NAME,
                )
            notices.append(text)

    if tool_name == _ASK_USER_QUESTION_TOOL:
        if answers := _free_text_answers(payload.get("tool_response")):
            subject = json.dumps(
                [payload.get("tool_use_id"), tool_input, payload.get("tool_response")],
                ensure_ascii=False,
                sort_keys=True,
            )
            notices.append(
                _llm_notice(
                    FREE_TEXT_ANSWER,
                    tag="notice",
                    subject=subject,
                )
            )
            for answer in answers:
                for content_notice in content_notices(answer, _HOOK_ID, subject=subject):
                    if content_notice not in notices:
                        notices.append(content_notice)
    elif tool_name == "Skill" and event_name == "PostToolUse":
        skill = tool_input.get("skill")
        if not payload.get("agent_id") and isinstance(skill, str):
            arguments = tool_input.get("args")
            session_title.observe_skill(session_id, skill, arguments if isinstance(arguments, str) else None)
    elif tool_name == "Monitor" and event_name == "PostToolUse":
        # pyfltr: allow-comment -- メインはMonitorの通知で再開する常駐の監視に使うため、案内は委譲先に限る。
        if resolve_hook_agent_id(payload) != MAIN_AGENT_ID:
            notices.append(_llm_notice(SUBAGENT_MONITOR_LAUNCHED, tag="notice"))
    elif tool_name in ("Agent", "Task"):
        agent_id = _background_tasks.async_agent_launch_id(payload.get("tool_response"))
        if agent_id is not None:
            _record_background_task_id(session_id, agent_id)
    elif tool_name in _agents_server_observations.AGENTS_SERVER_HOOK_TOOL_NAMES:
        warnings = _agents_server_observations.observe_tool(
            payload, session_id, tool_name, tool_input, moved_to_background=notice_task_id is not None
        )
        notices.extend(_llm_notice(warning, tag=_WARN_TAG, removable_cause=False) for warning in warnings)
    elif tool_name == "TaskStop":
        consume_completion(session_id, target_ids(tool_input))
        response = payload.get("tool_response")
        if (
            is_main_agent_context(payload)
            and isinstance(response, dict)
            and isinstance(response.get("task_id"), str)
            and isinstance(response.get("message"), str)
            and response["message"].startswith(_TASK_STOP_SUCCESS_PREFIX)
        ):
            function_hook_requests.enqueue(session_id, "background_complete", {"id": response["task_id"]})
    elif tool_name in ("Write", "Edit", "MultiEdit", _hook_tool_input.CODEX_APPLY_PATCH_TOOL):
        notices.extend(_observe_edit_tool(session_id, tool_name, tool_input, cwd))
    elif tool_name in ATK_SHELL_TOOLS:
        _observe_bash_tool(payload, session_id, tool_input)
    return notices


def _redacted_result(payload: dict) -> str | None:
    if payload.get("hook_event_name") != "PostToolUse" or not is_codex_payload(payload):
        return None
    response = payload.get("tool_response")
    redacted = secret_values.redact_tree(response, secret_values.collect())
    if redacted == response:
        return None
    body = redacted if isinstance(redacted, str) else json.dumps(redacted, ensure_ascii=False)
    return f"{SECRET_VALUES_REDACTED}\n{body}"


def main(payload_text: str) -> int:
    begin_delivery()
    notices: list[str] = []
    self_check_notice: str | None = None
    utterance_notices: list[str] = []
    try:
        payload = json.loads(payload_text)
    except json.JSONDecodeError, ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    tool = payload.get("tool_name")
    if (
        isinstance(tool, str)
        and (tool == "functions.exec" or tool.startswith(MCP_NAMESPACES))
        and (operation := _agents_server_observations.operation_notice(payload, now=time.time())) is not None
    ):
        notices.append(_llm_notice(operation))
    parsed = _parse_hook_payload(payload)
    if parsed is not None:
        payload, session_id, tool_name, tool_input, cwd, event_name = parsed
        function_hook_requests.cleanup(session_id)
        set_warning_session_id(session_id)
        if tool_name in {"Bash", "exec_command", "functions.exec"}:
            clock_claims.observe(payload, tool_input.get("command"), session_id)
        if (
            is_codex_payload(payload)
            and tool_name == "Bash"
            and (truncated := codex_truncation.truncation_notice(payload.get("tool_response"))) is not None
        ):
            notices.append(_llm_notice(truncated))
        notices.extend(_observe_tool(payload, session_id, tool_name, tool_input, cwd, event_name))
        utterance_notices = queued_utterances.notices(payload, session_id, content_notices)
        if guidance := completion_guidance.notice_body(payload, session_id, tool_name, tool_input, event_name):
            notices.append(_llm_notice(guidance, tag="notice"))
        if event_name == "PostToolUse" and (upstream := _upstream_notice.observe(payload, session_id)):
            notices.append(upstream)
        if event_name == "PostToolUse" and (tool_name in ATK_SHELL_TOOLS or tool_name in {"Read", "Skill"}):
            review_reads = (
                []
                if is_background_bash_response(payload)
                else review_receipt.observe(payload, session_id, tool_name, tool_input, cwd)
            )
            if review_reads and (payload.get("agent_id") or is_antigravity_payload(payload)):
                notices.append(_llm_notice(review_receipt_materials(paths=review_reads)))
        elif event_name == "PostToolUse" and review_receipt.is_mcp_delivery(tool_name):
            review_receipt.observe(payload, session_id, tool_name, tool_input, cwd)
        if event_name == "PostToolUse" and (tool_name == "Read" or tool_name in ATK_SHELL_TOOLS):
            _persisted_output.observe(payload, session_id, tool_name, tool_input, cwd)
        if event_name == "PostToolUse" and not is_background_bash_response(payload):
            skill_launch_advisor.observe(payload, session_id, tool_name, tool_input, cwd)
        if language_notice := deferred_language_notice(payload):
            notices.append(language_notice)
        self_check_notice = _progress_self_check.claim_notice(payload)
    try:
        termination_evidence.observe_tool(payload_text, after=True)
    except (OSError, ValueError, TypeError, KeyError) as error:
        notices.append(
            _llm_notice(
                tool_result_record_failed(error=str(error)),
                tag="warn",
                removable_cause=False,
            )
        )
    updated_output = _persisted_output.replacement(payload)
    session = payload.get("session_id")
    fresh = set(
        new_notices(session if isinstance(session, str) else "", resolve_hook_agent_id(payload), "posttooluse", notices)
    )
    notices = list(dict.fromkeys(text for text in notices if text in fresh))
    # 途中の発話の通知は本文でなく発話の識別子で抑止する。  pyfltr: allow-comment
    notices.extend(text for text in dict.fromkeys(utterance_notices) if text not in notices)
    # 点検通知は期日ごとに同じ本文を届けるため、周期の管理に任せて重複の除外から外す。  pyfltr: allow-comment
    if self_check_notice is not None:
        notices.append(self_check_notice)
    redacted_result = _redacted_result(payload)
    if notices or updated_output is not None or redacted_result is not None:
        event_name = payload.get("hook_event_name", "PostToolUse")
        if event_name not in {"PostToolUse", "PostToolUseFailure"}:
            event_name = "PostToolUse"
        hook_specific: dict[str, object] = {"hookEventName": event_name}
        if notices:
            hook_specific["additionalContext"] = "\n".join(notices)
        if updated_output is not None:
            hook_specific["updatedToolOutput"] = updated_output
        replacement = {} if redacted_result is None else {"decision": "block", "reason": redacted_result}
        emit_response({**replacement, "hookSpecificOutput": hook_specific})
    return 0
