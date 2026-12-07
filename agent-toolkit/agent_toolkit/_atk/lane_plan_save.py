import contextlib
import hashlib
import json
import pathlib
from typing import Any

from agent_toolkit._atk import lane_plan_selection, lane_records, plans_save_evidence


def arguments(key: str, argv: list[str]) -> list[str] | None:
    if not key.startswith("plans:") or len(argv) < 4:
        return None
    tool = pathlib.Path(argv[0]).name.lower()
    if tool in {"atk", "atk.cmd", "atk.ps1", "atk.exe"}:
        args = argv[1:]
    elif tool.startswith("python") and argv[1:3] == ["-m", "agent_toolkit.atk"]:
        args = argv[3:]
    else:
        return None
    if len(args) < 3 or args[0] not in {"wi-processing-lists", "plans"} or args[1] != "commit":
        return None
    files = [pathlib.Path(value) for value in args[2:] if value != "--skip-push"]
    name = key.removeprefix("plans:").rsplit(":", 1)[0]
    return args if len(files) == 1 and files[0].is_absolute() and files[0].name == name else None


def _source(args: list[str]) -> pathlib.Path:
    return pathlib.Path(next(value for value in args[2:] if value != "--skip-push"))


def _save_error(key: str, status: str, diagnostic: str, evidence: pathlib.Path) -> str:
    next_action = {
        "local": "private-notesに同じ計画がローカル保存済みです。atk wi commitで同期してから、同じ統合を再開する",
        "different": "保存した計画または付属記録が異なります。保存先と証拠の内容を比較し、書き直さず差の原因を確認する",
    }.get(status, "保存の存否を確定できません。または回収できません。保存先・選定原本・証拠を確認し、同じ統合を再開する")
    return f"統合の{key}: {diagnostic}。{next_action}。証拠: {evidence}"


def finish(
    record: dict[str, Any],
    state: dict[str, Any],
    key: str,
    args: list[str],
    evidence: pathlib.Path,
    *,
    saved_state: str,
) -> str | None:
    source = _source(args)
    try:
        selection_file = record.get("selection_file")
        with (
            contextlib.nullcontext(None)
            if selection_file is None
            else lane_plan_selection.locked_retarget(pathlib.Path(selection_file), source)
        ) as retarget:
            status, diagnostic = plans_save_evidence.status(
                evidence, source, finish_cleanup=True, local_only=True, before_cleanup=retarget
            )
    except OSError as error:
        return _save_error(key, "unknown", str(error), evidence)
    if status != "local":
        return _save_error(key, status, diagnostic, evidence)
    state.setdefault("plan_save_checks", {})[key] = {"state": saved_state, "destination": diagnostic, "retargeted": True}
    if key not in state["completed"]:
        state["completed"].append(key)
    lane_records.save(pathlib.Path(record["record_path"]), record)
    return None


def prepare(
    record: dict[str, Any], state: dict[str, Any], key: str, argv: list[str]
) -> tuple[bool, dict[str, str] | None, str | None]:
    args = arguments(key, argv)
    if args is None:
        return False, None, None
    source = _source(args)
    started = state.setdefault("plan_saves", {})
    folder = lane_records.integration_directory(record) / "plan-saves"
    folder.mkdir(parents=True, exist_ok=True)
    identity = json.dumps([state["input_digest"], key, argv], ensure_ascii=False)
    evidence = folder / f"{hashlib.sha256(identity.encode()).hexdigest()}.json"
    attempt = started.get(key)
    recorded = state.get("results", {}).get(key)
    if attempt is not None or recorded is not None:
        if isinstance(attempt, dict) and attempt.get("argv") == argv:
            evidence = pathlib.Path(attempt["evidence"])
        completed = key in state["completed"]
        if completed and (state.get("plan_save_checks", {}).get(key, {}).get("retargeted") or not evidence.is_file()):
            return True, None, None
        if completed or (recorded and recorded.get("child_exit_code") == recorded.get("wrapper_exit_code") == 0):
            return True, None, finish(record, state, key, args, evidence, saved_state="local")
        status, destination = plans_save_evidence.status(evidence, source)
        if status == "synced":
            return True, None, finish(record, state, key, args, evidence, saved_state=status)
        if status != "absent":
            return False, None, _save_error(key, status, destination, evidence)
    started[key] = {"argv": argv, "evidence": str(evidence)}
    lane_records.save(pathlib.Path(record["record_path"]), record)
    return False, {plans_save_evidence.ENV: str(evidence), plans_save_evidence.DEFER_CLEANUP_ENV: "1"}, None
