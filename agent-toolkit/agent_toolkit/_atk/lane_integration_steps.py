from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import tomllib
import typing

from agent_toolkit._atk import lane_deferred, lane_plan_save, outcome, run_command, verification_failures
from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._atk.wi import layout as _wi_entry_layout
from agent_toolkit._atk.wi.constants import WI_STATES
from agent_toolkit._common import atomic_file, delegated_session, wi_layout
from agent_toolkit._common import private_notes as _private_notes
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk.wi import cli as _wi_cli

PREVIOUS_RECORD_ENV = "AGENT_TOOLKIT_PREVIOUS_VERIFICATION_RECORD"

RESUME_WITHOUT_RESTART_REVIEW = (
    "--restart-reviewを付けていれば外し、同じmanifest・--reviewed-headで同じatk lane integrateを再実行する"
    "（Git統合後の再開では--restart-reviewを受け付けない）"
)


def _local_wi(name: str) -> tuple[pathlib.Path, str] | None:
    notes = _private_notes.default_private_notes()
    candidates = [notes / state / name for state in WI_STATES]
    if wi_layout.DATED_NAME.fullmatch(name):
        with contextlib.suppress(ValueError):
            candidates.insert(0, wi_layout.entry_path(notes, name))
    for path in candidates:
        with contextlib.suppress(FileNotFoundError, NotADirectoryError):
            return path, path.read_text(encoding="utf-8")
    return None


def local_wi_text(name: str) -> str:
    found = _local_wi(name)
    return "" if found is None else found[1]


def local_wi_state(name: str) -> str | None:
    found = _local_wi(name)
    if found is None:
        return None
    try:
        return _wi_entry_layout.entry_state_of(*found)
    except ValueError:
        return None


def wi_operation(argv: list[str]) -> str | None:
    return (_wi_arguments(argv) or [None])[0]


def wi_adopt(argv: list[str]) -> bool:
    return wi_operation(argv) == "adopt"


def returns_wi(row: dict[str, typing.Any]) -> bool:
    """manifestの行がWIを処理待ち・保留へ戻すかを返す。  pyfltr: allow-comment"""
    return any((_wi_arguments(argv) or [None])[0] in {"return-to-inbox", "hold"} for argv in row["commands"])


def planned_disposition(row: dict[str, typing.Any]) -> lane_deferred.Disposition | None:
    """この統合の最終化が行の通りに実行された時の、WIの処置の区分を返す。  pyfltr: allow-comment

    差し戻すWIは、統合したcommitを途中成果として記録する（`lane_integration._record_partial_results`）。
    """
    operations = {(_wi_arguments(argv) or [None])[0] for argv in row["commands"]}
    if "adopt" in operations:
        return "adopted"
    if "reject" in operations:
        return "rejected"
    return "partial" if returns_wi(row) else lane_deferred.declared_disposition(row)


def _wi_arguments(argv: list[str]) -> list[str] | None:
    tool = pathlib.Path(argv[0]).name.lower()
    if tool in {"atk", "atk.cmd", "atk.ps1", "atk.exe"}:
        return argv[2:] if argv[1:2] == ["wi"] else None
    if (
        argv[3:4] == ["wi"]
        and argv[:3] in ([argv[0], "-m", "agent_toolkit.atk"], atk_script()[:3])
        and tool.startswith("python")
    ):
        return argv[4:]
    return None


# 最終化で入る値と同じ形の値。参照を含む妥当なargvを統合前の解析で拒否しないために置き換える。  # pyfltr: allow-comment
_REFERENCE_PLACEHOLDERS = {
    "integrated_head_short": "0000000",
    "completed_at": "2000-01-01T00:00:00+09:00",
    "lane_seconds": "0",
}


def check_wi_transitions(rows: object, issues: list[str]) -> None:
    if not isinstance(rows, list):
        return
    for row in rows:
        commands = row.get("commands") if isinstance(row, dict) else None
        if not isinstance(commands, list):
            continue
        for argv in commands:
            if not isinstance(argv, list) or not argv or not all(isinstance(value, str) for value in argv):
                continue
            arguments = _wi_arguments(argv)
            if not arguments or arguments[0] not in {"adopt", "reject"}:
                continue
            if _note_expands_file(arguments[1:]):
                issues.append(
                    f"{row.get('name')}の`atk wi {arguments[0]}`が--noteに{{{{expand-file:…}}}}を渡している。"
                    "展開したファイルのパスがそのままメモになるため、--note-file={{expand-file:<絶対パス>}}へ書き換える"
                )
            resolved = [REFERENCE.sub(_placeholder, value) for value in arguments[1:]]
            if problem := _wi_cli.transition_argument_problem(arguments[0], resolved):
                issues.append(f"{row.get('name')}の`atk wi {arguments[0]}`が引数の誤りで拒否される: {problem}")
            for note in _transition_notes(arguments[1:]):
                if problem := _wi_cli.note_placeholder_problem(note):
                    issues.append(f"{row.get('name')}の`atk wi {arguments[0]}`がメモの内容で拒否される: {problem}")


def _transition_notes(arguments: list[str]) -> list[str]:
    notes: list[str] = []
    for index, value in enumerate(arguments):
        option, separator, raw = value.partition("=")
        if option not in {"--note", "--note-file"}:
            continue
        if not separator:
            raw = arguments[index + 1] if index + 1 < len(arguments) else ""
        if option == "--note":
            notes.append(REFERENCE.sub(_placeholder, raw))
        elif not REFERENCE.search(raw):
            with contextlib.suppress(OSError, UnicodeError):
                notes.append(pathlib.Path(raw).read_text(encoding="utf-8"))
    return notes


def _note_expands_file(arguments: list[str]) -> bool:
    for index, value in enumerate(arguments):
        if value == "--note":
            note = arguments[index + 1] if index + 1 < len(arguments) else ""
        elif value.startswith("--note="):
            note = value.removeprefix("--note=")
        else:
            continue
        if any(reference.startswith("expand-file:") for reference in REFERENCE.findall(note)):
            return True
    return False


def _placeholder(match: re.Match[str]) -> str:
    name, separator, file = match.group(1).partition(":")
    if separator and name == "expand-file":
        return file
    return _REFERENCE_PLACEHOLDERS.get(name, match.group(0))


REFERENCE = re.compile(r"\{\{([^{}]*)\}\}")

VALUE_REFERENCES = frozenset({"integrated_head_short", "completed_at", "lane_seconds"})


def expand(record: dict[str, typing.Any], values: dict[str, str] | None, argv: list[str], *, key: str = "") -> list[str]:
    if values:
        argv = _expand_finalization_values(record, values, argv)
    # 計画保存は証拠と照合するargvを保持し、実行時に現行CLIへ切り替える。  # pyfltr: allow-comment
    if argv and lane_plan_save.arguments(key, argv) is None:
        # Windowsは`atk`を`atk.cmd`へ解決せず、cmd.exeを通すとメモの記号が解釈し直される。  # pyfltr: allow-comment
        if argv[0] == "atk":
            return atk_script(*argv[1:])
        program = pathlib.Path(argv[0])
        if program.is_absolute() and program.parts[-2:] == ("scripts", "atk") and not program.exists():
            return atk_script(*argv[1:])
    return argv


def _expand_finalization_values(record: dict[str, typing.Any], values: dict[str, str], argv: list[str]) -> list[str]:
    def replace(text: str) -> str:
        return REFERENCE.sub(lambda match: values.get(match.group(1), match.group(0)), text)

    def resolve(match: re.Match[str]) -> str:
        name, separator, file = match.group(1).partition(":")
        if not separator or name != "expand-file":
            return replace(match.group(0))
        template = pathlib.Path(file)
        digest = hashlib.sha256(file.encode("utf-8")).hexdigest()[:8]
        expanded = _lane_records.integration_directory(record) / "expanded" / f"{digest}-{template.name}"
        expanded.parent.mkdir(parents=True, exist_ok=True)
        atomic_file.atomic_write(expanded, replace(template.read_text(encoding="utf-8")))
        return str(expanded)

    return [REFERENCE.sub(resolve, value) for value in argv]


class IntegrationStepError(ValueError):
    def __init__(self, message: str, state: dict[str, typing.Any], record_path: str, step: str) -> None:
        super().__init__(message)
        keys = ("phase", "completed", "old_head", "new_head", "target_head", "integrated_head", EMPTY_RANGE_KEY)
        self.result = {key: state[key] for key in keys if key in state}
        result_keys = (
            "record_path",
            "child_exit_code",
            "stdout_path",
            "stderr_path",
            "narrowed_from",
            *_lane_records.RECEIPT_MEASUREMENTS,
        )
        self.result.update(
            record_path=record_path,
            failed_step=step,
            error=message,
            results={
                name: {key: observation[key] for key in result_keys if key in observation}
                for name, observation in state["results"].items()
            },
        )


EMPTY_RANGE_KEY = "verification_empty_range"
_VERIFICATION_KEY = re.compile(r"verification(?:-project)?-[0-9]+")


def empty_range(cwd: pathlib.Path, base: str, candidate: str) -> str | None:
    """統合先が候補の変更を全て含み差分が空なら、その範囲を`<基点>..<候補>`で返す。  pyfltr: allow-comment"""
    trees = {_lane_records.git(cwd, "rev-parse", f"{commit}^{{tree}}") for commit in (base, candidate)}
    return f"{base}..{candidate}" if len(trees) == 1 else None


def verification_summary(state: typing.Mapping[str, typing.Any]) -> list[str]:
    """統合時の検査ごとの終了コードを、統合コマンド自体の終了コードと分けて1行ずつ返す。  pyfltr: allow-comment"""
    lines = []
    if scope := state.get(EMPTY_RANGE_KEY):
        lines.append(f"差分（{scope}）: 対象が空で検査なし。差分によらない検査は各行のrcで示す")
    for key, observed in (state.get("results") or {}).items():
        if _VERIFICATION_KEY.fullmatch(key) is None or not isinstance(observed, dict):
            continue
        code = observed.get("child_exit_code")
        notes = [
            note
            for condition, note in (
                (observed.get("timed_out"), "時間切れ"),
                (observed.get("signal"), f"signal {observed.get('signal')}"),
                (observed.get("reused_from"), f"成功記録を再利用: {observed.get('reused_from')}"),
            )
            if condition
        ]
        detail = f"（{'、'.join(notes)}）" if notes else ""
        lines.append(f"{key}: rc={code if isinstance(code, int) else '不明'}{detail}")
    return lines


def _range_input_files(state: dict[str, typing.Any], step: str) -> tuple[pathlib.Path, ...]:
    if re.fullmatch(r"verification-[0-9]+", step) is None:
        return ()
    return tuple(map(pathlib.Path, state["input"]["manifest"].get("verification_input_files", [])))


def integration_command(
    record: dict[str, typing.Any],
    state: dict[str, typing.Any],
    key: str,
    argv: list[str],
    cwd: pathlib.Path,
    *,
    timeout: float | None,
    shared_slot: bool | None = None,
    narrow_from: str | None = None,
) -> None:
    plan_args = lane_plan_save.arguments(key, argv)
    if key in state["completed"] and plan_args is None:
        return
    recovered, environment, error = lane_plan_save.prepare(record, state, key, argv)
    if error is not None:
        raise IntegrationStepError(error, state, record["record_path"], key)
    if recovered or key in state["completed"]:
        return
    if plan_args is None and _resumes_saved_transition(state, key, argv):
        _finish_saved_transition(record, state, key)
        return
    is_verification = key.startswith("verification-")
    require_slot = is_verification if shared_slot is None else shared_slot
    if is_verification and _lane_records.ci_fix_marker(pathlib.Path(record["record_path"])).exists():
        environment = {**(environment or {}), delegated_session.SLOT_PRIORITY_ENV: "1"}
    if narrow_from is not None and _same_conditions(narrow_from, environment):
        environment = {**(environment or {}), PREVIOUS_RECORD_ENV: narrow_from}
    else:
        narrow_from = None
    observed, code, failure = run_command.execute(
        atk_script(*plan_args) if plan_args is not None else argv,
        cwd,
        timeout,
        verification=require_slot,
        capture_inputs=is_verification and not run_command.is_git_diff_check(argv),
        input_files=_range_input_files(state, key),
        descendant_slot=is_verification and not require_slot and not run_command.is_git_diff_check(argv),
        extra_env=environment,
    )
    result = dict(observed)
    if narrow_from is not None:
        result["narrowed_from"] = narrow_from
    if is_verification and code and (failed := verification_failures.failed_tests(result)):
        result["failed_tests"] = failed
    observed = _lane_records.persist_observed(record, key, result)
    if code == 0 and (transition := _finalization_transition(key, argv)) is not None:
        observed["wi_transition"] = transition
    state.setdefault("results", {})[key] = observed
    if code == 0 and plan_args is None:
        state["completed"].append(key)
    _lane_records.save(pathlib.Path(record["record_path"]), record)
    unstable = ""
    if is_verification and isinstance(observed.get("record_path"), str):
        history = pathlib.Path(observed["record_path"]).parents[1]
        unstable = verification_failures.unstable_note(history, {**result, "record_path": observed["record_path"]})
    if code:
        resume = RESUME_WITHOUT_RESTART_REVIEW if state["phase"] == "git-integrated" else "同じlane integrateで再開する"
        notes = (verification_failures.describe_running(observed.get("running")), unstable)
        detail = "".join(f"。{note}" for note in notes if note)
        message = f"統合の{key}が終了{code}: {failure or observed['record_path']}{detail}。{resume}"
        raise IntegrationStepError(message, state, record["record_path"], key)
    if unstable:
        outcome.report_warning(
            f"統合の{key}: {unstable}", next_action="統合は続くため、示した試験の不安定さを別の作業として直す"
        )
    if plan_args is not None:
        evidence = pathlib.Path(state["plan_saves"][key]["evidence"])
        if error := lane_plan_save.finish(record, state, key, plan_args, evidence, saved_state="local"):
            raise IntegrationStepError(error, state, record["record_path"], key)


_TRANSITION_STATES = {"adopt": "adopted", "reject": "rejected"}


def _finalization_transition(key: str, argv: list[str]) -> dict[str, typing.Any] | None:
    if not key.startswith("wis:"):
        return None
    arguments = _wi_arguments(argv)
    if not arguments or arguments[0] not in _TRANSITION_STATES:
        return None
    values = [REFERENCE.sub(_placeholder, value) for value in arguments[1:]]
    parsed, _ = _wi_cli.transition_arguments(arguments[0], values)
    name = key.removeprefix("wis:").rsplit(":", 1)[0]
    if parsed is None or parsed.all or parsed.filenames not in ([name], [pathlib.Path(name).stem]):
        return None
    return {
        "state": _TRANSITION_STATES[arguments[0]],
        "target_repo": parsed.target_repo,
        "answer_dispositions": getattr(parsed, "answer_dispositions", None),
    }


def _prior_wi_transitions(prior: dict[str, typing.Any], name: str) -> list[dict[str, typing.Any]]:
    prefix = f"wis:{name}:"
    found = [
        result["wi_transition"]
        for key, result in prior.get("results", {}).items()
        if key.startswith(prefix) and "wi_transition" in result
    ]
    for row in prior.get("input", {}).get("manifest", {}).get("wis", []):
        if row["name"] == name:
            for index, argv in enumerate(row["commands"]):
                key = f"{prefix}{index}"
                if key in prior.get("completed", []) and (transition := _finalization_transition(key, argv)) is not None:
                    found.append(transition)
    return found


def prior_finalization(
    record: dict[str, typing.Any],
    prior: dict[str, typing.Any],
    manifest: dict[str, typing.Any],
    *,
    attempted: typing.Container[str] = (),
) -> tuple[dict[str, pathlib.Path], dict[str, dict[str, typing.Any]]]:
    plans: dict[str, pathlib.Path] = {}
    wis: dict[str, dict[str, typing.Any]] = {}
    for row in manifest["plans"]:
        for index, argv in enumerate(row["commands"]):
            key = f"plans:{row['name']}:{index}"
            if key not in attempted and (evidence := lane_plan_save.prior_save(record, prior, key, argv)) is not None:
                plans[key] = evidence
    for row in manifest["wis"]:
        name = row["name"]
        for index, argv in enumerate(row["commands"]):
            key = f"wis:{name}:{index}"
            if key in attempted:
                continue
            transition = _finalization_transition(key, argv)
            if transition is None or (current := local_wi_state(name)) not in _TRANSITION_STATES.values():
                continue
            if (
                current != transition["state"]
                or prior.get("phase") != "finalized"
                or transition not in _prior_wi_transitions(prior, name)
            ):
                raise ValueError(
                    Check.DATA.explain(
                        f"統合の{key}: 現在の状態（{current}）が前回の採否と異なるか、同じレーンが済ませた操作と確認できない。"
                        "採否を確認し、今回処置しないWIはcommands: []とする"
                    )
                )
            wis[key] = transition
    return plans, wis


def finish_prior_plan(
    record: dict[str, typing.Any], state: dict[str, typing.Any], key: str, argv: list[str], evidence: pathlib.Path
) -> None:
    args = lane_plan_save.arguments(key, argv)
    assert args is not None
    if error := lane_plan_save.finish(record, state, key, args, evidence, saved_state="previous"):
        raise IntegrationStepError(error, state, record["record_path"], key)


def _resumes_saved_transition(state: dict[str, typing.Any], key: str, argv: list[str]) -> bool:
    # 前回の実行が非0で止まり、ローカルで既に目的の状態にある採否だけを、この統合が済ませた操作とみなす。  pyfltr: allow-comment
    # 前回の記録がない場合は他の主体の操作と区別できないため、従来どおり実行して失敗させる。  pyfltr: allow-comment
    previous = state.get("results", {}).get(key)
    group, _, rest = key.partition(":")
    if group != "wis" or not isinstance(previous, dict) or previous.get("child_exit_code") == 0:
        return False
    name = rest.rsplit(":", 1)[0]
    for index, value in enumerate(argv[:-1]):
        target = _TRANSITION_STATES.get(argv[index + 1]) if value == "wi" else None
        if target is not None and {name, pathlib.Path(name).stem} & set(argv[index + 2 :]):
            return local_wi_state(name) == target
    return False


def _finish_saved_transition(record: dict[str, typing.Any], state: dict[str, typing.Any], key: str) -> None:
    from agent_toolkit._atk import git_sync_diagnostics  # noqa: PLC0415
    from agent_toolkit._atk.wi import background_sync  # noqa: PLC0415
    from agent_toolkit._atk.wi import sync as wi_sync  # noqa: PLC0415

    notes = _private_notes.default_private_notes()
    try:
        with background_sync.exclusive(notes), wi_sync.repo_lock(notes):
            wi_sync.push_pending_commits(notes)
        background_sync.explicit_sync_finished(notes)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError, git_sync_diagnostics.GitSyncError) as error:
        message = (
            f"統合の{key}: ローカルで済んだWIの状態変更をprivate-notesへ送れなかった: {error}。"
            f"原因を解消し、{RESUME_WITHOUT_RESTART_REVIEW}"
        )
        raise IntegrationStepError(message, state, record["record_path"], key) from error
    state["results"][key] = {
        **state["results"][key],
        "recovered": "前回の実行がローカルに保存した状態変更を完了として扱い、push待ちのcommitを送った",
    }
    state["completed"].append(key)
    _lane_records.save(pathlib.Path(record["record_path"]), record)


def _previous_failure(
    record: dict[str, typing.Any], state: dict[str, typing.Any], key: str, argv: list[str], cwd: pathlib.Path
) -> str | None:
    """同じ段の前の回が同じargvのまま試験の失敗で終わり、そのHEADが今のHEADか、その祖先なら記録を返す。

    前の回は、この統合の再開ならその前の実行、`--restart-review`の後の初回なら前の統合の実行とする。

    時間切れ・シグナル・保存の失敗で終わった実行と、記録やそのHEADを読めない場合は返さない（検証コマンドは全体を実行する）。
    pyfltr: allow-comment
    """
    results = [source.get("results", {}).get(key, {}) for source in (state, record.get("previous_integration", {}))]
    previous = next((path for result in results if (path := result.get("record_path"))), None)
    if not isinstance(previous, str) or not previous:
        return None
    try:
        observed = json.loads(pathlib.Path(previous).read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if (
        not isinstance(observed, dict)
        or observed.get("argv_digest") != run_command.argv_digest(argv)
        or observed.get("child_exit_code") in {None, 0}
        or observed.get("timed_out") is not False
        or observed.get("signal") is not None
        or observed.get("failure") is not None
    ):
        return None
    head = observed.get("git_head")
    current = _lane_records.git(cwd, "rev-parse", "HEAD")
    if not isinstance(head, str):
        return None
    try:
        return previous if _lane_records.is_ancestor(cwd, head, current) else None
    except ValueError:
        return None


def _same_conditions(previous: str, environment: dict[str, str] | None) -> bool:
    """前回の実行条件（Pythonと環境変数）が、受け渡しの環境変数を除いて今回と一致するかを返す。pyfltr: allow-comment"""
    try:
        observed = json.loads(pathlib.Path(previous).read_text(encoding="utf-8")).get("execution_conditions")
    except OSError, ValueError, AttributeError:
        return False
    current = run_command.execution_conditions({**os.environ, **(environment or {})})
    if not isinstance(observed, dict) or not isinstance(observed.get("environment"), dict):
        return False

    def without_handoff(conditions: typing.Mapping[str, typing.Any]) -> dict[str, typing.Any]:
        variables = {name: value for name, value in conditions["environment"].items() if name != PREVIOUS_RECORD_ENV}
        return {**conditions, "environment": variables}

    return without_handoff(observed) == without_handoff(current)


def project_verification(cwd: pathlib.Path, base: str, candidate: str) -> list[tuple[list[str], bool]]:
    commands: dict[tuple[str, ...], tuple[list[str], bool]] = {}
    for commit in dict.fromkeys((base, candidate)):
        if not _lane_records.git(cwd, "ls-tree", commit, "--", "pyproject.toml"):
            continue
        project = tomllib.loads(_lane_records.git(cwd, "show", f"{commit}:pyproject.toml"))
        policy = project.get("tool", {}).get("agent-toolkit", {}).get("lane-integration", {})
        if not isinstance(policy, dict) or set(policy) - {"verification"}:
            raise ValueError(Check.MISTAKE.explain("[tool.agent-toolkit.lane-integration]にはverificationのargvを指定する"))
        if "verification" not in policy:
            continue
        argv = policy["verification"]
        if not isinstance(argv, list) or not argv or not all(isinstance(value, str) and value for value in argv):
            raise ValueError(Check.MISTAKE.explain("lane-integration.verificationは空でない文字列のargv配列で指定する"))
        slot_option = "--verification-manages-slot"
        key = tuple(value for value in argv if value != slot_option)
        commands[key] = ([*argv, base], slot_option not in argv)
    return list(commands.values())


def verify(
    record: dict[str, typing.Any],
    state: dict[str, typing.Any],
    argvs: typing.Sequence[list[str] | tuple[list[str], bool]],
    cwd: pathlib.Path,
    *,
    prefix: str = "verification",
    reuse_records: bool = True,
) -> None:

    for index, invocation in enumerate(argvs):
        argv, shared_slot = invocation if isinstance(invocation, tuple) else (invocation, True)
        git_diff_check = run_command.is_git_diff_check(argv)
        key = f"{prefix}-{index}"
        sources = []
        if reuse_records and not git_diff_check:
            sources.extend(state["input"]["manifest"].get("verification_records", []))
            previous = state.get("results", {}).get(key, {}).get("record_path")
            if previous:
                sources.append(previous)
            # --restart-reviewは統合をやり直すが、照合が一致する前回の成功は同じ検査として使う。  # pyfltr: allow-comment
            restarted = record.get("previous_integration", {}).get("results", {}).get(key, {}).get("record_path")
            if restarted and restarted not in sources:
                sources.append(restarted)
        for source in sources:
            observed = run_command.reusable_success(pathlib.Path(source), argv, cwd, input_files=_range_input_files(state, key))
            if observed is not None:
                state.setdefault("results", {})[key] = _lane_records.persist_observed(
                    record, key, {**observed, "reused_from": source}
                )
                if key not in state["completed"]:
                    state["completed"].append(key)
                _lane_records.save(pathlib.Path(record["record_path"]), record)
                break
        else:
            if sources:
                outcome.report_warning(
                    f"統合の{key}に再利用できる成功記録がないため、必須検査を一度実行します",
                    next_action="この統合で実行する検査の結果を確認してください",
                )
            state["completed"] = [value for value in state["completed"] if value != key]
            integration_command(
                record,
                state,
                key,
                argv,
                cwd,
                timeout=state["input"]["manifest"].get("verification_timeout"),
                shared_slot=shared_slot and not git_diff_check,
                narrow_from=None if reuse_records else _previous_failure(record, state, key, argv, cwd),
            )


def atk_script(*arguments: str) -> list[str]:
    """統合先cwdやPATH上のプラグインへ切り替えず、現在のCLIと同じ実体・依存環境を使う。  pyfltr: allow-comment"""
    root = pathlib.Path(__file__).resolve().parents[2]
    source = (
        f"import sys; sys.path.insert(0, {str(root)!r}); from agent_toolkit import atk; "
        "raise SystemExit(atk.main(sys.argv[1:]))"
    )
    return [sys.executable, "-c", source, *arguments]
