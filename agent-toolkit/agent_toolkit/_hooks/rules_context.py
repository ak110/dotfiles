"""起動時と圧縮後のコンテキストへ、入口の起動の案内とその場で決まる値を追加するhandler。

規範の本文は載せない。メインへは入口のスキルの起動を、委譲先へは起動の本文の原本の所在を案内する。
委譲先かどうかは`_hooks.agent_id`が、`agents_server`の環境変数と組み込みの委譲機能の子が入力に持つ`agent_id`で判定する。

出力する自動挿入本文は`atk-auto`で囲む。process-loopが渡したユーザー自身の入力は
`forwarded-user-input`で囲む。読み手のエージェントが区分ごとに生成主体と種別を
判別できるようにするためであり、区分ごとに囲んだ本文を全体で重ねて囲まない。

Claude CodeはJSONのadditionalContextを10,000文字で保存先とプレビューへ置き換える。
通知をそのまま届けるため、最大構成の追加コンテキストを同じ上限へ収める契約テストを置く。
"""

from __future__ import annotations

import contextlib
import html
import json
import os
import pathlib
import time
from collections.abc import Sequence
lazy import re
lazy import shlex
lazy import urllib.parse
lazy from typing import Any

from agent_toolkit._atk import managed_temp
from agent_toolkit._common import (
    atomic_file,
    delegated_session,
    mcp_environment,
    message_format,
    plugin_environment,
    skill_modes,
)
from agent_toolkit._common.rejection import Check
from agent_toolkit._hooks import plugin_resources
from agent_toolkit._hooks.notice import NoticeText, begin_delivery, emit_response, forget_subject_notices, new_notices
from agent_toolkit._hooks.notice import formatter as _notice_formatter
lazy from agent_toolkit._atk import claude_code_mode, usage_control
lazy from agent_toolkit._common import (
    host_homes,
    plugin_roots,
    review_batch_observation,
    session_activity,
    session_review,
    session_review_analysis,
    session_state,
    wait_schedule,
)
lazy from agent_toolkit._common.session_state import update_state
lazy from agent_toolkit._hooks import (
    agents_server_session_advisor,
    notice_render,
    progress_self_check,
    provisional,
    repository_protection,
    session_title,
    timing,
    work_contract,
)
lazy from agent_toolkit._hooks.agent_id import MAIN_AGENT_ID, is_main_agent_context, resolve_hook_agent_id
lazy from agent_toolkit._hooks.notice_text import (
    AFTER_CONTEXT_COMPACTION,
    BACKGROUND_TASKS_DISABLED_NOTICE,
    CODEX_ENTRY_READ_NOTICE,
    ENTRY_COMPACT_NOTICE,
    ENTRY_START_NOTICE,
    FINAL_REPLY_WITHOUT_SCREEN,
    QUESTIONS_WITH_TOOL,
)
lazy from agent_toolkit._hooks.review_receipt import forget_reads as forget_review_receipt_reads


def completion_playbook_path() -> pathlib.Path:
    return plugin_resources.skill_document_path(review_batch_observation.REPORT_PLAYBOOK)


_HOOK_ID = "rules_context"
_llm_notice = _notice_formatter(_HOOK_ID)

PLUGIN_ROOT = plugin_resources.plugin_root()
SUBAGENT_PLAYBOOK_PATH = PLUGIN_ROOT / "skills/delegate/references/subagent.md"
"""委譲先に共通の手順書。`agents_server`が起動時に届ける本文の原本でもある。  pyfltr: allow-comment"""


def delegated_compact_notice(
    launch: work_contract.DelegatedLaunch | None, own_records: Sequence[pathlib.Path] = ()
) -> NoticeText:
    whole = launch.whole_contract if launch is not None else None
    handoff = launch.handoff if launch is not None else None
    return notice_render.delegated_compaction(
        playbook=str(SUBAGENT_PLAYBOOK_PATH),
        own_records=[str(path) for path in own_records],
        whole_contract=str(whole) if whole is not None else None,
        handoff=str(handoff) if handoff is not None and pathlib.Path(handoff).is_file() else None,
    )


CLAUDE_CODE_OUTPUT_LIMIT = 10_000


def _launch_input_process_wi(data: dict[str, Any]) -> tuple[bool, str | None]:
    skill, arguments = data.get("skill"), data.get("arguments")
    if not isinstance(skill, str):
        return False, None
    work, work_arguments = skill_modes.resolve_work(skill, arguments if isinstance(arguments, str) else None)
    return skill_modes.entry_work(work) == "process-wi", work_arguments


def compose_session_start(
    source: str,
    *,
    delegated: bool,
    host: str,
    launch: work_contract.DelegatedLaunch | None = None,
    own_records: Sequence[pathlib.Path] = (),
    cli_in_system_prompt: bool = False,
) -> str | None:
    parts: list[str] = []
    if not delegated and (raw := os.environ.get(mcp_environment.SESSION_START_INPUT_ENV)):
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("source") != "run-skill":
            raise ValueError(Check.MISTAKE.explain("起動入力はsourceがrun-skillのJSON objectで指定する"))
        # 参照先ごとに適用する時機が異なる。過去の実行のUWIの照会は作業開始前の契約であり、
        # 終了契約と同じ案内に束ねると照会が報告工程まで遅れる。
        # 作業の始め方は目的文が示す。ここでは起動を差し込まず、終了契約の所在だけを示す。
        guidance = (
            f"作業を始める前に、manage-wiスキル（`agent-toolkit:{review_batch_observation.ANSWER_TRANSITIONS}`）を起動し、"
            "「`atk run-skill`の過去の実行のUWI」に従って過去の実行のUWIを照会してください。"
        )
        if data.get("batch_manifest"):
            # batchの手順書は起動から保存までの手順全体であり、終了契約に含めない。
            guidance += (
                "\nbatchの起動から保存までは、"
                f"review-sessionスキルの参照資料（`agent-toolkit:{review_batch_observation.BATCH_PLAYBOOK}`）に従ってください。"
            )
        guidance += f"\n次の終了契約: 完了報告の手順書`{completion_playbook_path()}`の全文を読んでください。"
        parts.append(
            message_format.auto_message(
                "起動入力: " + html.escape(json.dumps(data, ensure_ascii=False)) + "\n" + guidance,
                source=data["source"],
                kind="startup-input",
            )
        )
    if delegated:
        if source == "compact":
            parts.append(_llm_notice(delegated_compact_notice(launch, own_records)))
    elif source in _CONTEXT_LOSING_SOURCES:
        parts.append(_llm_notice(ENTRY_COMPACT_NOTICE if source == "compact" else ENTRY_START_NOTICE))
        if host == "codex":
            parts.append(_llm_notice(CODEX_ENTRY_READ_NOTICE))
    if not delegated and source == "startup" and (notice := usage_control.review_notice()):
        parts.append(_llm_notice(notice))
    if host == "claude" and not delegated and _without_screen():
        parts.append(_llm_notice(FINAL_REPLY_WITHOUT_SCREEN))
    elif host == "claude" and not delegated:
        parts.append(_llm_notice(QUESTIONS_WITH_TOOL))
    toolkit_root = plugin_resources.plugin_root()
    cli = "" if cli_in_system_prompt else plugin_environment.cli_instructions(toolkit_root)
    if not delegated and host in {"claude", "codex"}:
        with contextlib.suppress(plugin_roots.PluginRootError):
            basics_root = plugin_roots.resolve_plugin_root("agent-basics", toolkit_root, host)
            cli = f"{cli}\n{plugin_roots.agent_basics_runtime_notice(basics_root, host)}"
    if host == "claude" and wait_schedule.background_tasks_disabled():
        cli = f"{cli}\n\n{BACKGROUND_TASKS_DISABLED_NOTICE}".lstrip()
    if cli:
        parts.append(_llm_notice(cli))
    return "\n\n".join(parts) or None


def _without_screen() -> bool:
    """run-skillと、`CLAUDE_CODE_ENTRYPOINT`が`sdk-cli`（`claude -p`）の起動を画面のない起動とする。  pyfltr: allow-comment

    対話の`cli`、agents_serverの委譲先の`sdk-py`、未観測の値と未設定は、画面のある起動の文面のままにする。
    """
    return bool(os.environ.get("AGENT_TOOLKIT_RUN_SKILL_ID")) or os.environ.get("CLAUDE_CODE_ENTRYPOINT") == "sdk-cli"


def _is_automated_session_start(*, delegated: bool) -> bool:
    return (
        delegated
        or delegated_session.is_delegated(os.environ)
        or bool(os.environ.get("AGENT_TOOLKIT_RUN_SKILL_ID"))
        or bool(os.environ.get(mcp_environment.SESSION_START_INPUT_ENV))
        or os.environ.get("AGENT_TOOLKIT_PROCESS_LOOP_SESSION") == "1"
        or session_activity.started_by_agent_tool("SessionStart")
    )


_CONTEXT_LOSING_SOURCES = frozenset({"startup", "clear", "compact"})
"""会話のコンテキストを引き継がずに始まるSessionStartの`source`。`resume`と`fork`はコンテキストを引き継ぐため含めない。"""


def _compact_recovery_context() -> str:
    return _llm_notice(AFTER_CONTEXT_COMPACTION)


def _subagent_temp_notice(session_temp: pathlib.Path | str, agent_id: object) -> NoticeText:
    """セッションのmanaged-tempの所在と、一時ファイルの置き場所を選ぶ時点で従う行動を対にした通知本文を返す。

    所在だけを示す通知では、一時ファイルを作成する時点で`/tmp`が選ばれ、後始末の削除が権限判定に拒否された。
    置き場所の選択と結び付く語（`/tmp`）と、委譲先へ所在を渡す行動を同じ本文へ置く。
    この規定はエージェント自身が作る一時ファイルに限る。テスト実行の`TMPDIR`をこの領域へ向けた担当が、
    対象プロジェクトの除外設定に一致する祖先のパスでテストを失敗させ、無関係なテストを改変したため、
    テスト・ツールの一時領域は変えないことを同じ本文で示す。
    """
    if not isinstance(agent_id, str) or not agent_id:
        return notice_render.session_temp(path=str(session_temp))

    child = pathlib.Path(session_temp) / f"agent-{urllib.parse.quote(agent_id, safe='')}"
    child.mkdir(exist_ok=True)
    return notice_render.subagent_temp(path=str(child), session_path=str(session_temp))


def _resolve_transcript(session_id: object, transcript_path: object) -> str | None:
    """入力値の実在か同じIDのメイン記録の一意性からClaude記録を解決する。"""
    if not isinstance(transcript_path, str) or not (
        pathlib.PurePosixPath(transcript_path).is_absolute() or pathlib.PureWindowsPath(transcript_path).is_absolute()
    ):
        return None
    try:
        if pathlib.Path(transcript_path).is_file():
            return transcript_path
        if not isinstance(session_id, str) or re.fullmatch(r"[A-Za-z0-9_-]+", session_id) is None:
            return transcript_path
        projects = host_homes.claude_config_dir() / "projects"
        candidates = (
            [path for project in projects.iterdir() if project.is_dir() and (path := project / f"{session_id}.jsonl").is_file()]
            if projects.is_dir()
            else []
        )
        return str(candidates[0]) if len(candidates) == 1 else transcript_path if not candidates else None
    except OSError:
        return None


def _conversation_identity_notice(session_id: object, transcript_path: object) -> NoticeText:
    """Claudeメイン自身の原文を取得する操作へ、入力から解決した所在を束縛する。"""
    arguments = ["atk", "run-script", "session-review-evidence", "--"]
    resolved = _resolve_transcript(session_id, transcript_path)
    if resolved is not None:
        arguments.extend(["--transcript", resolved])
    elif isinstance(session_id, str) and session_id:
        arguments.extend(["--claude-session-id", session_id])
    else:
        return notice_render.claude_conversation_source(command=None)
    return notice_render.claude_conversation_source(command=shlex.join([*arguments, "--user-events"]))


def _existing_session_temp(session_id: object) -> str | None:
    if not isinstance(session_id, str) or not session_id:
        return None
    try:
        path = managed_temp.find_session_temp(session_id)
    except managed_temp.ManagedTempError, OSError:
        return None
    return str(path) if path is not None else None


def _batch_analysis_notice() -> NoticeText | None:
    if not (manifest := os.environ.get(session_review.BATCH_ENV)):
        return None
    path = pathlib.Path(manifest)
    analysis = session_review.batch_analysis_path(path)
    try:
        missing = session_review_analysis.unfinished(path, session_review.BatchWriter(path).load())
    except OSError, ValueError:
        missing = None
    return notice_render.batch_analysis_record(path=str(analysis), missing=missing)


def _compaction_notice(session_id: str, transcript_path: object) -> str:
    purpose = "当初の目的と現行の要求を見失わないよう、"
    scope = "その他の資料は次の操作・判断に該当するときに読んでください。"
    contract = "作業契約"
    if work_contract.exists(session_id):
        contract += f"`{work_contract.record_path(session_id)}`"
        scope = f"{work_contract.RETURN_CRITERION}{scope}"
    resolved = _resolve_transcript(session_id, transcript_path)
    source = ["--claude-session-id", session_id] if resolved is None else ["--transcript", resolved]
    search = shlex.join(["run-script", "session-review-evidence", "--", *source, "--grep", "<正規表現>"])
    exact = (
        "要約には以前の操作の正確な値（コマンド、出力、エラー文、識別子、数値）が残らないため、"
        f"それに依拠する前と見当たらないと答える前に、起動部分へ`{search}`を続けてセッション記録を検索し、原文で確かめてください。"
    )
    if resolved is None:
        arguments = ["run-script", "session-review-evidence", "--", *source, "--user-events"]
        return (
            f"セッションが圧縮された。起動部分へ`{shlex.join(arguments)}`を続けて実行し、"
            f"{purpose}{contract}と取得したユーザー発話の原文を読んでください。{exact}{scope}"
        )
    command = shlex.join(
        ["run-script", "session-review-prepare", "--", "--transcript", resolved, "--conversation-only", "--conversation-digest"]
    )
    return (
        f"セッションが圧縮された。起動部分へ`{command}`を続けて実行し、"
        f"{purpose}{contract}と、出力のconversation_pathが示す要約ファイルを読んでください。"
        "ユーザー発話の返答の印を先に見て、残っている応答とその原文を確かめてください。"
        f"上限超過時はコマンドが示す上限で再実行してください。{exact}{scope}"
    )


def compose_subagent_start() -> str:
    entry = _llm_notice(notice_render.subagent_entry(playbook=str(SUBAGENT_PLAYBOOK_PATH)))
    return f"{entry}\n\n{_llm_notice(plugin_environment.cli_instructions(PLUGIN_ROOT))}"


def _parse_payload(payload_text: str) -> dict[str, Any]:
    try:
        payload = json.loads(payload_text)
    except json.JSONDecodeError as exc:
        raise ValueError(Check.MISTAKE.explain("フック入力JSONの解析に失敗した")) from exc
    if not isinstance(payload, dict):
        raise ValueError(Check.MISTAKE.explain("フック入力はJSON objectである必要がある"))
    return payload


def main(payload_text: str, *, host: str = "claude") -> int:
    begin_delivery()
    payload = _parse_payload(payload_text)
    event_name = payload.get("hook_event_name")
    session_id = payload.get("session_id")

    subject = resolve_hook_agent_id(payload)
    delegated = not is_main_agent_context(payload)
    if event_name == "SessionStart":
        source = payload.get("source")
        if not isinstance(source, str):
            raise ValueError(Check.MISTAKE.explain("sourceは文字列である必要がある"))
        automated = _is_automated_session_start(delegated=delegated)
        session_temp = None
        if isinstance(session_id, str) and session_id:
            with contextlib.suppress(managed_temp.ManagedTempError, OSError):
                session_temp = managed_temp.resolve_session_temp(session_id)
                if (owner := session_activity.host_process()) is not None:
                    atomic_file.atomic_write(session_temp / managed_temp.OWNER_FILE, managed_temp.owner_token(owner.identity))
                if automated:
                    marker = session_temp / managed_temp.AUTOMATED_SESSION_MARKER
                    if not marker.exists():
                        atomic_file.atomic_write(marker, "")
            if automated:
                update_state(session_id, session_state.set_automated_session)
        if source in _CONTEXT_LOSING_SOURCES and isinstance(session_id, str) and session_id:
            forget_subject_notices(session_id, subject)
        launch = (
            work_contract.delegated_launch(session_id)
            if source == "compact"
            and isinstance(session_id, str)
            and not payload.get("agent_id")
            and delegated_session.is_delegated(os.environ)
            else None
        )
        started = time.monotonic()
        own_records = (
            work_contract.own_records(session_id)
            if source == "compact"
            and isinstance(session_id, str)
            and not payload.get("agent_id")
            and delegated_session.is_delegated(os.environ)
            else []
        )
        content = compose_session_start(
            source,
            delegated=delegated,
            host=host,
            launch=launch,
            own_records=own_records,
            # agents_serverが起動したClaude Codeは、圧縮後も残るシステムプロンプトで同じ文を受け取る。  # pyfltr: allow-comment
            cli_in_system_prompt=host == "claude"
            and not payload.get("agent_id")
            and delegated_session.is_delegated(os.environ),
        )
        timing.record(payload, "rules_context", started, "ok", stage="normative-content")
        if (
            not delegated
            and source != "compact"
            and isinstance(session_id, str)
            and session_id
            and (raw := os.environ.get(mcp_environment.SESSION_START_INPUT_ENV))
            and (launch := _launch_input_process_wi(json.loads(raw)))[0]
        ):
            update_state(session_id, session_state.set_process_wi_invoked)
            if host == "claude":
                session_title.observe_skill(session_id, skill_modes.PROCESS_WI, launch[1])
        from agent_toolkit._atk import run_skill_batch_hook  # noqa: PLC0415

        started = time.monotonic()
        review_notice = run_skill_batch_hook.hook_request(payload, host=host) if host in {"claude", "codex"} else None
        timing.record(payload, "rules_context", started, "ok", stage="review-session-request")
        if review_notice is not None:
            content = f"{content}\n\n{_llm_notice(review_notice)}" if content else _llm_notice(review_notice)
        if not delegated and host == "claude" and (synced := claude_code_mode.sync_user_settings()) is not None:
            # pyfltr: allow-comment -- 共有設定は別のホストでも変わり、このホストのユーザー設定へ届かないため起動時にそろえる。
            code_mode_context = _llm_notice(
                notice_render.claude_code_mode_synced(path=str(synced[0]), variable=claude_code_mode.ENV, value=synced[1])
            )
            content = f"{content}\n\n{code_mode_context}" if content else code_mode_context
        if not delegated and host == "claude" and source != "compact":
            identity_context = _llm_notice(_conversation_identity_notice(session_id, payload.get("transcript_path")))
            content = f"{content}\n\n{identity_context}" if content else identity_context
        if isinstance(session_id, str) and session_id:
            if source in {"clear", "compact"}:
                forget_review_receipt_reads(session_id, subject, retain_requirements=source == "compact")
            if source == "compact":
                progress_self_check.reset_notice(session_id, subject)
            if session_temp is not None:
                temp_text = _subagent_temp_notice(session_temp, payload.get("agent_id"))
                temp_context = _llm_notice(temp_text)
                content = f"{content}\n\n{temp_context}" if content else temp_context
            if (
                source == "compact"
                and not delegated
                and subject == MAIN_AGENT_ID
                and (contract_notice := work_contract.notice(session_id))
                # `Claude Code`では、読める契約の所在を`_compaction_notice`が1回で示す。  # pyfltr: allow-comment
                and (host != "claude" or contract_notice[1])
            ):
                context = _llm_notice(contract_notice[0], details=contract_notice[1])
                content = f"{content}\n\n{context}" if content else context
            if source == "compact":
                recovery = _compact_recovery_context()
                if host == "claude" and subject == MAIN_AGENT_ID:
                    started = time.monotonic()
                    compact_text = _compaction_notice(session_id, payload.get("transcript_path"))
                    wait_notice = agents_server_session_advisor.compact_wait_notice(session_id, subject)
                    timing.record(payload, "rules_context", started, "ok", stage="compaction-recovery")
                    notices = "\n".join(part for part in (compact_text, wait_notice) if part)
                    if notices:
                        recovery = _llm_notice(notices)
                if not delegated and subject == MAIN_AGENT_ID and (analysis_notice := _batch_analysis_notice()):
                    recovery = f"{recovery}\n{_llm_notice(analysis_notice)}"
                if not delegated and subject == MAIN_AGENT_ID:
                    answered = progress_self_check.answered_wi_notice(session_id)
                    if answered:
                        recovery = f"{recovery}\n{_llm_notice(answered)}"
                content = f"{content}\n\n{recovery}" if content else recovery
    elif event_name == "SubagentStart":
        content = compose_subagent_start()
        session_temp = _existing_session_temp(payload.get("session_id"))
        if session_temp is not None:
            content = f"{content}\n\n{_llm_notice(_subagent_temp_notice(session_temp, payload.get('agent_id')))}"
    else:
        raise ValueError(Check.MISTAKE.explain("hook_event_nameはSessionStartまたはSubagentStartである必要がある"))

    try:
        repository_notice = repository_protection.start_notice(str(payload.get("cwd", "")))
    except (OSError, ValueError) as error:
        repository_notice = notice_render.startup_repository_failure(error=str(error))
    if repository_notice:
        content = f"{content}\n\n{_llm_notice(repository_notice)}" if content else _llm_notice(repository_notice)
    if content is not None:
        if (
            host == "claude"
            and event_name == "SessionStart"
            and not delegated
            and len(content) > CLAUDE_CODE_OUTPUT_LIMIT
            and (raw := os.environ.get(mcp_environment.SESSION_START_INPUT_ENV))
        ):
            # 可変引数でhook全体がプレビューに置換されると、終了契約も失われる。
            # 大きい実行データだけをセッションのmanaged-tempへ保存し、参照と契約の導線を配送する。
            if not isinstance(session_id, str) or not session_id:
                raise ValueError(Check.MISTAKE.explain("大きい起動入力の保存にはSessionStartのsession_idが必要"))
            path = managed_temp.resolve_session_temp(session_id) / "startup-input.json"
            path.write_text(raw, encoding="utf-8")
            encoded = html.escape(json.dumps(json.loads(raw), ensure_ascii=False))
            content = content.replace(
                "起動入力: " + encoded,
                notice_render.startup_input_reference(escaped_path=html.escape(str(path))),
                1,
            )

        session = session_id if isinstance(session_id, str) else ""
        parts = new_notices(session, subject, "rules_context", [content])
        if policy := provisional.changes(session, subject, payload, "rules_context", start=True):
            parts.append(policy)
        if parts:
            emit_response({"hookSpecificOutput": {"hookEventName": event_name, "additionalContext": "\n\n".join(parts)}})
    return 0
