import contextlib
import dataclasses
import json
import os
import pathlib
import re
import sys
import time
import uuid
from collections.abc import Generator
from typing import Literal, cast

from filelock import FileLock, Timeout

from agent_toolkit._atk import agents_exit_session, environment, lane_records, run_skill_state
from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.wi import process_loop_log as _process_loop_log
from agent_toolkit._atk.wi import process_loop_startup as _startup
from agent_toolkit._common import process_loop_migration, process_loop_session
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.delegated_session import current_conversation_session_id, is_delegated


@dataclasses.dataclass(frozen=True)
class ResumeRequest:
    request_id: str
    mode: Literal["id", "auto", "picker"]
    session_id: str | None = None
    migration_home: str | None = None


class ResumeChanged(RuntimeError):
    pass


def _resume_path() -> pathlib.Path:
    return _process_loop_abort_path().with_name("process-wi-resume.json")


@contextlib.contextmanager
def _resume_lock(*, report_wait: bool = False) -> Generator[None]:
    path = _resume_path().with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    # 起動だけを保護し、停止した所有者を無期限に待たない。
    lock = FileLock(path, timeout=90)
    with contextlib.ExitStack() as held:
        if report_wait:
            try:
                held.enter_context(lock.acquire(blocking=False))
            except Timeout:
                with _startup.waiting("再開ロックの取得"):
                    held.enter_context(lock.acquire())
        else:
            held.enter_context(lock)
        yield


def _valid_session_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,199}", value) is not None


def read_resume_request() -> ResumeRequest | None:
    try:
        raw = json.loads(_resume_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (json.JSONDecodeError, UnicodeError) as error:
        raise ValueError(f"再開予約のJSONを読めない: {error}") from error
    fields = {"request_id", "mode", "session_id"}
    if not isinstance(raw, dict) or set(raw) not in (fields, fields | {"migration_home"}):
        raise ValueError("再開予約の形式が不正である")
    token, mode, session_id = raw["request_id"], raw["mode"], raw["session_id"]
    try:
        if not isinstance(token, str) or str(uuid.UUID(token)) != token:
            raise ValueError("UUIDの正規形ではない")
    except ValueError as error:
        raise ValueError("再開予約のトークンが不正である") from error
    if mode not in ("id", "auto", "picker") or (not _valid_session_id(session_id) if mode == "id" else session_id is not None):
        raise ValueError("再開予約の形式またはIDが不正である")
    raw_home = raw.get("migration_home")
    if raw_home is not None and mode != "id":
        raise ValueError("状態ホームの移行を予約するには会話IDを指定する")
    migration_home = process_loop_migration.absolute_home(raw_home) if raw_home is not None else None
    return ResumeRequest(token, cast(Literal["id", "auto", "picker"], mode), session_id, migration_home)


@contextlib.contextmanager
def resume_launch(request_id: str | None) -> Generator[ResumeRequest | None]:
    """事前圧縮から実Popenまでを排他し、中断と新しい予約を優先して成功した起動だけ消費する。  pyfltr: allow-comment"""
    with _resume_lock(report_wait=True):
        if _process_loop_abort_path().exists():
            raise ResumeChanged("中断要求があるため起動を見送った。再開予約と追加指示は保持する")
        request = read_resume_request()
        if (request.request_id if request is not None else None) != request_id:
            raise ResumeChanged("再開予約は取得後に変更された")
        yield request
        if request_id is not None:
            _resume_path().unlink()


def cmd_process_loop_resume(value: str | None, *, migration_home: str | None = None) -> None:
    if value == "auto":
        raise ValueError("auto再開は廃止した。会話IDを指定するか、省略して会話を選ぶ")
    mode: Literal["id", "picker"] = "picker" if value is None else "id"
    if mode == "id" and not _valid_session_id(value):
        raise ValueError("再開IDは英数字で始まる200文字以内の英数字・ハイフン・下線とする")
    if migration_home is not None and mode != "id":
        raise ValueError("状態ホームの移行を予約するには会話IDを指定する")
    destination = process_loop_migration.absolute_home(migration_home) if migration_home is not None else None
    request = ResumeRequest(str(uuid.uuid4()), mode, value if mode == "id" else None, destination)
    with _resume_lock():
        path = _resume_path()
        temporary = path.with_name(f"{path.name}.{request.request_id}.tmp")
        try:
            payload = {key: item for key, item in dataclasses.asdict(request).items() if key != "migration_home" or item}
            temporary.write_text(json.dumps(payload), encoding="utf-8")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    _outcome.report_success("次回の再開を予約した")


def cmd_process_loop_resume_cancel() -> None:
    with _resume_lock():
        _resume_path().unlink(missing_ok=True)
    _outcome.report_success("未消費の再開予約を取り消した")


def cmd_process_loop_rotate(path: pathlib.Path) -> None:
    session_id = process_loop_session.identified_process_loop_session_id(os.environ)
    if (
        session_id is None
        or lane_records.current_session_id() not in (None, session_id)
        or is_delegated(os.environ)
        or os.environ.get(process_loop_session.ONCE_ENV) == "1"
        or agents_exit_session.identify_current_host() is None
    ):
        raise ValueError("交代は常駐の対話統括から予約してください")
    if not path.is_absolute() or not path.is_file():
        raise ValueError("引き継ぎ記録には読み取り可能なファイルの絶対パスを指定してください")
    path = path.resolve(strict=True)
    with path.open(encoding="utf-8") as stream:
        if not stream.read(1):
            raise ValueError("引き継ぎ記録が空です")
    with _resume_lock():
        if _process_loop_abort_path().exists():
            raise ValueError("中断要求があるため交代は予約しません。中断を続けるか、abort-cancelで解除してください")
        process_loop_session.reserve_rotation(session_id, path, os.environ)
    _outcome.report_success("統括の交代を予約した。atk agents-exit-session で終了してください")


# 端末が連続するBELを1回へまとめないよう、鳴動の間に置く待機秒。
_ABORT_BELL_INTERVAL_SEC = 0.1


def _process_loop_abort_path() -> pathlib.Path:
    return _process_loop_log.abort_path()


def cmd_process_loop_abort() -> None:
    with _resume_lock():
        path = _process_loop_abort_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            atomic_write(path, uuid.uuid4().hex)
    _outcome.report_success("process-loopへ中断を要求した")


def cmd_process_loop_abort_cancel() -> None:
    with _resume_lock():
        path = _process_loop_abort_path()
        if not path.exists():
            _outcome.report_success("process-loopへの中断要求は設定されていないため、解除の変更は無い")
            return
        path.unlink(missing_ok=True)
    _outcome.report_success("process-loopへの中断要求を解除した")


def recent_session_diagnostic() -> str:
    try:
        recent = _process_loop_log.recent_session_ids()
    except (OSError, UnicodeError) as error:
        return f"最近の統括の会話IDを読めません: {error}。会話IDは atk serve のセッション一覧で探せます。"
    lines = ["最近の統括の会話ID（終了時刻）:"]
    lines.extend(f"  {identifier}  {stamp}" for identifier, stamp in recent)
    if not recent:
        lines.append("  記録なし")
    lines.append("一覧にない会話IDは atk serve のセッション一覧で探せます。")
    return "\n".join(lines)


def cmd_process_loop_status() -> None:
    from agent_toolkit._atk.wi.process_loop_schedule import inspection_evidence  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    status = "あり" if _process_loop_abort_path().exists() else "なし"
    print(f"process-loopへの中断要求: {status}")
    request = read_resume_request()
    print("再開予約: 未予約" if request is None else f"再開予約: {request.mode} {request.session_id or ''}".rstrip())
    print(recent_session_diagnostic())
    selections, publications = inspection_evidence()
    if selections:
        print("巡回の選定原本: " + json.dumps({key: str(path) for key, path in selections.items()}, ensure_ascii=False))
    if publications:
        print("直近の公開観測: " + json.dumps([dataclasses.asdict(item) for item in publications], ensure_ascii=False))
    instructions = _process_loop_log.read_instructions()
    print(f"保持中の追加指示: {len(instructions)}件")
    for index, instruction in enumerate(instructions, start=1):
        print(f"[{index}] 出所: {instruction.source_label()}\n{instruction.body}")


def cmd_process_loop_instruct(
    body: str, *, from_user: bool = False, sender_action: str | None = None, sender_session: str | None = None
) -> None:
    session = current_conversation_session_id(os.environ)
    run_id = os.environ.get(run_skill_state.RUN_ID_ENV)
    agent = bool(
        session or run_id or sender_action is not None or is_delegated(os.environ) or environment.is_agent_environment()
    )
    if from_user and (agent or sender_session is not None or not environment.is_human_terminal()):
        raise ValueError("--from-userはエージェント環境でない対話端末でだけ指定する")
    if sender_action is not None and not sender_action.strip():
        raise ValueError("--from-agentにスキルまたは処理の名前を指定する")
    if sender_session is not None and (sender_action is None or not _valid_session_id(sender_session)):
        raise ValueError("--sender-sessionは--from-agentと送信元自身の会話IDを指定する")
    if not session and run_id:
        with contextlib.suppress(OSError, ValueError):
            session = run_skill_state.load(run_id).session_id
    if session and sender_session and sender_session != session:
        raise ValueError("--sender-sessionが現在の会話IDと一致しない")
    origin: _process_loop_log.InstructionOrigin = "user" if from_user else "agent" if agent else "unknown"
    appended, summary = _process_loop_log.append_instruction(
        body, origin=origin, session_id=session or sender_session, sender_action=sender_action
    )
    if not appended:
        if summary.startswith("保持中の合計") or summary == "本文が空である":
            next_action = (
                "本文を記入して再実行する"
                if summary == "本文が空である"
                else "`atk wi process-loop instruct-cancel`で保持中の指示を破棄するか、本文を短くして再実行する"
            )
            _outcome.report_failure(f"追加指示を保持しなかった: {summary}", next_action=next_action)
            raise SystemExit(1)
        _outcome.report_success(f"{summary}ため、追加指示の変更は無い")
        return
    _outcome.report_success(f"巡回会話へ渡す追加指示を保持した。{summary}")


def cmd_process_loop_instruct_cancel() -> None:
    count = _process_loop_log.discard_instructions()
    if count == 0:
        _outcome.report_success("保持中の追加指示が無いため、変更は無い")
        return
    _outcome.report_success(f"保持中の追加指示を{count}件破棄した")


def consume_process_loop_abort() -> bool:
    with _resume_lock(report_wait=True):
        abort_path = _process_loop_abort_path()
        if not abort_path.exists():
            return False
        _process_loop_log.append("abort_consumed", path=str(abort_path))
        for bell_index in range(3):
            print("\a", end="", file=sys.stderr, flush=True)
            if bell_index < 2:
                time.sleep(_ABORT_BELL_INTERVAL_SEC)
        abort_path.unlink(missing_ok=True)
        return True
