from __future__ import annotations

import contextlib
import json
import os
import pathlib
import re
import subprocess
import tomllib
import typing

from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._atk import outcome, run_command, verification_failures
from agent_toolkit._atk.wi import layout as _wi_entry_layout
from agent_toolkit._atk.wi.constants import WI_STATES
from agent_toolkit._common import delegated_session, wi_layout
from agent_toolkit._common import private_notes as _private_notes
from agent_toolkit._common.rejection import Check

PREVIOUS_RECORD_ENV = "AGENT_TOOLKIT_PREVIOUS_VERIFICATION_RECORD"

RESUME_WITHOUT_RESTART_REVIEW = (
    "--restart-reviewを付けていれば外し、同じ--reviewed-headで同じatk lane integrateを再実行する"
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
            )
            if condition
        ]
        detail = f"（{'、'.join(notes)}）" if notes else ""
        lines.append(f"{key}: rc={code if isinstance(code, int) else '不明'}{detail}")
    return lines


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
    if key in state["completed"]:
        return
    if _already_in_state(key, argv):
        _finish_saved_transition(record, state, key)
        return
    is_verification = key.startswith("verification-")
    require_slot = is_verification if shared_slot is None else shared_slot
    environment: dict[str, str] | None = None
    if is_verification and _lane_records.ci_fix_marker(pathlib.Path(record["record_path"])).exists():
        environment = {delegated_session.SLOT_PRIORITY_ENV: "1"}
    if narrow_from is not None and _same_conditions(narrow_from, environment):
        environment = {**(environment or {}), PREVIOUS_RECORD_ENV: narrow_from}
    else:
        narrow_from = None
    observed, code, failure = run_command.execute(
        argv,
        cwd,
        timeout,
        verification=require_slot,
        capture_inputs=is_verification and not run_command.is_git_diff_check(argv),
        descendant_slot=is_verification and not require_slot and not run_command.is_git_diff_check(argv),
        extra_env=environment,
    )
    result = dict(observed)
    if narrow_from is not None:
        result["narrowed_from"] = narrow_from
    if is_verification and code and (failed := verification_failures.failed_tests(result)):
        result["failed_tests"] = failed
    observed = _lane_records.persist_observed(record, key, result)
    state.setdefault("results", {})[key] = observed
    if code == 0:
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


_TRANSITION_STATES = {"adopt": "adopted", "reject": "rejected", "return-to-inbox": "inbox", "hold": "hold"}


def _already_in_state(key: str, argv: list[str]) -> bool:
    """WIが既に目的の状態にあり、状態を変える操作を実行しなくてよいかを返す。

    前の実行がローカルへの保存の後に止まったか、統合の途中で別に処置を終えた場合に当たる。  pyfltr: allow-comment
    """
    group, _, rest = key.partition(":")
    if group != "wis":
        return False
    target = next((_TRANSITION_STATES.get(argv[index + 1]) for index, value in enumerate(argv[:-1]) if value == "wi"), None)
    return target is not None and local_wi_state(rest.rsplit(":", 1)[0]) == target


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
    results = state.setdefault("results", {})
    results[key] = {
        **results.get(key, {}),
        "recovered": "WIが既に目的の状態にあるため、状態の変更を完了として扱い、push待ちのcommitを送った",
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
    argvs: typing.Sequence[tuple[list[str], bool]],
    cwd: pathlib.Path,
    *,
    prefix: str,
) -> None:
    for index, (argv, shared_slot) in enumerate(argvs):
        key = f"{prefix}-{index}"
        state["completed"] = [value for value in state["completed"] if value != key]
        integration_command(
            record,
            state,
            key,
            argv,
            cwd,
            timeout=None,
            shared_slot=shared_slot and not run_command.is_git_diff_check(argv),
            narrow_from=_previous_failure(record, state, key, argv, cwd),
        )
