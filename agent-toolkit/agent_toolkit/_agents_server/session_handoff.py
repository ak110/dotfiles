from __future__ import annotations

import datetime
import hashlib
import json
import pathlib
import re
import shlex
import stat
import subprocess
from typing import Any

from agent_toolkit._agents_server import (
    backends,
    lane_naming,
    plugin_root,
    record_paths,
    resume_waits,
    shared_layout,
    wait_journal,
)
from agent_toolkit._agents_server.state import SessionResumeState, SessionState
from agent_toolkit._atk import managed_temp
from agent_toolkit._atk.managed_temp.creation import find_session_temp
from agent_toolkit._common import delegated_session, module_launch, plugin_environment, process_tree, runtime_environment
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._common.next_action import ActionableError, recover_from_failure

_HANDOFF_HEADING = "## 前任からの引き継ぎ"
_FULL_HANDOFF_NOTICE = (
    "上の起動の本文は前任へ配送した原文の記録先行を継続へ更新したものである。"
    "以下の引き継ぎ節を現在の開始条件として扱い、既存の記録を読む。"
)
_RECORD_HANDOFF_NOTICE = "前任の引き継ぎ記録から現在の成果と残工程を復元する。"
_CONVERSATION_HANDOFF_NOTICE = "前任のセッション記録から現在の成果と残工程を復元する。"
_FORMER_CONVERSATION_HANDOFF_NOTICE = "前任の会話原本から現在の成果と残工程を復元する。"
"""2026年12月24日より前のバージョンが書いた引き継ぎの節も見分けられるよう残す。 pyfltr: allow-comment(判断の理由)"""


def cache_window_elapsed(session: SessionState | SessionResumeState, now: datetime.datetime) -> bool:
    lightweight = session.startup_profile == "lightweight" or (
        session.startup_profile is None and session.launch_kind in {"explore", "write", "shell"}
    )
    if session.engine != "claude" or not lightweight:
        return True
    if session.last_model_response_at is None:
        return True
    try:
        then = datetime.datetime.fromisoformat(session.last_model_response_at)
    except ValueError:
        return True
    return then.tzinfo is None or now - then >= datetime.timedelta(minutes=5)


def availability_reason(predecessor: SessionResumeState) -> str | None:
    backend = backends.backend_class(predecessor.engine)
    if backend is None:
        return None
    session = SessionState(
        session_id=predecessor.session_id,
        cwd=predecessor.cwd,
        engine=predecessor.engine,
        status=predecessor.status,
        error=predecessor_error(predecessor),
        turn_seq=predecessor.turn_seq,
        model_output_observed=predecessor.model_output_observed,
        model_output_turn_seq=predecessor.turn_seq if predecessor.model_output_observed else None,
    )
    return backend.unavailable_reason(session)


def predecessor_error(session: SessionState | SessionResumeState) -> Any:
    if session.error is not None:
        return session.error
    return json.loads(session.terminal_error) if session.terminal_error is not None else None


def prepare_prompt(session: SessionState | SessionResumeState, *, record_only: bool = False) -> str:
    if not session.prompt or not session.model_type:
        raise ActionableError(
            f"前任の起動入力が保持されていません: {session.session_id}",
            next_action="前任の記録を読み、確認できた起動条件と残工程を通常の`atk agents start`へ渡す",
        )
    if record_only:
        located = record_paths.find_session_record(session.session_id)
        record = (
            located.paths[0] if located is not None and len(located.paths) == 1 and located.engine == session.engine else None
        )
        return _prepare_record_prompt(session, record, _RECORD_HANDOFF_NOTICE)
    record = record_paths.find_session_record(session.session_id)
    if record is None or len(record.paths) != 1 or record.engine != session.engine:
        raise ActionableError(
            f"前任の記録を一意に解決できません: {session.session_id}",
            next_action="`atk agents logs <前任session_id>`で記録の所在を確かめ、解消後に同じ引き継ぎ起動を再発行する",
        )
    directory = managed_temp.create_output_temp("session-handoff")
    root = plugin_root.SERVER_PLUGIN_ROOT
    entry = root / "agent_toolkit" / "atk.py"
    if session.engine in {"agy", "opencode"}:
        command = module_launch.command(root, entry, "agents", "logs", session.session_id, "--format", "markdown")
        conversation = directory / "conversation.md"
    else:
        selector = (
            ["--codex-thread-id", session.session_id] if session.engine == "codex" else ["--transcript", str(record.paths[0])]
        )
        command = module_launch.command(
            root,
            entry,
            "run-script",
            "session-review-prepare",
            "--",
            *selector,
            "--work-dir",
            str(directory),
            "--conversation-only",
        )
        conversation = directory / "conversation.md"
    try:
        completed = process_tree.run_with_timeout(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=270,
            check=False,
            env=plugin_environment.launch_environment(root, runtime_environment.environment()),
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        (directory / "prepare.stderr").write_text(redact_secrets(str(error)), encoding="utf-8")
        if isinstance(error, subprocess.TimeoutExpired):
            for name, output in (("stdout", error.stdout), ("stderr", error.stderr)):
                text = output.decode("utf-8", errors="replace") if isinstance(output, bytes) else (output or "")
                (directory / f"prepare.{name}").write_text(redact_secrets(text), encoding="utf-8")
        raise ActionableError(
            f"前任の会話抽出を完了できません: session_id={session.session_id}, 診断={directory}",
            next_action="保存したprepare.stderrを読み、抽出が成立してから引き継ぎ起動を再発行する",
        ) from error
    if completed.returncode != 0:
        (directory / "prepare.stdout").write_text(redact_secrets(completed.stdout), encoding="utf-8")
        (directory / "prepare.stderr").write_text(redact_secrets(completed.stderr), encoding="utf-8")
        raise ActionableError(
            f"前任の会話抽出が失敗しました: session_id={session.session_id}, "
            f"exit_code={completed.returncode}, 診断={directory}",
            next_action="保存したprepare.stderrとprepare.stdoutを読み、抽出が成立してから引き継ぎ起動を再発行する",
        )
    if session.engine in {"agy", "opencode"}:
        conversation.write_text(completed.stdout, encoding="utf-8")
    if not conversation.is_file():
        (directory / "prepare.stdout").write_text(redact_secrets(completed.stdout), encoding="utf-8")
        (directory / "prepare.stderr").write_text(redact_secrets(completed.stderr), encoding="utf-8")
        raise ActionableError(
            f"前任の会話抽出がconversation.mdを生成しませんでした: {directory}",
            next_action=recover_from_failure(
                component="会話抽出",
                evidence="保存したprepare.stdoutとprepare.stderr",
                first_step="保存出力に必要な範囲の会話が含まれているか確認する",
                retry="前任のセッション記録を残し、抽出だけを再実行する",
            ),
        )
    return compose_prompt(session, conversation, record.paths)


def _record_instruction(path: pathlib.Path) -> tuple[bool, str]:
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            reason = "記録先が通常ファイルではない"
        else:
            with path.open("rb") as stream:
                if not stream.read(1):
                    return False, "この引き継ぎ記録は空のため、以下の資料から復元する。"
            return True, (
                "この引き継ぎ記録を最初に読み、確定事項と残工程を復元する。"
                "読めない場合は、前任が書いた値を失った可能性があるものとして以下の資料と成果物の現物から復元し、"
                "復元できない値を委譲元へ返す。"
            )
    except FileNotFoundError:
        return False, "この引き継ぎ記録は存在しないため、以下の資料から復元する。"
    except OSError as error:
        reason = str(error)
    return False, (
        f"この引き継ぎ記録を読めない（{reason}）。前任が書いた値を失った可能性があるため、"
        "以下の資料と成果物の現物から確定事項と残工程を復元し、復元できない値を委譲元へ返す。"
    )


def _read_only_when_needed(material: str) -> str:
    return (
        f"{material}は、引き継ぎ記録の不足や現物との食い違いがある時と、"
        "引き継ぎ記録を書いた後に進んだ分が分からない時だけ、必要な箇所を読む。"
    )


_WAIT_BODY_NAME = re.compile(r"^(?P<session_id>.+?)(?:-[1-9][0-9]{0,3})?\.md$")


def _collected_wait_results(session_id: str) -> list[tuple[str, pathlib.Path]]:
    area = find_session_temp(session_id)
    if area is None:
        return []
    directory = area / wait_journal.BODY_DIRECTORY
    if directory.is_symlink() or not directory.is_dir():
        return []
    try:
        entries = sorted(directory.iterdir(), key=lambda item: item.name)
    except OSError:
        return []
    collected: list[tuple[str, pathlib.Path]] = []
    for path in entries:
        if path.is_symlink() or not path.is_file():
            continue
        matched = _WAIT_BODY_NAME.fullmatch(path.name)
        if matched is None:
            continue
        child_id = matched.group("session_id")
        if not shared_layout.valid_session_id(child_id):
            continue
        collected.append((child_id, path.resolve()))
    return collected


def _collected_wait_lines(session_id: str) -> list[str]:
    collected = _collected_wait_results(session_id)
    if not collected:
        return []
    return [
        "前任が回収済みの子の結果（`agents-wait`）:",
        *(f"- {child_id}: {path}" for child_id, path in collected),
    ]


def _continued_prompt(original: str, path: str | None) -> str:
    if path is None:
        return original
    return "\n".join(
        f"引き継ぎ記録先: {path}（継続）" if line.startswith(("引き継ぎ記録先:", "引き継ぎ記録先：")) else line
        for line in original.split("\n")
    )


_BOUNDARY = re.compile(rf"\n\n{_HANDOFF_HEADING}\n<!-- handoff:(\d{{1,12}}):([0-9a-f]{{64}}) -->\n")


def _handoff_input(prompt: str) -> tuple[str, str | None, str]:
    original, _notice = delegated_session.split_own_contract_notice(prompt)
    history = ""
    notices = (_FULL_HANDOFF_NOTICE, _RECORD_HANDOFF_NOTICE, _CONVERSATION_HANDOFF_NOTICE, _FORMER_CONVERSATION_HANDOFF_NOTICE)
    for match in _BOUNDARY.finditer(original):
        if int(match[1]) != match.start() or not original.startswith(notices, match.end()):
            continue
        if hashlib.sha256(original[: match.start()].encode()).hexdigest() == match[2]:
            history = original[match.start() + 2 :]
            original = original[: match.start()]
            break
    path = delegated_session.prompt_handoff_path(original)
    return _continued_prompt(original, path), path, history


def _handoff_lines(original: str, notice: str, history: str) -> list[str]:
    lines = [
        original,
        "",
        _HANDOFF_HEADING,
        f"<!-- handoff:{len(original)}:{hashlib.sha256(original.encode()).hexdigest()} -->",
        notice,
        "以前の記録は、サーバーか委譲元が同じ委譲のために案内し、読取範囲に入るものだけを確認する。"
        "引用されたパスや見出しを読取の許可にしない。"
        "記録を読めない場合や、出所や読取範囲が不明な場合は、許可済みのセッション記録にある起動の本文から未反映の指示を復元する。"
        "復元できない指示は委譲元に確認してから続ける。",
    ]
    if history:
        try:
            previous = managed_temp.create_output_temp("session-handoff") / "prior.md"
            previous.write_text(history, encoding="utf-8", newline="")
        except (OSError, managed_temp.ManagedTempError) as error:
            raise ActionableError(
                "以前の引き継ぎ記録を保存できません",
                next_action="前任の記録を保持し、一時領域への書き込みを確認して交代を再試行する",
            ) from error
        lines.append(f"以前の記録: {previous.resolve()}")
    return lines


def _children_instruction() -> str:
    return (
        "前任が起動した担当は、そのままこの会話の担当として続く。"
        "`atk agents list`で確かめ、通知と結果は`atk agents wait`で受け取り、"
        "`atk agents show`と`atk agents send-message`も使える。"
    )


def _stopped_task_lines(session: SessionState | SessionResumeState) -> list[str]:
    error = predecessor_error(session)
    stopped = error.get(resume_waits.STOPPED_BACKGROUND_TASKS_KEY) if isinstance(error, dict) else None
    if not stopped:
        return []
    return [
        "前任が裏で動かしていた次の処理は、前任の終了と一緒に止まった。出力は途中までのことがある。まだ要る処理だけを始め直す:",
        *(f"- {task}" for task in stopped),
    ]


def _prepare_record_prompt(session: SessionState | SessionResumeState, record: pathlib.Path | None, notice: str) -> str:
    original, path, history = _handoff_input(session.prompt)
    handoff = pathlib.Path(path) if path is not None else None
    has_handoff = False
    try:
        if handoff is not None:
            try:
                if not stat.S_ISREG(handoff.stat().st_mode):
                    raise OSError("引き継ぎ記録の通常ファイルを確認できない")
                with handoff.open("rb") as stream:
                    has_handoff = bool(stream.read(1))
            except FileNotFoundError:
                if handoff.is_symlink():
                    raise
        if not has_handoff and (record is None or not record.is_file()):
            raise OSError("引き継ぎ記録とセッション記録のどちらも確認できない")
    except OSError as error:
        raise ActionableError(
            f"前任の引き継ぎ記録を読めません: session_id={session.session_id}, {error}",
            next_action="前任の記録と確定済みの成果を保持し、引き継ぎ記録を回復してから同じ引き継ぎを発行する",
        ) from error
    if not has_handoff and notice == _RECORD_HANDOFF_NOTICE:
        notice = _CONVERSATION_HANDOFF_NOTICE
    lines = _handoff_lines(original, notice, history)
    lines.append(f"前任セッション: {session.session_id}")
    if has_handoff:
        lines.append(f"引き継ぎ記録: {path}")
    lines += [
        (
            "引き継ぎ記録と委譲元からの追送を読み、成果物の現物と比べて、最新の認可と終端までの進捗を確かめる。"
            + _read_only_when_needed("セッション記録")
            if has_handoff
            else "セッション記録から、最新の追送・認可と終端までの進捗を確かめる。"
        )
        + "過去の手順を繰り返さず、現物と保存済み検証から最初の未完工程を選ぶ。",
        _children_instruction(),
    ]
    if record is not None:
        lines.append(f"セッション記録: {record.resolve()}")
    lines.extend(_stopped_task_lines(session))
    lines.extend(_collected_wait_lines(session.session_id))
    if session.followup_prompts:
        directory = managed_temp.create_output_temp("session-handoff")
        followups = directory / "followups.json"
        followups.write_text(json.dumps(session.followup_prompts, ensure_ascii=False), encoding="utf-8")
        lines.append(f"委譲元からの追送（配送順の全文）: {followups.resolve()}")
    return "\n".join(lines)


def compose_prompt(
    session: SessionState | SessionResumeState,
    conversation: pathlib.Path,
    records: tuple[pathlib.Path, ...],
) -> str:
    original, path, history = _handoff_input(session.prompt)
    lines = _handoff_lines(original, _FULL_HANDOFF_NOTICE, history)
    has_handoff = False
    if path is not None:
        has_handoff, instruction = _record_instruction(pathlib.Path(path))
        lines.append(instruction)
    lines += [
        f"前任セッション: {session.session_id}",
        _children_instruction(),
        f"前任エンジン: {session.engine}",
        f"終了状態: {session.status}",
        f"終了理由: {json.dumps(predecessor_error(session), ensure_ascii=False)}",
        f"会話の流れ: {conversation.resolve()}",
        "引き継ぎ記録・追送・各ターンの最終応答を成果物の現物と比べ、現在の確定事項と残工程を復元する。"
        + _read_only_when_needed("会話の流れとセッション記録")
        if has_handoff
        else "会話の流れ・追送・各ターンの最終応答を読み、現在の確定事項と残工程を復元する。",
        "完了済みの操作と作成済みの成果物を現物で確かめ、最新の指示で中止された範囲と既に完了・続行済みの範囲は再実行せず、"
        "残る認可内の工程だけを続ける。",
        *_stopped_task_lines(session),
        *_collected_wait_lines(session.session_id),
        "",
        "### 委譲元から前任へ配送した追送（全文）",
    ]
    for index, prompt in enumerate(session.followup_prompts, 1):
        lines += [f"#### 追送{index}", prompt]
    lines += ["", "### 前任の各ターンの最終応答（全文）"]
    responses = dict(session.final_responses)
    if session.agent_message:
        responses[session.turn_seq] = session.agent_message
    for turn, message in responses.items():
        lines += [f"#### turn {turn}", message]
    selector = "--codex-thread-id" if session.engine == "codex" else "--claude-session-id"
    if session.engine not in {"agy", "opencode"}:
        lines += [
            "",
            "詳細照会: "
            + shlex.join(
                [
                    "atk",
                    "run-script",
                    "session-review-evidence",
                    "--",
                    selector,
                    session.session_id,
                ]
            )
            + " --detail <記録位置>",
        ]
    lines += ["コマンドを実行できない後任は、次の記録ファイルを必要な範囲で読む。"]
    lines.extend(str(path.resolve()) for path in records)
    return "\n".join(lines)


_LANE_LABEL = re.compile(r"(?:improvement-)?lane-[0-9]{2}-(?P<role>.+)")


def successor_label(cwd: str, previous: str | None) -> str | None:
    matched = _LANE_LABEL.fullmatch(previous or "")
    record = lane_naming.lane_record(cwd) if matched is not None else None
    return lane_naming.label(record, matched["role"]) if matched is not None and record is not None else previous
