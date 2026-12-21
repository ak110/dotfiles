import contextlib
import hashlib
import json
import pathlib
from typing import Any, Literal, NotRequired, TypedDict

from agent_toolkit._atk import lane_plan_selection, lane_records, plans_save_evidence
from agent_toolkit._common import next_action, private_notes
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import plans_commit


class CommandResult(TypedDict, total=False):
    child_exit_code: int | None
    wrapper_exit_code: int
    record_path: str
    stderr_path: str


class PreviousRejection(TypedDict):
    argv: list[str]
    result: CommandResult | None


class PlanSaveAttempt(TypedDict):
    argv: list[str]
    evidence: str
    source: NotRequired[str]
    previous_rejection: NotRequired[PreviousRejection]


type SavedState = Literal["local", "synced", "previous"]


class PlanSaveCheck(TypedDict):
    state: SavedState
    destination: str
    retargeted: bool
    evidence: NotRequired[str]


def commit_arguments(key: str, argv: list[str]) -> list[str] | None:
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
    return args if input_file(args) is not None else None


def input_file(args: list[str]) -> str | None:
    positional: list[str] = []
    literal = False
    for value in args[2:]:
        if not literal and value == "--":
            literal = True
        elif literal or not value.startswith("-"):
            positional.append(value)
        elif value != "--skip-push":
            return None
    return positional[0] if len(positional) == 1 else None


def arguments(key: str, argv: list[str]) -> list[str] | None:
    args = commit_arguments(key, argv)
    if args is None:
        return None
    path = pathlib.Path(input_file(args) or "")
    try:
        path = path.expanduser()
    except RuntimeError:
        return None
    return args if path.suffix == ".md" else None


def _source(args: list[str], attempt: PlanSaveAttempt | None = None) -> pathlib.Path:
    path = pathlib.Path(input_file(args) or "").expanduser()
    if path.is_absolute():
        return path
    if attempt and isinstance(saved := attempt.get("source"), str) and pathlib.Path(saved).name == path.name:
        return pathlib.Path(saved)
    return plans_commit.source_for_relative_commit(private_notes.default_private_notes(), path.as_posix())


def path_problem(value: str) -> next_action.ActionableError | None:
    try:
        plans_commit.validate_commit_path(private_notes.default_private_notes(), value)
    except next_action.ActionableError as error:
        return error
    return None


def _missing(path: pathlib.Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


def _rejected_before_save(attempt: PlanSaveAttempt, result: CommandResult | None, key: str) -> bool:
    # 古い保存CLIには未着手の結果コードがないため、実行証跡と保存前のパス診断を組にして照合する。  # pyfltr: allow-comment
    if not result or result.get("child_exit_code") != 1 or result.get("wrapper_exit_code") != 1:
        return False
    old_args = commit_arguments(key, attempt["argv"])
    value = input_file(old_args) if old_args is not None else None
    if value is None or (problem := path_problem(value)) is None:
        return False
    evidence = attempt["evidence"]
    if not _missing(pathlib.Path(evidence)):
        return False
    try:
        physical = json.loads(pathlib.Path(result["record_path"]).read_text(encoding="utf-8"))
        environment = physical["execution_conditions"]["environment"]
        stderr = pathlib.Path(result["stderr_path"]).read_text(encoding="utf-8")
        diagnostic = [f"失敗: 操作を拒否した: {problem.reason}", next_action.next_action_line(problem.next_action)]
        receipt = lane_records.command_receipt(physical)
        added = {name for name in lane_records.RECEIPT_MEASUREMENTS if name not in result}
        return (
            {name: value for name, value in receipt.items() if name not in added} == result
            and physical["timed_out"] is False
            and physical["signal"] is None
            and environment.get(plans_save_evidence.ENV) == hashlib.sha256(evidence.encode("utf-8")).hexdigest()
            and stderr.splitlines() == diagnostic
        )
    except OSError, ValueError, KeyError, TypeError, AttributeError:
        return False


def _save_error(key: str, status: plans_save_evidence.SaveState, diagnostic: str, evidence: pathlib.Path) -> str:
    next_action = {
        "local": "private-notesに同じ計画がローカル保存済みです。atk wi commitで同期してから、同じ統合を再開する",
        "different": (
            "計画または付属記録に差があるため、書き換えずに保存先のファイルを、"
            "残っていれば作業側のファイルも保存時の証拠と照合する"
        ),
    }.get(status, "保存の存否を確定できません。または回収できません。保存先・選定原本・証拠を確認し、同じ統合を再開する")
    return f"統合の{key}: {diagnostic}。{next_action}。証拠: {evidence}"


def _evidence_from_command(record: dict[str, Any], result: CommandResult) -> tuple[pathlib.Path | None, bool]:
    """旧い統合結果が持つ子の実行記録から、証拠パスのハッシュを照合する。  pyfltr: allow-comment"""
    run = result.get("record_path")
    if not isinstance(run, str):
        return None, True
    try:
        observed = json.loads(pathlib.Path(run).read_text(encoding="utf-8"))
        variables = observed["execution_conditions"]["environment"]
        digest = variables.get(plans_save_evidence.ENV)
    except OSError, ValueError, KeyError, TypeError, AttributeError:
        return None, True
    if digest is None:
        return None, False
    folder = lane_records.integration_directory(record) / "plan-saves"
    return next(
        (
            path
            for path in folder.glob("*.json")
            if not path.is_symlink() and hashlib.sha256(str(path).encode("utf-8")).hexdigest() == digest
        ),
        None,
    ), True


def prior_save(record: dict[str, Any], prior: dict[str, Any], key: str, argv: list[str]) -> pathlib.Path | None:
    args = arguments(key, argv)
    if prior.get("phase") != "finalized" or args is None:
        return None
    prefix = key.rsplit(":", 1)[0] + ":"
    checks: dict[str, PlanSaveCheck] = prior.get("plan_save_checks", {})
    previous = next((name for name in checks if name.startswith(prefix) and checks[name].get("retargeted")), None)
    if previous is not None:
        proof = checks[previous].get("evidence") or prior.get("plan_saves", {}).get(previous, {}).get("evidence")
        evidence, possible_save = pathlib.Path(proof) if proof else None, True
    else:
        evidence, possible_save = None, False
        results: dict[str, CommandResult] = prior.get("results", {})
        for name, result in results.items():
            if name.startswith(prefix) and result.get("child_exit_code") == result.get("wrapper_exit_code") == 0:
                candidate, saved = _evidence_from_command(record, result)
                if saved:
                    evidence, possible_save = candidate, True
    if not possible_save:
        return None
    if evidence is None:
        raise ValueError(
            Check.DATA.explain(
                f"統合の{key}: 前回の計画保存の存否を確定できません（証拠なし）。"
                "内容を確かめ、保存済みの場合はcommands: []とsaved: <保存先の絶対パス>を指定する"
            )
        )
    source = _source(args)
    if not pathlib.Path(input_file(args) or "").expanduser().is_absolute() and not source.exists():
        source = _source(args, prior.get("plan_saves", {}).get(previous))
    status, diagnostic = plans_save_evidence.status(evidence, source, local_only=True, check_cleanup=True)
    if status != "local":
        raise ValueError(_save_error(key, status, diagnostic, evidence))
    return evidence


def finish(
    record: dict[str, Any],
    state: dict[str, Any],
    key: str,
    args: list[str],
    evidence: pathlib.Path,
    *,
    saved_state: SavedState,
) -> str | None:
    try:
        source = _source(args, state.get("plan_saves", {}).get(key))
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
    checks: dict[str, PlanSaveCheck] = state.setdefault("plan_save_checks", {})
    checks[key] = {
        "state": saved_state,
        "destination": diagnostic,
        "retargeted": True,
        "evidence": str(evidence),
    }
    if key not in state["completed"]:
        state["completed"].append(key)
    lane_records.save(pathlib.Path(record["record_path"]), record)
    return None


def prepare(
    record: dict[str, Any], state: dict[str, Any], key: str, argv: list[str]
) -> tuple[bool, dict[str, str] | None, str | None]:
    args = arguments(key, argv)
    if args is None:
        attempt = state.get("plan_saves", {}).get(key)
        if (
            attempt
            and attempt.get("argv") != argv
            and key not in state["completed"]
            and commit_arguments(key, argv) is not None
        ):
            return (
                False,
                None,
                f"統合の{key}: 旧argvの保存試行と補完後の作業ファイルを照合できない。"
                "保存先と証拠を確認し、保存する作業ファイルは絶対パスか作業先直下のファイル名で指定する",
            )
        return False, None, None
    started: dict[str, PlanSaveAttempt] = state.setdefault("plan_saves", {})
    folder = lane_records.integration_directory(record) / "plan-saves"
    folder.mkdir(parents=True, exist_ok=True)
    identity = json.dumps([state["input_digest"], key, argv], ensure_ascii=False)
    evidence = folder / f"{hashlib.sha256(identity.encode()).hexdigest()}.json"
    attempt = started.get(key)
    recorded: CommandResult | None = state.get("results", {}).get(key)
    previous: PreviousRejection | None = None
    if isinstance(attempt, dict) and attempt.get("argv") != argv and key not in state["completed"]:
        if not _rejected_before_save(attempt, recorded, key):
            return (
                False,
                None,
                _save_error(
                    key,
                    "unknown",
                    "旧argvでの保存の存否を確定できないため、別名で保存しない",
                    pathlib.Path(attempt["evidence"]),
                ),
            )
        previous = {"argv": attempt["argv"], "result": recorded}
        attempt, recorded = None, None
    try:
        source = _source(args, attempt)
    except next_action.ActionableError as error:
        return False, None, f"統合の{key}: {error.message}"
    if attempt is not None or recorded is not None:
        if isinstance(attempt, dict) and attempt.get("argv") == argv:
            evidence = pathlib.Path(attempt["evidence"])
        completed = key in state["completed"]
        if completed and (state.get("plan_save_checks", {}).get(key, {}).get("retargeted") or not evidence.is_file()):
            return True, None, None
        if completed or (recorded and recorded.get("child_exit_code") == recorded.get("wrapper_exit_code") == 0):
            return True, None, finish(record, state, key, args, evidence, saved_state="local")
        if not evidence.exists() and recorded and recorded.get("child_exit_code"):
            code = recorded["child_exit_code"]
            log = recorded.get("stderr_path") or recorded.get("record_path")
            return (
                False,
                None,
                (
                    f"統合の{key}: 前回の保存コマンドが終了{code}で止まり、保存証拠がない（診断: {log}）。"
                    "保存の存否を確定できません。保存済みの場合はcommands: []とsaved: <保存先の絶対パス>を指定し、"
                    "Git統合後なら--amend-finalizationで再開する"
                ),
            )
        status, destination = plans_save_evidence.status(evidence, source)
        if status == "synced":
            return True, None, finish(record, state, key, args, evidence, saved_state=status)
        if status != "absent":
            return False, None, _save_error(key, status, destination, evidence)
    current: PlanSaveAttempt = {**(attempt or {}), "argv": argv, "evidence": str(evidence)}
    if not pathlib.Path(input_file(args) or "").expanduser().is_absolute():
        current["source"] = str(source)
    if previous is not None:
        current["previous_rejection"] = previous
        state["results"].pop(key)
    started[key] = current
    lane_records.save(pathlib.Path(record["record_path"]), record)
    return False, {plans_save_evidence.ENV: str(evidence), plans_save_evidence.DEFER_CLEANUP_ENV: "1"}, None
