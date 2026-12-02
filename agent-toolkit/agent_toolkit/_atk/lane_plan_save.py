import hashlib
import json
import pathlib
from typing import Any

from agent_toolkit._atk import lane_records, plans_save_evidence


def _plan_save_source(key: str, argv: list[str]) -> pathlib.Path | None:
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
    return files[0] if len(files) == 1 and files[0].is_absolute() and files[0].name == name else None


def prepare(
    record: dict[str, Any], state: dict[str, Any], key: str, argv: list[str]
) -> tuple[bool, dict[str, str] | None, str | None]:
    source = _plan_save_source(key, argv)
    if source is None:
        return False, None, None
    started = state.setdefault("plan_saves", {})
    folder = lane_records.integration_directory(record) / "plan-saves"
    folder.mkdir(parents=True, exist_ok=True)
    identity = json.dumps([state["input_digest"], key, argv], ensure_ascii=False)
    evidence = folder / f"{hashlib.sha256(identity.encode()).hexdigest()}.json"
    attempt = started.get(key)
    if attempt is not None or key in state.get("results", {}):
        if isinstance(attempt, dict) and attempt.get("argv") == argv:
            evidence = pathlib.Path(attempt["evidence"])
        status, destination = plans_save_evidence.status(evidence, source, finish_cleanup=True)
        if status == "synced":
            state["completed"].append(key)
            state.setdefault("plan_save_checks", {})[key] = {"state": status, "destination": destination}
            lane_records.save(pathlib.Path(record["record_path"]), record)
            return True, None, None
        if status != "absent":
            next_action = {
                "local": "private-notesに同じ計画がローカル保存済みです。atk wi commitで同期してから、同じ統合を再開する",
                "different": "保存した計画または付属記録が異なります。保存先と証拠の内容を比較し、書き直さず差の原因を確認する",
                "unknown": "保存の存否を確定できません。保存先への到達と本体・付属記録の証拠を確認する",
            }[status]
            return False, None, f"統合の{key}: {destination}。{next_action}。証拠: {evidence}"
    started[key] = {"argv": argv, "evidence": str(evidence)}
    lane_records.save(pathlib.Path(record["record_path"]), record)
    return False, {plans_save_evidence.ENV: str(evidence)}, None
