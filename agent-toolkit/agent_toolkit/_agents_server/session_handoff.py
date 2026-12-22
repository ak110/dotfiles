from __future__ import annotations

import datetime
import hashlib
import json
import pathlib
import re
import shlex
import stat
import subprocess
import sys
from typing import Any

from agent_toolkit._agents_server import (
    backends,
    lane_naming,
    plugin_root,
    record_paths,
    shared_layout,
    wait_body_observation,
)
from agent_toolkit._agents_server.state import SessionResumeState, SessionState
from agent_toolkit._atk import managed_temp
from agent_toolkit._atk.managed_temp.creation import find_session_temp
from agent_toolkit._common import agents_db, delegated_session, plugin_environment, process_tree, runtime_environment
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._common.next_action import ActionableError, recover_from_failure

_HANDOFF_HEADING = "## 前任からの引き継ぎ"
_FULL_HANDOFF_NOTICE = (
    "上の起動本文は前任へ配送した原文の記録先行を継続へ更新したものである。"
    "以下の引き継ぎ節を現在の開始条件として扱い、既存の記録を読む。"
)
_RECORD_HANDOFF_NOTICE = "前任の引き継ぎ記録から現在の成果と残工程を復元する。"
_CONVERSATION_HANDOFF_NOTICE = "前任の会話原本から現在の成果と残工程を復元する。"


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
    """候補除外と同じbackendの判定で、前任の終了時の結果の可用性失敗を判定する。

    turnの番号と出力の観測も前任のものを渡し、稼働途中の失敗を起動前の失敗と取り違えない。
    backendの判定は稼働中のsessionの型を受けるため、前任の状態をその型へ移す。  pyfltr: allow-comment
    """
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
    """会話の流れを生成し、追送と各turnの最終応答全文を元の起動本文へ加える。

    会話が分かる場合はセッションのmanaged-tempの子へ保存し、既存managed-tempと同じ保持期間で掃引される。
    成功時はconversation.mdだけを残し、抽出失敗時だけ両出力の診断を保存して後任を起動せず、記録の回復を案内する。
    """
    if not session.prompt or not session.model_type:
        raise ActionableError(
            f"前任の起動入力が保持されていません: {session.session_id}",
            next_action="前任の記録を読み、確認できた起動条件と残工程を通常の`start`へ渡す",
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
    entry = plugin_root.SERVER_PLUGIN_ROOT / "agent_toolkit" / "atk.py"
    if session.engine in {"agy", "opencode"}:
        command = [sys.executable, str(entry), "agents", "logs", session.session_id, "--format", "markdown"]
        conversation = directory / "conversation.md"
    else:
        selector = (
            ["--codex-thread-id", session.session_id] if session.engine == "codex" else ["--transcript", str(record.paths[0])]
        )
        command = [
            sys.executable,
            str(entry),
            "run-script",
            "session-review-prepare",
            "--",
            *selector,
            "--work-dir",
            str(directory),
            "--conversation-only",
        ]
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
            env=plugin_environment.direct_environment(plugin_root.SERVER_PLUGIN_ROOT, runtime_environment.environment()),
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
        # 診断は失敗時だけ保存する。成功時の両出力は会話の流れの生成に使い終え、後任へ渡すのはconversation.mdだけである。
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
                retry="原本を保持し、抽出だけを再実行する",
            ),
        )
    return compose_prompt(session, conversation, record.paths)


def _record_instruction(path: pathlib.Path) -> str:
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            reason = "記録先が通常ファイルではない"
        else:
            with path.open("rb"):
                pass
            return (
                "この引き継ぎ記録を最初に読み、確定事項と残工程を復元する。"
                "読めない場合は、前任が書いた値を失った可能性があるものとして以下の資料と成果物の現物から復元し、"
                "復元できない値を委譲元へ返す。"
            )
    except FileNotFoundError:
        return "この引き継ぎ記録は存在しないため、以下の資料から復元する。"
    except OSError as error:
        reason = str(error)
    return (
        f"この引き継ぎ記録を読めない（{reason}）。前任が書いた値を失った可能性があるため、"
        "以下の資料と成果物の現物から確定事項と残工程を復元し、復元できない値を委譲元へ返す。"
    )


_WAIT_BODY_NAME = re.compile(r"^(?P<session_id>.+?)(?:-[1-9][0-9]{0,3})?\.md$")


def _collected_wait_results(session_id: str) -> list[tuple[str, pathlib.Path]]:
    """前任が`atk agents wait`で回収した子の結果本文ファイルを列挙する。  pyfltr: allow-comment"""
    area = find_session_temp(session_id)
    if area is None:
        return []
    directory = area / wait_body_observation.BODY_DIRECTORY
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
    notices = (_FULL_HANDOFF_NOTICE, _RECORD_HANDOFF_NOTICE, _CONVERSATION_HANDOFF_NOTICE)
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
        "記録を読めない場合や、出所や読取範囲が不明な場合は、許可済みの会話原本の起動本文から未反映の指示を復元する。"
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
    if runtime_environment.environment().get(agents_db.AGENT_ENV):
        return (
            "前任が起動した担当は、そのままこの会話の担当として続く。"
            "`atk agents list`で確かめ、通知と結果は`atk agents wait`で受け取り、`show`と`send_message`も使える。"
        )
    return (
        "同じ管理サービスで引き継いだ直属の子の通知と終了結果は、この起動が委譲元へ返った後にMCPの`collect_handoff`で回収する。"
        "初回はcollection_seq=1を控え、応答が欠けたら同じ番号、通知・結果を受け取って次に進む時は次の番号を使う。"
        "回収結果のsession_idに限り`show`と`send_message`を使える。"
        "後任自身が起動した子には通常どおり`atk agents wait`を使う。"
    )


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
            raise OSError("引き継ぎ記録と会話原本のどちらも確認できない")
    except OSError as error:
        raise ActionableError(
            f"前任の引き継ぎ記録を読めません: session_id={session.session_id}, {error}",
            next_action="前任の記録と確定済みの成果を保持し、引き継ぎ記録を回復してから同じ引き継ぎを発行する",
        ) from error
    if not has_handoff and notice == _RECORD_HANDOFF_NOTICE:
        notice = _CONVERSATION_HANDOFF_NOTICE
    lines = _handoff_lines(original, notice, history)
    lines.append(f"前任session: {session.session_id}")
    if has_handoff:
        lines.append(f"引き継ぎ記録: {path}")
    lines += [
        "会話の原本と利用できる引き継ぎ記録から、最新の追送・認可と終端までの進捗を確かめる。"
        "過去の手順を繰り返さず、現物と保存済み検証から最初の未完工程を選ぶ。",
        _children_instruction(),
    ]
    if record is not None:
        lines.append(f"会話の原本: {record.resolve()}")
    lines.extend(_collected_wait_lines(session.session_id))
    if session.followup_prompts:
        # Codexの原本に未反映の配送済み追送も後任へ渡す。pyfltr: allow-comment
        directory = managed_temp.create_output_temp("session-handoff")
        followups = directory / "followups.json"
        followups.write_text(json.dumps(session.followup_prompts, ensure_ascii=False), encoding="utf-8")
        lines.append(f"委譲元からの追送（配送順の原本）: {followups.resolve()}")
    return "\n".join(lines)


def compose_prompt(
    session: SessionState | SessionResumeState,
    conversation: pathlib.Path,
    records: tuple[pathlib.Path, ...],
) -> str:
    original, path, history = _handoff_input(session.prompt)
    lines = _handoff_lines(original, _FULL_HANDOFF_NOTICE, history)
    if path is not None:
        lines += [_record_instruction(pathlib.Path(path))]
    lines += [
        f"前任session: {session.session_id}",
        _children_instruction(),
        f"前任engine: {session.engine}",
        f"終了状態: {session.status}",
        f"終了理由: {json.dumps(predecessor_error(session), ensure_ascii=False)}",
        f"会話の流れ: {conversation.resolve()}",
        "会話の流れ・追送・各turnの最終応答を読み、引き継ぎ記録を読めた場合はその記述とも比べ、現在の確定事項と残工程を復元する。",
        "完了済みの操作と作成済みの成果物を現物で確かめ、最新の指示で中止された範囲と既に完了・続行済みの範囲は再実行せず、"
        "残る認可内の工程だけを続ける。",
        *_collected_wait_lines(session.session_id),
        "",
        "### 委譲元から前任へ配送した追送（全文）",
    ]
    for index, prompt in enumerate(session.followup_prompts, 1):
        lines += [f"#### 追送{index}", prompt]
    lines += ["", "### 前任の各turnの最終応答（全文）"]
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


_LANE_LABEL = re.compile(r"lane-[0-9]{2}-(?P<role>.+)")


def successor_label(cwd: str, previous: str | None) -> str | None:
    matched = _LANE_LABEL.fullmatch(previous or "")
    record = lane_naming.lane_record(cwd) if matched is not None else None
    return lane_naming.label(record, matched["role"]) if matched is not None and record is not None else previous
