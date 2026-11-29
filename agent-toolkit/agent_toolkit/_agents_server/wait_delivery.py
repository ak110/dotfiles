"""保存済みwait runの配送確定、回復、前景出力を扱う。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import shutil
import sys
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Literal, Protocol

from agent_toolkit._agents_server import result_projection, shared_layout, state, wait_run, wait_summary
from agent_toolkit._atk import managed_temp as _managed_temp
from agent_toolkit._common import private_directory, process_loop_session, session_state
from agent_toolkit._common.json_lines import split_lines
from agent_toolkit._common.next_action import report
from agent_toolkit._common.wi_layout import DATED_NAME

_LOG = logging.getLogger("agent-toolkit.agents-server.wait")
_WriteRecord = Callable[[pathlib.Path, Mapping[str, Any]], None]


class _PrintOutput(Protocol):
    def __call__(self, output: str, stream: str | None, *, run_path: pathlib.Path | None = None) -> list[dict[str, Any]]: ...


_CONSUMED_NEXT_ACTION = (
    "結果は別の`atk agents wait`が受領済みのため、その出力を参照する。後続の結果を待つ場合は`atk agents wait`を再実行する"
)


PRECEDING_WAIT_NEXT_ACTION = (
    "先行するバックグラウンドタスクの保存出力を読み、先行する`atk agents wait`の終了後に再実行する。"
    "保存出力を受け取れず`run_path`が示されている場合は、"
    "`jq -r .output -- <run_path>`でrun記録の`output`を読み、その`agent_message_path`から本文を読む"
)


SAVED_RESULT_NEXT_ACTION = (
    "`agent_message_paths`にある本文ファイルを読んでください。保存runの終了行は`jq -r .output -- <run_path>`で読める。"
    "新しい結果の待機が必要な場合だけ`atk agents wait`を実行してください。"
)


_BODY_DIRECTORY_NAME = "agents-wait"
"""結果本文のファイルを置くディレクトリ名。  pyfltr: allow-comment

会話が分かる場合はセッションのmanaged-tempの直下に固定し、後続の入力へパスで渡す。"""


class BodyFileWriter:
    def __init__(self) -> None:
        self._directory: pathlib.Path | None = None

    def _resolve_directory(self) -> pathlib.Path:
        if self._directory is None:
            session_id = os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID")
            if session_id:
                directory = _managed_temp.resolve_session_temp(session_id) / _BODY_DIRECTORY_NAME
                directory.mkdir(mode=private_directory.MODE, exist_ok=True)
            else:
                directory = _managed_temp.create_managed_temp(_BODY_DIRECTORY_NAME)
            self._directory = directory
        return self._directory

    def write(self, session_id: str, result: Mapping[str, Any]) -> pathlib.Path:
        directory = self._resolve_directory()
        for index in range(1, 10_000):
            path = directory / (f"{session_id}.md" if index == 1 else f"{session_id}-{index}.md")
            try:
                with path.open("x", encoding="utf-8", newline="") as stream:
                    stream.write(str(result["agent_message"]))
            except FileExistsError:
                continue
            return path
        raise OSError(f"結果本文のファイル名を確保できない: {directory / session_id}")


def read_run(path: pathlib.Path) -> wait_run.WaitRun | None:
    try:
        return wait_run.read_run(path)
    except (OSError, UnicodeError, ValueError) as error:
        raise WaitStateReadError(f"待機の回復用記録を読めません: {path}: {error}") from error


class WaitStateReadError(ValueError):
    pass


def saved_wait_recovery(run_path: pathlib.Path | None) -> dict[str, Any]:
    if run_path is None:
        return {"status": "missing"}
    base: dict[str, Any] = {"run_path": str(run_path.resolve())}
    try:
        value = read_run(run_path)
    except WaitStateReadError as error:
        return {**base, "status": "unreadable", "reason": str(error)}
    if value is None:
        return {**base, "status": "missing"}
    if not isinstance(value, (wait_run.ForegroundDeliveredRun, wait_run.ConsumedRun)):
        return {**base, "status": "not-delivered"}
    output = value.output
    if value.stream != "stdout":
        return {**base, "status": "no-results"}
    try:
        rows = [json.loads(line) for line in split_lines(output) if line.strip()]
    except json.JSONDecodeError as exc:
        return {**base, "status": "unreadable", "reason": str(exc)}
    results = [
        row
        for row in rows
        if isinstance(row, dict)
        and row.get("status") in {"completed", "failed", "interrupted"}
        and isinstance(row.get("session_id"), str)
        and shared_layout.valid_session_id(row["session_id"])
        and (isinstance(row.get("agent_message_path"), str) or isinstance(row.get("agent_message"), str))
    ]
    if not results:
        return {**base, "status": "no-results"}
    paths = []
    for row in results:
        path = row.get("agent_message_path")
        if isinstance(path, str) and pathlib.Path(path).is_file():
            paths.append(path)
    return {
        **base,
        "status": "available",
        "session_ids": [row["session_id"] for row in results],
        "agent_message_paths": paths,
    }


def fail(message: str, code: int, *, next_action: str, session_id: str | None = None) -> int:
    _LOG.info("wait_return reason=abnormal code=%d session_id=%s", code, session_id or "none")
    report(message, next_action=next_action)
    return code


def assignment_wis(body: str) -> frozenset[str]:
    """受領の定型欄だけを読む。  pyfltr: allow-comment"""
    fields = iter(line.rstrip() for line in body.strip("\r\n").splitlines())
    line = next(fields, "")
    names: set[str] = set()
    if line == "計画検査完了":
        for plan in fields:
            if not plan:
                continue
            if not plan.startswith("計画ファイル: ") or not next(fields, "").startswith("統合区分: "):
                break
            record = next(fields, "")
            if not record.startswith("AWI: "):
                break
            names.update(name.strip().strip("`") for name in record.removeprefix("AWI: ").strip("`").split(","))
    else:
        prefix = "受領WI: "
        while line.startswith(prefix):
            names.add(line.removeprefix(prefix).strip("`"))
            line = next(fields, "")
    return frozenset(name for name in names if DATED_NAME.fullmatch(name))


def assignment_targets(body: str) -> frozenset[str]:
    line = body.strip("\r\n").split("\n", 1)[0]
    prefix = "受領対象: "
    if not line.startswith(prefix):
        return frozenset()
    try:
        names = json.loads(line.removeprefix(prefix))
    except ValueError:
        return frozenset()
    if not isinstance(names, list) or not all(isinstance(name, str) and name for name in names):
        return frozenset()
    found = frozenset(names)
    return found if len(found) == len(names) else frozenset()


def assignment_notice_body(session_id: str, body: str) -> str:
    start = f'<atk-auto source="agents-notify" kind="delivery" from="delegate:{session_id}">\n'
    end = "</atk-auto>"
    body = body.rstrip()
    return body.removeprefix(start).removesuffix(end) if body.startswith(start) and body.endswith(end) else ""


_RECEIPT_ENTRY_LIMIT = 256


def _assignment_bodies(row: dict[str, Any], session_id: str) -> Iterable[str]:
    if (
        row.get("status") == "completed"
        and isinstance(row.get("agent_message_path"), str)
        and isinstance(body := row.get("agent_message"), str)
    ):
        yield body
    for notice in row.get("notices") or ():
        if isinstance(notice, dict) and isinstance(body := notice.get("body"), str):
            yield assignment_notice_body(session_id, body)


def _progress_recipient(recipient: str) -> bool:
    from agent_toolkit._common import session_registry  # pylint: disable=import-outside-toplevel

    root = process_loop_session.identified_process_loop_session_id(os.environ)
    if root is None:
        return False
    if recipient == root:
        return True
    resolution = session_registry.resolve(recipient)
    info = resolution.resume_info or resolution.handoff_info
    return bool(
        resolution.owner_root_session_id == root
        and info is not None
        and info.launch_info.task_role == "repository-process.subagent.md"
    )


def _remember_progress_receipts(recipient: str | None, run_path: pathlib.Path, rows: list[dict[str, Any]], code: int) -> None:
    if recipient is None or code != 0 or not rows:
        return
    receipts: dict[str, dict[str, set[str]]] = {}
    for row in rows:
        if not isinstance(session_id := row.get("session_id"), str):
            continue
        for body in _assignment_bodies(row, session_id):
            wis, targets = assignment_wis(body), assignment_targets(body)
            if wis or targets:
                scopes = receipts.setdefault(session_id, {"wis": set(), "targets": set()})
                scopes["wis"].update(wis)
                scopes["targets"].update(targets)
    if not receipts or not _progress_recipient(recipient):
        return
    reference = str(run_path)

    def remember(value: dict) -> dict | None:
        tracked = value.get("agents_server_sessions")
        if not isinstance(tracked, dict):
            return None
        changed = False
        for session, scopes in receipts.items():
            record = tracked.get(session)
            if not isinstance(record, dict) or record.get("owner_agent_id") != "main" or record.get("kill_requested"):
                continue
            previous = record.get("progress_receipt")
            previous = previous if isinstance(previous, dict) else {}
            next_receipts = dict(previous)
            for kind, names in scopes.items():
                if not names:
                    continue
                saved = previous.get(kind)
                saved = saved if isinstance(saved, dict) else {}
                selected = {name: value for name, value in saved.items() if name not in names}
                selected.update(dict.fromkeys(sorted(names), reference))
                next_receipts[kind] = dict(list(selected.items())[-_RECEIPT_ENTRY_LIMIT:])
            if next_receipts != previous:
                record["progress_receipt"] = next_receipts
                changed = True
        return value if changed else None

    session_state.update_state(recipient, remember)


def publish(
    run_path: pathlib.Path,
    output: str,
    code: int,
    *,
    write_record: _WriteRecord,
    print_output: _PrintOutput,
    stream: Literal["stdout", "stderr"] = "stdout",
    continuable: bool = False,
    result_turns: dict[str, int] | None = None,
    recipient_session_id: str | None = None,
) -> int:
    output = _public_wait_output(output, stream)
    value = read_run(run_path)
    if not isinstance(value, wait_run.RunningRun):
        raise WaitStateReadError(f"公開する待機runがrunningではありません: {run_path}")
    published = value.publish(_without_bodies(output, stream), code, stream, result_turns=result_turns)
    write_record(run_path, published.model_dump(exclude_unset=True))
    rows = print_output(output, stream, run_path=run_path)
    write_record(run_path, published.deliver(continuable=continuable).model_dump(exclude_unset=True))
    _remember_progress_receipts(recipient_session_id, run_path, rows, code)
    _remove_wait_stash(run_path)
    return code


def _remove_wait_stash(run_path: pathlib.Path) -> None:
    try:
        shutil.rmtree(run_path.with_suffix(""))
    except FileNotFoundError:
        pass
    except OSError as exc:
        _LOG.warning("待機の退避物を回収できませんでした: path=%s error=%s", run_path.with_suffix(""), exc)


def consume(
    run_path: pathlib.Path,
    *,
    write_record: _WriteRecord,
    print_output: _PrintOutput,
    recipient_session_id: str | None = None,
) -> int:
    value = read_run(run_path)
    if value is None:
        return fail(f"先行する待機の結果記録を読めません: {run_path}", 8, next_action=PRECEDING_WAIT_NEXT_ACTION)
    if isinstance(value, (wait_run.ForegroundDeliveredRun, wait_run.ConsumedRun)):
        consumed: dict[str, Any] = {"status": "consumed", "run_id": value.run_id, "next_action": _CONSUMED_NEXT_ACTION}
        recovery = saved_wait_recovery(run_path)
        if recovery["status"] == "available":
            consumed["recovery"] = recovery
            consumed["next_action"] = SAVED_RESULT_NEXT_ACTION
        elif isinstance(value, wait_run.ForegroundDeliveredRun):
            consumed["recovery"] = recovery
            consumed["next_action"] = PRECEDING_WAIT_NEXT_ACTION
        print(json.dumps(consumed, ensure_ascii=False, separators=(",", ":")))
        return 8
    if not isinstance(value, wait_run.PublishedRun):
        return fail(f"先行する待機の終了時の結果が公開されていません: {run_path}", 8, next_action=PRECEDING_WAIT_NEXT_ACTION)
    rows = print_output(_public_wait_output(value.output, value.stream), value.stream, run_path=run_path)
    write_record(run_path, value.consume().model_dump(exclude_unset=True))
    _remember_progress_receipts(recipient_session_id, run_path, rows, value.exit_code)
    _remove_wait_stash(run_path)
    return value.exit_code


def _public_wait_output(output: str, stream: str | None) -> str:
    if stream == "stderr":
        return output
    return "\n".join(
        json.dumps(public_wait_response(json.loads(line)), ensure_ascii=False, separators=(",", ":"))
        for line in split_lines(output)
    )


def _without_bodies(output: str, stream: str) -> str:
    if stream == "stderr":
        return output
    rows = [json.loads(line) for line in split_lines(output) if line.strip()]
    for row in rows:
        if isinstance(row.get("agent_message_path"), str):
            row.pop("agent_message", None)
    return "\n".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in rows)


def _with_body(row: dict[str, Any]) -> dict[str, Any]:
    path = row.get("agent_message_path")
    if "agent_message" in row or not isinstance(path, str):
        return row
    try:
        with pathlib.Path(path).open(encoding="utf-8", newline="") as stream:
            return {**row, "agent_message": stream.read()}
    except OSError, UnicodeError:
        return row


def print_public(
    output: str, stream: str | None, *, agent_environment: Callable[[], bool], run_path: pathlib.Path | None = None
) -> list[dict[str, Any]]:
    """待機結果を前景へ書く。  pyfltr: allow-comment

    エージェント環境では本文を重ねて保存しないよう、要約を標準出力へ直接書く。

        要約は通知・終了の内訳と上限内の本文を示し、本文ファイルを`agent_message_path`で後続へ渡せるようにする。
        それ以外の行（`status: running`など）は通知を除いた1行のJSONとして続ける。
        人の端末では従来どおり本文を含むJSON Linesを書く。
    """
    if stream == "stderr":
        print(output, file=sys.stderr, flush=True)
        return []
    rows = [_with_body(json.loads(line)) for line in split_lines(output) if line.strip()]
    if not agent_environment():
        print("\n".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) for row in rows), flush=True)
        return rows
    others = "".join(
        json.dumps({key: value for key, value in row.items() if key != "notices"}, ensure_ascii=False, separators=(",", ":"))
        + "\n"
        for row in rows
        if row.get("status") not in state.TERMINAL_STATUSES
    )
    notices_reference, warning = wait_summary.prepare_notices_reference(rows, _write_notices, run_path)
    if warning is not None:
        print(warning, file=sys.stderr, flush=True)
    summary = wait_summary.render(rows, reserved_bytes=len(others.encode("utf-8")), notices_reference=notices_reference)
    sys.stdout.write(summary + others)
    sys.stdout.flush()
    return rows


def _write_notices(text: str) -> pathlib.Path:
    try:
        return BodyFileWriter().write("notices", {"agent_message": text})
    except _managed_temp.ManagedTempError as error:
        raise OSError(str(error)) from error


def public_wait_response(payload: Mapping[str, Any]) -> dict[str, Any]:
    """保存済みの待機行も同じ公開項目へ射影する。  pyfltr: allow-comment"""
    response = result_projection.public_result(payload)
    for key in ("seconds_since_activity", "agent_message_path"):
        if key in payload:
            response[key] = payload[key]
    if isinstance(payload.get("api_error"), Mapping):
        response["api_error"] = {
            key: payload["api_error"][key] for key in result_projection.API_ERROR_PUBLIC_KEYS if key in payload["api_error"]
        }
    if payload.get("notices"):
        response["notices"] = [result_projection.public_notice(notice) for notice in payload["notices"]]
    return response
