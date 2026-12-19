r"""Claude Code plugin agent-toolkit: PreToolUse統合フック。  pyfltr: allow-comment

任意ツールの実行前に以下のチェックを順に実行する。
block系checkは1プロセスで直列実行し、最初の違反を終了0の構造化denyで返す。
warn種別のcheckはstdoutの`hookSpecificOutput.additionalContext`へ警告を載せつつ処理を継続する
（exit 0で終了したフックのstderrはコーディングエージェントへ届かないため）。
通常の遮断は不可逆な操作とデータ破損を生む入力に限定し、後続の編集で復元できる結果は警告する。

統合しているチェック:

AskUserQuestion / ExitPlanMode:

- 登録済みの事実を、認可と方針の認識合わせ以外の確認区分で尋ねる`AskUserQuestion`の問いを表示の前に遮断 (block)
- ユーザーが直接読む質問本文・計画本文の文字化けの警告 (warn)
- ユーザーが直接読む英語主体の質問本文・計画本文の案内 (warn)

mcp__plugin_agent-toolkit_agents_server__start / send_message / kill / list:

- 自由本文が役割文書の実行を指す起動の形式を案内 (warn)
- `send_message`・`kill`の空でない`session_id`が指す対象sessionの保存済み`cwd`の欠落は
  所有を確認できないため、入力形式によらず遮断 (block)。
  入力形式（`prompt`・`instruction`・`session_id`の欠落・併用）の検証と修正案内はツールが返す
- 全チェック通過時はClaude Codeで強制承認、Codexで通常の権限フローへ通過

Agent / Task:

- 役割起動で不足する入力や宣言外の説明の案内 (warn)
- 組み込みの汎用定義の起動を、同じ主体が同一入力で再発行するまで遮断 (block)
- 汎用定義の再発行を通した後、セッション記録か`tool_use_id`がない場合、再発行の記録を保存できない場合は案内だけ (warn)

Bash:

- 区切り語を引用しないheredocの本文にあるバッククォート置換 (block) とその他のコマンド置換 (warn)
- パターン一致によるプロセス終了（`pkill`・`killall`等）の遮断 (block)
- 読取の引数・診断破棄、atk出力の接続とwaitの背景化の警告 (warn)
- 未完了のバックグラウンドタスクが書き込む出力ファイルの読取の警告 (warn)
- commitメッセージの書式違反の案内 (warn)

TaskStop:

- 停滞検知完了記録または自セッション起動記録との対象一致による通過と、それ以外の遮断 (block)

Write / Edit / MultiEdit / apply_patch:

- Claude Codeの編集が、未回答の回答待ちとして登録した適用先（と項目）に当たる場合の遮断 (block)
- 文字化け（U+FFFD）検出 (warn)
- `.ps1` / `.ps1.tmpl`へのLF-only書き込み検出 (warn)
- lockfile / 生成物ディレクトリの直接編集 (warn)
- Pythonと計画Markdownの末尾へ混入したツール境界タグ (warn)
- manifestファイルの手編集 (warn)

全ツール共通:

- 委譲先の全体作業契約が起動後に更新された場合の、更新後の内容ごとに1回の案内 (warn)
- `## 原因分析`を書く操作で、主体と文脈ごとに`agent-basics:bugfix`の起動を観測していない場合の1回の案内
  （`operation_skills.OPERATION_SKILLS`）(warn)
- 是正の分類の後のbugfixの未起動と、外部資料のある`add-awi-by-user`のintake-requestの未起動の1回の案内
  （`skill_launch_advisor`）(warn)

WebFetch（REPLの中の`tools.WebFetch`を含む）:

- X投稿のURLの取得で、同じ呼出主体が`agent-basics:fetch-sources`を起動していない場合の投稿ごとに1回の案内
  （`skill_launch_advisor.fetch_sources_notice`）(warn)

各チェックの詳細仕様（対象パターン・エラー文言・例外条件）は対応する実装関数のdocstringを参照する。

ホスト差の扱い:

- 編集入力は`_hook_tool_input`が共通の操作記録へ正規化し、各判定処理はホストを区別しない
- シェル入力は読込直後に`_hook_tool_input.normalize_shell_payload`が`Bash`・`PowerShell`の形へそろえ、
  Codexの`exec_command`などの別名と`cmd`・`workdir`を各判定処理へ渡さない
- 空でない文字列の`turn_id`を持つ入力をCodexと判定し、この判定はpayloadの読込直後に一度だけ行う
- PowerShellの改行を確かめる処理はClaudeの`Write`へ限定する
- 警告は1つの`hookSpecificOutput.additionalContext`へ結合し、遮断は最初の違反を`permissionDecisionReason`へ返す
"""

from __future__ import annotations

import json
import os
lazy import dataclasses

from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import config_approvals
lazy from agent_toolkit._atk.completion_correction import HOLD_NEXT_ACTION, HOLD_REASON, claim_unresolved_correction_hold
lazy from agent_toolkit._atk.send_to_user_recovery import load_body_reference
lazy from agent_toolkit._atk.wi import operation_permissions
lazy from agent_toolkit._common import commit_hook_environment, delegated_session, send_delivery_ids, send_to_user
lazy from agent_toolkit._common.agents_server_tools import is_send_to_user_tool
lazy from agent_toolkit._common.bash_invocations import extract_bash_invocations, heredoc_substitution_commands
lazy from agent_toolkit._common.session_state import read_state
lazy from agent_toolkit._common.shell_segments import extract_execution_segments
lazy from agent_toolkit._common.shell_tokens import ATK_SHELL_TOOLS, is_atk_command, strip_redirections
lazy from agent_toolkit._hooks import agent_id as _agent_id
lazy from agent_toolkit._hooks import (
    background_task_outputs as _background_task_outputs,
)
lazy from agent_toolkit._hooks import (
    bugfix_gate,
    clock_claims,
    correction_record,
    delivered_repost_gate,
    permission_denial_notice,
    provisional,
    repository_protection,
    skill_launch_advisor,
    work_contract,
)
lazy from agent_toolkit._hooks import (
    tool_input as _hook_tool_input,
)
lazy from agent_toolkit._hooks.agents_server_observations import start_observation_input
lazy from agent_toolkit._hooks.background_tasks import observe_repl_bash
lazy from agent_toolkit._hooks.completion_report_gate import completion_prerequisite, retained_item_notice
lazy from agent_toolkit._hooks.host import is_antigravity_payload, is_codex_payload
lazy from agent_toolkit._hooks.improvement_status_advisor import format_guidance_notice
lazy from agent_toolkit._hooks.message_format import llm_notice
lazy from agent_toolkit._hooks.norm_excuse_gate import warning_for_texts
lazy from agent_toolkit._hooks.notice import (
    _WARN_TAG,
    NoticeText,
    begin_delivery,
    emit_response,
    new_notices,
    notice_cycle,
    set_warning_session_id,
)
lazy from agent_toolkit._hooks.notice_render import (
    bash_completion_record_failed,
    review_receipt_materials,
    unread_output_evidence,
    unread_review_materials,
    user_output_invalid_reference,
)
lazy from agent_toolkit._hooks.notice_text import (
    BACKGROUND_OUTPUT_INCOMPLETE,
    SHELL_BLOCK_NOT_EXECUTED_NOTICE,
    USER_OUTPUT_CONFLICTING_BODY,
    USER_OUTPUT_MAIN_ONLY,
)
lazy from agent_toolkit._hooks.posttooluse import record_delivered_bash_completion
lazy from agent_toolkit._hooks.pretooluse import decision_signal_checks, gh_content, intake_edit, user_facing_checks
lazy from agent_toolkit._hooks.pretooluse import operation_skills as _operation_skills
lazy from agent_toolkit._hooks.pretooluse.agent_checks import (
    _AGENTS_SERVER_KILL_TOOLS,
    _AGENTS_SERVER_SEND_TOOLS,
    _AGENTS_SERVER_TOOL_NAMES,
    _check_agents_server_continuation_target,
    _check_task_stop,
    check_generic_agent_launch,
)
lazy from agent_toolkit._hooks.pretooluse.content_checks import (
    _check_lockfiles,
    _collect_edit_operation_warnings,
)
lazy from agent_toolkit._hooks.pretooluse.decision import Decision
lazy from agent_toolkit._hooks.pretooluse.notices import _block_notice, _llm_notice
lazy from agent_toolkit._hooks.pretooluse.pyfltr_arguments import short_static_file_warning
lazy from agent_toolkit._hooks.pretooluse.role_definition_reads import subagent_definition_read_notice
lazy from agent_toolkit._hooks.pretooluse.shell_checks import (
    _check_bash_atk_output_loss,
    _check_bash_option_after_terminator,
    _check_bash_process_kill_by_pattern,
    _check_bash_self_matching_pgrep,
    _check_bash_unquoted_heredoc_substitution,
    _check_read_predicate_stderr_discard,
    _git_commit_messages,
    _git_commit_warning,
    _warn_container_root_bind_mount,
    _warn_git_rev_parse_short_multiple,
    _warn_windows_drive_letter_path,
)
lazy from agent_toolkit._hooks.pretooluse.shell_checks_backup import _warn_backup_copy_outside_temp
lazy from agent_toolkit._hooks.pretooluse.shell_checks_git import (
    check_shared_stash_creation,
    commit_input_unchanged_by_options,
    duplicate_autosquash_subject,
    static_commit_body_safe,
)
lazy from agent_toolkit._hooks.pretooluse.task_document_launch import AGENT_TOOL_NAMES, check_task_document_launch
lazy from agent_toolkit._hooks.pretooluse.warning_context import (
    format_warning_context,
)
lazy from agent_toolkit._hooks.response_language_advisor import deferred_language_notice

_SEARCH_TOOL_NAMES: frozenset[str] = frozenset({"Grep", "Glob"})
_MAIN_ONLY_MCP_TOOLS = frozenset(
    f"{prefix}{name}"
    for prefix in ("mcp__plugin_agent-toolkit_agents_server__", "mcp__agents_server__")
    for name in ("send_to_user", "send_to_user_preflight", "compact_conversation", "apply_runtime_changes")
)


def main(payload_text: str, *, initial_notices: tuple[str, ...] = ()) -> int:
    """エントリポイント。

    exit code契約:

    - exit 0: 通過（違反なし / スキップ対象ツール / 想定外入力 / warnのみ）
    - exit 0 + permissionDecision=deny: 正常な拒否（専用の理由欄で返す）

    予期せぬ例外は0にフォールバックする（pluginのhookが破損して編集できなくなることを避けるため）。
    各判定は結果を`Decision`で返し、標準出力・標準エラーへの書き込みは本関数と`_emit`だけが行う。
    """
    begin_delivery()
    try:
        payload = json.loads(payload_text)
    except json.JSONDecodeError, ValueError:
        # 想定外入力ではフックを無効化（実処理の破損を避ける安全側の判定）
        return 0
    if not isinstance(payload, dict):
        return 0
    payload = _hook_tool_input.normalize_shell_payload(payload)

    tool_name = payload.get("tool_name", "")
    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return 0
    session_id_raw = payload.get("session_id", "")
    session_id = session_id_raw if isinstance(session_id_raw, str) else ""
    set_warning_session_id(session_id)

    is_codex = is_codex_payload(payload)

    actor = _agent_id.resolve_hook_agent_id(payload)
    with notice_cycle(session_id, "pretooluse", actor):
        pending_notices: list[str] = list(initial_notices)
        if language_notice := deferred_language_notice(payload):
            pending_notices.append(language_notice)
        if not is_codex and not is_antigravity_payload(payload):
            try:
                if materials := record_delivered_bash_completion(payload):
                    pending_notices.append(_llm_notice(review_receipt_materials(paths=materials)))
            except OSError, ValueError, TypeError, KeyError:
                pending_notices.append(
                    _llm_notice(
                        bash_completion_record_failed(),
                        tag="warn",
                        removable_cause=False,
                    )
                )
        if denial_notice := permission_denial_notice.next_notice(payload, session_id):
            pending_notices.append(denial_notice)
        decision = _decide(payload, tool_name, tool_input, session_id, is_codex=is_codex)
        protection = repository_protection.check(tool_name, tool_input, str(payload.get("cwd", "")))
        if protection is not None:
            decision = dataclasses.replace(decision, block="\n\n".join(filter(None, (decision.block, protection))))
        if decision.block is None and not decision.allow and not is_codex:
            authorization = operation_permissions.pretooluse(payload)
            if authorization is not None:
                decision = dataclasses.replace(
                    decision,
                    allow=authorization.allow,
                    notices=decision.notices + ((authorization.context,) if authorization.context else ()),
                )
        if warning := delivered_repost_gate.pretooluse_notice(payload, session_id):
            pending_notices.append(warning)
        if decision.block is None:
            pending_notices.extend(
                _unread_material_notices(payload, tool_name, decision.updated_input or tool_input, session_id)
            )
        if warning := bugfix_gate.verification_notice(payload, tool_name, tool_input, session_id):
            pending_notices.append(warning)
        correction_warning = (
            correction_record.correction_notice(payload, tool_name, tool_input, session_id)
            if decision.block is None and not is_codex and not is_antigravity_payload(payload)
            else ""
        )
        if correction_warning:
            pending_notices.append(correction_warning)
        if decision.block is None:
            skill_warnings = _operation_skills.notices(payload, tool_name, tool_input, session_id)
            pending_notices.extend(skill_warnings)
            # pyfltr: allow-comment -- 同じ操作へ是正の記録やbugfixの案内を既に出したときは、是正のbugfixの案内を重ねない。
            pending_notices.extend(
                skill_launch_advisor.correction_notices(
                    payload, tool_name, tool_input, session_id, include_bugfix=not correction_warning and not skill_warnings
                )
            )
            if warning := skill_launch_advisor.intake_notice(payload, tool_name, tool_input, session_id):
                pending_notices.append(warning)
            if warning := skill_launch_advisor.publish_notice(payload, tool_name, tool_input, session_id):
                pending_notices.append(warning)
            if warning := skill_launch_advisor.fetch_sources_notice(payload, tool_name, tool_input, session_id):
                pending_notices.append(warning)
        if (
            decision.block is None
            and not is_antigravity_payload(payload)
            and (boundary := intake_edit.notice(payload, tool_name, tool_input, session_id))
        ):
            pending_notices.append(boundary)
        if policy := provisional.changes(session_id, actor, payload, "pretooluse"):
            pending_notices.append(policy)
        contract_update = work_contract.delegated_notice(session_id, agent=_agent_id.resolve_hook_agent_id(payload))
        if contract_update:
            item, revision = contract_update
            pending_notices.append(
                _llm_notice(
                    item,
                    tag="warn",
                    removable_cause=True,
                    escalate_on_repeat=False,
                    repeat_identity=revision,
                )
            )
        if (
            decision.block is None
            and not is_codex
            and tool_name == "Bash"
            and str(payload.get("tool_use_id", "")).startswith("repl_")
        ):
            observe_repl_bash(payload)
        return _emit(
            decision,
            pending_notices,
            session_id=session_id,
            actor=actor,
            is_codex=is_codex,
            shell_tool=tool_name in ATK_SHELL_TOOLS,
        )


def _unread_material_notices(payload: dict, tool_name: str, tool_input: dict, session_id: str) -> list[str]:
    """未取得のレビュー資料と退避出力を警告する。  pyfltr: allow-comment

    読取を観測できないホスト（Antigravityなど）でも作業を止めないためである。
    """
    found = []
    if tool_name in ATK_SHELL_TOOLS:
        from agent_toolkit._hooks.review_receipt import missing_before_response

        if missing := missing_before_response(payload, session_id, tool_input):
            found.append(unread_review_materials(paths=missing))
    if is_send_to_user_tool(tool_name) and isinstance(message := tool_input.get("message"), str):
        from agent_toolkit._hooks.persisted_output import unread_evidence

        if unread := unread_evidence(payload, session_id, message):
            found.append(unread_output_evidence(path=unread))
    notices = []
    for item in found:
        notices.append(_llm_notice(item, tag="warn", removable_cause=True, escalate_on_repeat=False))
    return [text for text in notices if text]


def _decide(payload: dict, tool_name: str, tool_input: dict, session_id: str, *, is_codex: bool) -> Decision:
    # Code Modeも個々のMCP呼び出しをこの設定hookへ通す。MCP起動環境にはない組み込みagent_idもここで判定する。
    if tool_name in _MAIN_ONLY_MCP_TOOLS and (
        payload.get("agent_id") is not None or delegated_session.is_delegated(os.environ)
    ):
        return Decision(block=_block_notice(USER_OUTPUT_MAIN_ONLY, check=Check.AUTHORITY))
    if tool_name in _MAIN_ONLY_MCP_TOOLS and tool_name.endswith("__send_to_user_preflight"):
        draft = tool_input.get("draft")
        prerequisite = completion_prerequisite(payload, session_id, draft)
        warning = retained_item_notice(draft) if isinstance(draft, str) else ""
        guidance = format_guidance_notice({**payload, "last_assistant_message": draft}) if isinstance(draft, str) else ""
        context = "\n\n".join(part for part in (prerequisite, warning, guidance) if part)
        return Decision(allow=True, context=context or None, updated_input={"checked": True, "ready": not context})
    hydrated = None
    if is_send_to_user_tool(tool_name) and (reference := tool_input.get("body_ref")) is not None:
        if tool_input.get("message") is not None:
            return Decision(block=_block_notice(USER_OUTPUT_CONFLICTING_BODY, check=Check.MISTAKE))
        try:
            text = load_body_reference(session_id, reference)
        except ValueError as error:
            return Decision(block=_block_notice(user_output_invalid_reference(diagnostic=str(error)), check=Check.MISTAKE))
        hydrated = {key: value for key, value in tool_input.items() if key != "body_ref"} | {"message": text}
        tool_input = hydrated
    if (
        tool_name == "AskUserQuestion"
        and not is_codex
        and (fact_block := decision_signal_checks.question_fact_block(session_id, tool_input))
    ):
        return Decision(block=fact_block)
    if tool_name in user_facing_checks.USER_FACING_TEXT_TOOL_NAMES:
        return user_facing_checks.decide_user_facing_text_tool(payload, tool_name, tool_input)
    if tool_name in _MAIN_ONLY_MCP_TOOLS:
        message = tool_input.get("message")
        if (
            is_send_to_user_tool(tool_name)
            and tool_input.get("kind") == "completion"
            and isinstance(message, str)
            and not is_codex
            and payload.get("runtime") in (None, "claude")
            and claim_unresolved_correction_hold(session_id, payload.get("transcript_path"))
        ):
            return Decision(
                block=_block_notice(
                    NoticeText(HOLD_REASON, HOLD_NEXT_ACTION + "処置を確認してから完了報告を送ってください。"),
                    check=Check.MISTAKE,
                )
            )
        warnings = []
        if (
            is_send_to_user_tool(tool_name)
            and send_to_user.is_completion(message, tool_input.get("kind"))
            and (prerequisite := completion_prerequisite(payload, session_id, message))
        ):
            warnings.append(prerequisite)
        if is_send_to_user_tool(tool_name) and isinstance(message, str):
            if timing := clock_claims.warning([message], payload, skip_masked=True):
                warnings.append(timing)
            if notation := clock_claims.notation_warning([message]):
                warnings.append(notation)
            if warning := warning_for_texts((message,), session_id, event_id=payload.get("tool_use_id")):
                warnings.append(warning)
        return Decision(allow=True, notices=tuple(warnings), updated_input=hydrated)
    if tool_name == "Skill":
        return Decision()
    if tool_name in _AGENTS_SERVER_TOOL_NAMES:
        return _decide_agents_server_tool(payload, tool_name, tool_input, session_id)
    if tool_name in AGENT_TOOL_NAMES:
        decision = check_task_document_launch(tool_name, tool_input)
        if decision.block is not None:
            return decision
        generic_block, warning = check_generic_agent_launch(payload, tool_name, tool_input)
        if generic_block:
            return dataclasses.replace(decision, block=generic_block)
        if warning:
            return dataclasses.replace(decision, notices=(*decision.notices, warning))
        return decision
    if tool_name in ATK_SHELL_TOOLS:
        command = tool_input.get("command")
        shell = _decide_bash_tool(payload, tool_input, session_id, is_codex=is_codex) if tool_name == "Bash" else Decision()
        if shell.block is not None:
            return shell
        if isinstance(command, str) and (message := check_shared_stash_creation(command)):
            shell = dataclasses.replace(shell, notices=(*shell.notices, message))
        if isinstance(command, str):
            return _decide_model_settings(payload, command, session_id, shell, is_codex=is_codex)
        return shell
    if tool_name == "TaskStop":
        return Decision(block=_check_task_stop(session_id, tool_input))
    cwd_raw = payload.get("cwd", "")
    cwd = cwd_raw if isinstance(cwd_raw, str) else ""
    if tool_name in _SEARCH_TOOL_NAMES:
        return Decision()
    if tool_name == "Read" and (role_read := subagent_definition_read_notice(tool_name, tool_input, cwd, session_id, payload)):
        decided = _decide_edit_tool(tool_name, tool_input, cwd, payload)
        return dataclasses.replace(decided, notices=(*decided.notices, role_read))
    if (
        not is_codex
        and not is_antigravity_payload(payload)
        and (pending_block := decision_signal_checks.pending_edit_block(payload, tool_name, tool_input, cwd, session_id))
    ):
        return Decision(block=pending_block)
    return _decide_edit_tool(tool_name, tool_input, cwd, payload)


def _emit(
    decision: Decision,
    pending_notices: list[str],
    *,
    session_id: str = "",
    actor: str = "",
    is_codex: bool,
    shell_tool: bool = False,
) -> int:
    hook_output: dict[str, object] = {"hookEventName": "PreToolUse"}
    # Codexは入力書換えを伴うallowだけを受理する。通常通過の権限判定はホストへ委ねる。
    force_allow = decision.allow and not is_codex
    if decision.block is not None:
        hook_output["permissionDecision"] = "deny"
        reason = decision.block
        if shell_tool and not decision.shell_context_in_block:
            reason += "\n\n" + llm_notice(SHELL_BLOCK_NOT_EXECUTED_NOTICE, "pretooluse")
        hook_output["permissionDecisionReason"] = reason
    elif decision.ask is not None and not is_codex:
        hook_output["permissionDecision"] = "ask"
        hook_output["permissionDecisionReason"] = decision.ask
    else:
        if force_allow or decision.updated_input is not None:
            hook_output["permissionDecision"] = "allow"
        if decision.updated_input is not None:
            hook_output["updatedInput"] = decision.updated_input
    contexts = list(
        dict.fromkeys(
            [
                *new_notices(session_id, actor, "pretooluse", (decision.context or "", *decision.notices)),
                *filter(None, pending_notices),
            ]
        )
    )
    pending_notices.clear()
    if contexts:
        hook_output["additionalContext"] = format_warning_context(contexts)
    if len(hook_output) > 1:
        emit_response({"hookSpecificOutput": hook_output})
    return 0


def _decide_agents_server_tool(payload: dict, tool_name: str, tool_input: dict, session_id: str) -> Decision:
    if tool_name.endswith("__start_submit"):
        arguments = tool_input.get("arguments")
        return dataclasses.replace(
            check_task_document_launch(tool_name.removesuffix("_submit"), arguments if isinstance(arguments, dict) else {}),
            allow=True,
        )
    launch = check_task_document_launch(tool_name, tool_input)
    if tool_name in _AGENTS_SERVER_SEND_TOOLS | _AGENTS_SERVER_KILL_TOOLS:
        actor = _agent_id.resolve_hook_agent_id(payload)
        decision = _check_agents_server_continuation_target(session_id, tool_input, actor=actor)
        if decision.allow and tool_name in _AGENTS_SERVER_SEND_TOOLS and not is_codex_payload(payload):
            updated = send_delivery_ids.reserve(session_id, tool_input, actor)
            if updated is not None:
                return dataclasses.replace(decision, updated_input=updated)
        return decision
    if tool_name.endswith("__start") and not is_codex_payload(payload):
        updated = start_observation_input(session_id, tool_input, _agent_id.resolve_hook_agent_id(payload))
        return dataclasses.replace(launch, allow=True, updated_input=updated)
    return dataclasses.replace(launch, allow=True)


def _model_setting_writes(command: str, *, bash: bool = False) -> list[tuple[str, ...]]:
    """モデル・接続設定か一時指定を書き換える`atk config`の、`config`に続く引数をコマンドごとに返す。  pyfltr: allow-comment"""
    segments = (
        [invocation.segment for invocation in extract_bash_invocations(command)]
        if bash
        else extract_execution_segments(command)
    )
    writes: list[tuple[str, ...]] = []
    for segment in segments:
        tokens = segment.tokens
        if not segment.resolved or not tokens or not is_atk_command(tokens) or tokens[1:2] != ("config",):
            continue
        arguments = strip_redirections(tokens[2:])
        if arguments[:1] == ("update",) and "--help" not in arguments and "-h" not in arguments:
            operation = config_approvals.update_operation(command) if len(segments) == 1 else None
            if operation is None or config_approvals.protects_update(operation):
                writes.append(arguments)
        elif config_approvals.protects_arguments(arguments):
            writes.append(arguments)
    return writes


def _decide_model_settings(payload: dict, command: str, session_id: str, shell: Decision, *, is_codex: bool) -> Decision:
    """モデル・接続設定の書き換えは、回答済みの承認のUWIと中身が一致するときだけ確認なしで通す。  pyfltr: allow-comment

    一致しないとき、確認に答える人がいない実行（agents_serverの担当）とCodexでは拒否し、承認のUWIを出す次の操作を示す。
    対話中のClaude Codeでは確認を出す。`claude -p`の起動は見分けられないため、確認の文面にも同じ次の操作を書く。
    """
    writes = _model_setting_writes(command)
    substituted = any(_model_setting_writes(source, bash=True) for source in heredoc_substitution_commands(command))
    if not writes and not substituted:
        return shell
    tool_use_id = payload.get("tool_use_id")
    if (
        not substituted
        and len(writes) == 1
        and (
            approved := config_approvals.consume_for_command(
                writes[0],
                command,
                session_id=session_id,
                tool_use_id=tool_use_id if isinstance(tool_use_id, str) else "",
            )
        )
    ):
        return dataclasses.replace(
            shell, allow=True, context=f"UWI {approved}でユーザーが承認したモデル・接続設定の変更と一致したため通す。"
        )
    guidance = config_approvals.pace_release_guidance(writes)
    if is_codex or delegated_session.is_delegated(os.environ):
        return Decision(
            block=Check.AUTHORITY.explain(
                "モデル・接続設定または一時指定の変更には、ユーザーの承認が要ります。" + guidance + config_approvals.NEXT_ACTION
            )
        )
    return dataclasses.replace(
        shell,
        ask="モデル・接続設定または一時指定の変更を許可しますか。"
        + guidance
        + f"（確認に答える人がいない実行では、エージェントは`atk config {config_approvals.SUBCOMMAND}`で承認のUWIを出す）",
    )


def _decide_bash_tool(payload: dict, tool_input: dict, session_id: str, *, is_codex: bool) -> Decision:
    """一括終了とheredoc本文のバッククォート置換を遮断し、回復可能な問題は警告する。 pyfltr: allow-comment"""
    command = tool_input.get("command")
    if not isinstance(command, str):
        return Decision()
    cwd_raw = payload.get("cwd", "")
    cwd = cwd_raw if isinstance(cwd_raw, str) else ""
    if block := _check_bash_process_kill_by_pattern(command):
        return Decision(block=block)
    warnings: list[str] = []
    if heredoc := _check_bash_unquoted_heredoc_substitution(command):
        message, block = heredoc
        if block:
            return Decision(block=message, shell_context_in_block=True)
        warnings.append(message)
    if role_read := subagent_definition_read_notice("Bash", tool_input, cwd, session_id, payload):
        warnings.append(role_read)
    if duplicate_subject := duplicate_autosquash_subject(command, cwd):
        notice, block = duplicate_subject
        if block:
            return Decision(block=notice)
        warnings.append(notice)
    messages = tuple(_git_commit_messages(command, cwd=cwd))
    hook_installed = not is_antigravity_payload(payload) and commit_hook_environment.commit_hook_installed(is_codex=is_codex)
    if (
        messages
        and (
            not hook_installed
            or commit_input_unchanged_by_options(command)
            and not any(line.startswith("#") for message in messages for line in message.splitlines())
            and static_commit_body_safe(command, cwd)
        )
        and (warning := _git_commit_warning(messages))
    ):
        warnings.append(warning)
    if timing := clock_claims.warning(clock_claims.wi_bodies(command, cwd), payload):
        warnings.append(timing)
    if output_loss := _check_bash_atk_output_loss(command, is_claude=not is_codex and not is_antigravity_payload(payload)):
        warnings.append(output_loss)
    for check in (
        _check_bash_self_matching_pgrep,
        _check_read_predicate_stderr_discard,
        _warn_git_rev_parse_short_multiple,
        _warn_container_root_bind_mount,
    ):
        if message := check(command):
            warnings.append(message)
    if "--short-static" in command and (short_static := short_static_file_warning(command, cwd)):
        warnings.append(short_static)
    if backup_warning := _warn_backup_copy_outside_temp(command, cwd):
        warnings.append(backup_warning)
    if search_warning := _check_bash_option_after_terminator(command, session_id, _agent_id.resolve_hook_agent_id(payload)):
        warnings.append(search_warning)
    drive_letter_path_warning = _warn_windows_drive_letter_path(command, is_codex=is_codex)
    if drive_letter_path_warning is not None:
        warnings.append(drive_letter_path_warning)
    transcript_path = payload.get("transcript_path")

    if (
        isinstance(transcript_path, str)
        and transcript_path
        and read_state(session_id).get("background_task_ids")
        and _background_task_outputs.reads_pending_output(command, transcript_path, session_id)
    ):
        warnings.append(
            _llm_notice(
                BACKGROUND_OUTPUT_INCOMPLETE, tag=_WARN_TAG, removable_cause=True, subject=command, escalate_on_repeat=False
            )
        )
    if "gh" in command:
        refusal, notice = gh_content.check_posts(command, cwd)
        if refusal:
            return Decision(
                block=_block_notice(refusal, fix="指摘された箇所を一般的な表現に直してください。", check=Check.SECRET)
            )
        if notice:
            warnings.append(
                _llm_notice(
                    notice,
                    tag=_WARN_TAG,
                    fix="設定画面で非公開の語の一覧を確認してください。",
                    removable_cause=True,
                    escalate_on_repeat=False,
                )
            )
    return Decision(notices=tuple(warnings))


def _decide_edit_tool(tool_name: str, tool_input: dict, cwd: str, payload: dict | None = None) -> Decision:
    """共通編集単位ごとに警告が必要か判定する。

    ClaudeのWrite・Edit・MultiEditとCodexの`apply_patch`を`_hook_tool_input`が
    同一の操作記録へ変換するため、各判定処理はホストを区別しない。
    複数の対象と判定処理が返す警告は1つの`additionalContext`へ結合する。
    """
    operations = _hook_tool_input.parse_operations(tool_name, tool_input, cwd)
    if operations is None:
        return Decision()
    images: dict[int, _hook_tool_input.MaterializedEdit | None] = {}
    warnings = _check_lockfiles(tool_name, [path for operation in operations for path in operation.display_paths])
    for index, operation in enumerate(operations):
        warnings.extend(_collect_edit_operation_warnings(tool_name, operation, index, images))
    if timing := clock_claims.warning(
        (fragment.after for operation in operations for fragment in operation.fragments if isinstance(fragment.after, str)),
        payload,
    ):
        warnings.append(timing)
    return Decision(notices=tuple(warnings))
