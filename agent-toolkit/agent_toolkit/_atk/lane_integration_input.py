from __future__ import annotations

import argparse
import contextlib
import datetime
import hashlib
import json
import math
import pathlib
import re
import subprocess
import sys
import time
import tomllib
import typing

from agent_toolkit._atk import lane_plan_save, outcome, run_command
from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._atk.wi import arguments as _wi_arguments
from agent_toolkit._atk.wi import layout as _wi_entry_layout
from agent_toolkit._atk.wi.constants import WI_STATE_HOLD, WI_STATE_INBOX, WI_STATES
from agent_toolkit._common import atomic_file, wi_layout
from agent_toolkit._common import private_notes as _private_notes
from agent_toolkit._plan import structure as _plan_structure

RESUME_WITHOUT_RESTART_REVIEW = (
    "--restart-reviewを付けていれば外し、同じmanifest・--reviewed-headで同じatk lane integrateを再実行する"
    "（Git統合後の再開では--restart-reviewを受け付けない）"
)


def manifest_snapshot(manifest: dict[str, typing.Any]) -> dict[str, typing.Any]:
    if "verification" not in manifest:
        return manifest
    return {
        **manifest,
        "verification": [
            run_command.argv_digest(argv) if isinstance(argv, list) else argv for argv in manifest["verification"]
        ],
    }


def _input_argvs(raw: object, label: str, issues: list[str]) -> list[list[str]]:
    if not isinstance(raw, list):
        issues.append(f"{label}はargvの配列で指定する")
        return []
    commands = []
    for index, argv in enumerate(raw, start=1):
        if not isinstance(argv, list) or not argv or not all(isinstance(value, str) for value in argv):
            issues.append(f"{label}[{index}]は空でない文字列のargv配列で指定する")
        else:
            commands.append(argv)
    return commands


def _input_rows(manifest: dict[str, typing.Any], name: str, issues: list[str]) -> tuple[set[str] | None, list[list[str]]]:
    rows = manifest.get(name)
    if not isinstance(rows, list):
        issues.append(f"manifestの{name}は順序付き配列で指定する")
        return None, []
    names: set[str] = set()
    names_complete = True
    commands = []
    for index, row in enumerate(rows, start=1):
        label = f"{name}[{index}]"
        if not isinstance(row, dict):
            issues.append(f"{label}はnameとcommandsを持つobjectで指定する")
            names_complete = False
            continue
        row_name = row.get("name")
        if not isinstance(row_name, str):
            issues.append(f"{label}.nameは文字列で指定する")
            names_complete = False
        elif row_name in names:
            issues.append(f"{name}の名前が重複している: {row_name}")
        else:
            names.add(row_name)
        if unknown := set(row) - {"name", "commands", "saved", "no_merge"}:
            issues.append(f"{label}の未対応の欄: {', '.join(sorted(unknown))}")
        if "no_merge" in row and not isinstance(row["no_merge"], bool):
            issues.append(f"{label}.no_mergeは真偽値で指定する")
        argvs = row.get("commands")
        commands.extend(_input_argvs(argvs, f"{label}.commands", issues))
        if name == "plans" and argvs == [] and isinstance(row_name, str):
            saved = row.get("saved")
            path = pathlib.Path(saved) if isinstance(saved, str) else None
            if path is None or not path.is_absolute() or not path.is_file() or path.name != row_name:
                issues.append(f"保存済み計画の所在をsavedへ絶対パスで指定する: {row_name}")
    return (names if names_complete else None), commands


def _check_finalization_references(commands: list[list[str]], *, has_started_at: bool, issues: list[str]) -> None:
    references = dict.fromkeys(reference for argv in commands for value in argv for reference in REFERENCE.findall(value))
    for reference in references:
        name, separator, file = reference.partition(":")
        if separator and name == "expand-file":
            template = pathlib.Path(file)
            if not template.is_absolute() or not template.is_file():
                issues.append(f"展開するテンプレートは実在する絶対パスで指定する: {file}")
        elif separator or reference not in VALUE_REFERENCES:
            issues.append(
                f"最終化argvの参照が不明: {{{{{reference}}}}}。受理する参照は"
                "{{integrated_head_short}}・{{completed_at}}・{{lane_seconds}}・{{expand-file:<絶対パス>}}"
            )
    if references and not has_started_at:
        issues.append(
            "最終化argvが確定値を参照する場合は所有登録にlane_started_atが必要。委譲元が登録と同じ"
            "`--lane`・`--selection-file`・統合先を指定して`atk lane create`を再実行し、"
            "値が記録されたことを確かめてからmanifestに時刻を記さずに統合を再開する"
        )


def integration_input(
    args: argparse.Namespace,
    record: dict[str, typing.Any],
    *,
    reviewed: str,
    target: pathlib.Path,
    requires_verification: bool = False,
) -> dict[str, typing.Any]:
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("manifestはplansとwisを持つobjectで指定する")
    issues: list[str] = []
    unknown = set(manifest) - {
        "plans",
        "wis",
        "verification",
        "verification_records",
        "verification_input_files",
        "verification_timeout",
        "wi_revisions",
        "lane_started_at",
        "processed_wis",
    }
    if unknown:
        issues.append(f"manifestの未対応の欄: {', '.join(sorted(unknown))}")
    revisions = manifest.get("wi_revisions", {})
    if not isinstance(revisions, dict) or any(
        not wi_layout.DATED_NAME.fullmatch(name)
        or not isinstance(revision, str)
        or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision)
        for name, revision in revisions.items()
    ):
        issues.append("wi_revisionsにはWIファイル名と本文のリビジョン（同期済みGitの完全OID）の対応を指定する")
    verification_timeout = manifest.get("verification_timeout")
    if verification_timeout is not None and (
        isinstance(verification_timeout, bool)
        or not isinstance(verification_timeout, int | float)
        or verification_timeout <= 0
        or verification_timeout > sys.float_info.max
        or not math.isfinite(verification_timeout)
    ):
        issues.append("verification_timeoutは正の有限秒数かnullで指定する")
    for key, label in (
        ("verification_records", "保存済み実行記録JSON"),
        ("verification_input_files", "範囲検証が読むファイル"),
    ):
        values = manifest.get(key, [])
        if not isinstance(values, list) or any(
            not isinstance(path, str) or not pathlib.Path(path).is_absolute() for path in values
        ):
            issues.append(f"{key}は{label}の絶対パスの配列で指定する")
    verification = manifest.get("verification", [])
    _input_argvs(verification, "verification", issues)
    if requires_verification and verification == []:
        issues.append("merge後の検証argvがmanifestに無い: verificationへ指定する")

    _, plans = _input_rows(manifest, "plans", issues)
    names, wis = _input_rows(manifest, "wis", issues)
    _check_expect_revision(manifest.get("wis"), issues)
    if "processed_wis" in manifest:
        processed = manifest["processed_wis"]
        if (
            not isinstance(processed, list)
            or not all(isinstance(wi, str) and (names is None or wi in names) for wi in processed)
            or len(processed) != len(set(processed))
        ):
            issues.append("processed_wisはmanifestのwisに含まれるWI名だけを重複なしの配列で指定する")
    if "lane_started_at" in manifest:
        try:
            started = lane_started_at(manifest["lane_started_at"])
            check_lane_started_before_now(started)
            if "lane_started_at" in record and started != lane_started_at(record["lane_started_at"]):
                issues.append(
                    f"lane_started_atが所有登録の最初のレーン開始時刻と異なる: {record['lane_started_at']}。"
                    "manifestのlane_started_atを省いて同じlane integrateを再実行すると所有登録の値を使う"
                )
        except ValueError as exc:
            issues.append(str(exc))
    if "lane_started_at" in record and "lane_started_at" not in manifest:
        try:
            check_lane_started_before_now(lane_started_at(record["lane_started_at"]))
        except ValueError as exc:
            issues.append(str(exc))
    _check_finalization_references(
        [*plans, *wis], has_started_at="lane_started_at" in record or "lane_started_at" in manifest, issues=issues
    )
    if names is not None:
        expected = set(_lane_records.allocation(record)["lane_wis"])
        if not issues:
            manifest = _restore_finalization_wis(args, record, manifest, names, expected, reviewed=reviewed, target=target)
            names = {row["name"] for row in manifest["wis"]}
        if names != expected:
            resuming = (record.get("integration") or {}).get("phase") in _SAVED_INPUT_PHASES
            if not resuming or (not issues and not _continues_frozen_wis(args, record, manifest, names, expected)):
                issues.append(_wi_set_mismatch(record, names, expected))
        if not issues and (record.get("integration") or {}).get("phase") != "git-integrated":
            _check_unprocessed_wis(manifest, issues)
    if issues:
        raise ValueError("manifestの入力が不正:\n- " + "\n- ".join(issues) + "\n全て直して同じatk lane integrateを再実行する")
    return manifest


def _wi_set_mismatch(record: dict[str, typing.Any], names: set[str], expected: set[str]) -> str:
    selection_file = record.get("selection_file")
    if selection_file is not None and pathlib.Path(selection_file).is_file():
        source = f"選定原本{selection_file}のレーン{record['lane']}"
    elif selection_file is not None:
        source = f"選定原本{selection_file}が読めないため登録の割当のWI（wis）"
    else:
        source = "登録の割当のWI（wis）"
    parts = [f"manifestのWI集合が選定の今回のレーン集合と一致しない（照らした集合: {source}）"]
    if missing := sorted(expected - names):
        parts.append(
            f"足りないWI: {', '.join(missing)}。今回処理しないWIもcommands: []でwisへ並べ、"
            "今回処置したWIだけをprocessed_wisに入れる"
        )
    if extra := sorted(names - expected):
        parts.append(f"余分なWI: {', '.join(extra)}。選定のレーンに無いWIはwisから外す")
    return "。".join(parts)


def _check_unprocessed_wis(manifest: dict[str, typing.Any], issues: list[str]) -> None:
    # 処理中のWIは採否の延期と処理の継続を区別できないため、保留・未着手だけを未処置と判定する。  pyfltr: allow-comment
    idle = {row["name"] for row in manifest["wis"] if not row["commands"]}
    found = [
        f"{name}（{state}）"
        for name in processed_wis(manifest)
        if name in idle and (state := local_wi_state(name)) in {WI_STATE_HOLD, WI_STATE_INBOX}
    ]
    if not found:
        return
    if "processed_wis" in manifest:
        issues.append(
            f"processed_wisに処置していない保留・未着手のWIがある: {', '.join(found)}。"
            "それらのWIはwisにcommands: []のまま残し、processed_wisから外す"
        )
    else:
        issues.append(
            "processed_wisを省略するとwisの全件を処置済みとして選定へ記録するが、"
            f"処置していない保留・未着手のWIがある: {', '.join(found)}。"
            "processed_wisに今回処置したWIだけを明示し、それらのWIを含めない"
        )


def local_wi_state(name: str) -> str | None:
    notes = _private_notes.default_private_notes()
    candidates = [notes / state / name for state in WI_STATES]
    if wi_layout.DATED_NAME.fullmatch(name):
        with contextlib.suppress(ValueError):
            candidates.insert(0, wi_layout.entry_path(notes, name))
    for path in candidates:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError, NotADirectoryError:
            continue
        try:
            return _wi_entry_layout.entry_state_of(path, text)
        except ValueError:
            return None
    return None


def _restore_finalization_wis(
    args: argparse.Namespace,
    record: dict[str, typing.Any],
    manifest: dict[str, typing.Any],
    names: set[str],
    expected: set[str],
    *,
    reviewed: str,
    target: pathlib.Path,
) -> dict[str, typing.Any]:
    integration = record.get("integration") or {}
    if integration.get("phase") not in {"git-integrated", "finalized"}:
        return manifest
    identity = integration["input"]
    if (
        identity["reviewed_head"] != reviewed
        or identity["target"] != str(target)
        or identity["branch"] != args.target_branch
        or identity["no_merge"] != args.no_merge
    ):
        return manifest
    old = identity["manifest"]
    old_rows = {row["name"]: row for row in old["wis"]}
    new_rows = {row["name"]: row for row in manifest["wis"]}
    processed = set(processed_wis(old))
    if set(processed_wis(manifest)) != processed:
        return manifest
    retained = finalization_wis(old)
    if any(new_rows.get(name) != old_rows[name] for name in retained):
        return manifest
    added = names - old_rows.keys()
    if not added <= expected or any(new_rows[name]["commands"] for name in names - retained):
        return manifest
    restored = {**manifest, "wis": old["wis"]}
    if "processed_wis" in old:
        restored["processed_wis"] = old["processed_wis"]
    else:
        restored.pop("processed_wis", None)
    return restored


def _continues_frozen_wis(
    args: argparse.Namespace,
    record: dict[str, typing.Any],
    manifest: dict[str, typing.Any],
    names: set[str],
    expected: set[str],
) -> bool:
    integration = record.get("integration") or {}
    phase = integration.get("phase")
    if phase not in _SAVED_INPUT_PHASES:
        return False
    # Git統合前の--restart-reviewは新しい統合を始めるため、受理済みの入力を使わない。  pyfltr: allow-comment
    if phase in {"prepared", "merging", "verified"} and args.restart_review:
        return False
    identity = integration["input"]
    if phase == "finalized" and (
        _lane_records.allocation(record)["integrated"]
        or manifest_snapshot(manifest) != manifest_snapshot(identity["manifest"])
        or not identity["reviewed_head"].startswith(args.reviewed_head.lower())
        or args.no_merge != identity["no_merge"]
    ):
        return False
    frozen = identity["manifest"]["wis"]
    affected = finalization_wis(identity["manifest"])
    return {row["name"] for row in frozen} == names and affected <= expected


_SAVED_INPUT_PHASES = frozenset({"prepared", "merging", "verified", "git-integrated", "finalized"})


def finalization_wis(manifest: dict[str, typing.Any]) -> set[str]:
    return set(processed_wis(manifest)) | {row["name"] for row in manifest["wis"] if row["commands"]}


def implementation_adoptions(manifest: dict[str, typing.Any]) -> set[str]:
    finalized = finalization_wis(manifest)
    return {
        row["name"]
        for row in manifest["wis"]
        if row["name"] in finalized and not row.get("no_merge") and any(_wi_adopt(argv) for argv in row["commands"])
    }


def _wi_adopt(argv: list[str]) -> bool:
    parsed = _wi_transition_arguments(argv)
    return parsed is not None and parsed[0] == "adopt"


def _wi_transition_arguments(argv: list[str]) -> tuple[str, list[str]] | None:
    """argvが`atk wi adopt`・`atk wi reject`の起動なら、操作名と以降の引数を返す。  pyfltr: allow-comment"""
    tool = pathlib.Path(argv[0]).name.lower()
    if tool in {"atk", "atk.cmd", "atk.ps1", "atk.exe"}:
        rest = argv[1:]
    elif tool.startswith("python") and argv[:3] in ([argv[0], "-m", "agent_toolkit.atk"], atk_script()[:3]):
        rest = argv[3:]
    else:
        return None
    if rest[:1] != ["wi"] or rest[1:2] not in (["adopt"], ["reject"]):
        return None
    return rest[1], rest[2:]


def _check_expect_revision(rows: object, issues: list[str]) -> None:
    """採否のargvが`--expect-revision`と併用できない指定を含まないかを、採否と同じ判定で確かめる。  pyfltr: allow-comment

    Gitを変えた後の最終化で初めて拒否され、統合が途中で止まるのを防ぐ。
    """
    if not isinstance(rows, list):
        return
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("commands"), list):
            continue
        for argv in row["commands"]:
            if not isinstance(argv, list) or not argv or not all(isinstance(value, str) for value in argv):
                continue
            parsed = _wi_transition_arguments(argv)
            if parsed is None:
                continue
            action, options = parsed
            if not any(value == "--expect-revision" or value.startswith("--expect-revision=") for value in options):
                continue
            problem = _wi_arguments.expect_revision_problem(
                all_entries="--all" in options, skip_push="--skip-push" in options, filename_count=1
            )
            if problem:
                issues.append(
                    f"wisの{row.get('name')}の`atk wi {action}`: {problem}。"
                    "--skip-push（と--all）を外して同期させるか、--expect-revisionを外す"
                )


def check_finalization_ownership(record: dict[str, typing.Any], manifest: dict[str, typing.Any]) -> None:
    expected = set(_lane_records.allocation(record)["lane_wis"])
    if missing := finalization_wis(manifest) - expected:
        raise ValueError(f"今回最終化するWIが選定のレーンに属さない: {sorted(missing)}")


REFERENCE = re.compile(r"\{\{([^{}]*)\}\}")

VALUE_REFERENCES = frozenset({"integrated_head_short", "completed_at", "lane_seconds"})


def integration_started_at(record: dict[str, typing.Any], manifest: dict[str, typing.Any]) -> datetime.datetime | None:
    for data in (record, manifest):
        if "lane_started_at" in data:
            return lane_started_at(data["lane_started_at"])
    return None


def lane_started_at(value: object) -> datetime.datetime:
    try:
        started = datetime.datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        started = None
    if started is None or started.tzinfo is None:
        raise ValueError(f"lane_started_atは時差付きISO 8601で指定する: {value}")
    return started


def check_lane_started_before_now(started: datetime.datetime) -> datetime.datetime:
    now = datetime.datetime.now().astimezone()
    if started > now:
        raise ValueError(
            f"lane_started_atが現在時刻より後にある: 受け取った値={started.isoformat()}, "
            f"現在時刻={now.isoformat(timespec='seconds')}。"
            "最初のレーン担当の起動時刻を時差付きISO 8601（例: 2026-10-19T09:00:00+09:00）で指定し直して再実行する"
        )
    return now


def finalization_values(state: dict[str, typing.Any], started: datetime.datetime) -> dict[str, str]:
    completed = check_lane_started_before_now(started)
    seconds = math.floor((completed - started).total_seconds())
    target = pathlib.Path(state["input"]["target"])
    return {
        "integrated_head_short": _lane_records.git(target, "rev-parse", "--short=7", state["integrated_head"]),
        "completed_at": completed.isoformat(timespec="seconds"),
        "lane_seconds": str(seconds),
    }


def expand(record: dict[str, typing.Any], values: dict[str, str] | None, argv: list[str], *, key: str = "") -> list[str]:
    if values:
        argv = _expand_finalization_values(record, values, argv)
    # 計画保存は証拠と照合するargvを保持し、実行時に現行CLIへ切り替える。  # pyfltr: allow-comment
    if argv and lane_plan_save.arguments(key, argv) is None:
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
        keys = ("phase", "completed", "old_head", "new_head", "target_head", "integrated_head")
        self.result = {key: state[key] for key in keys if key in state}
        result_keys = ("record_path", "child_exit_code", "stdout_path", "stderr_path")
        self.result.update(
            record_path=record_path,
            failed_step=step,
            error=message,
            results={
                name: {key: observation[key] for key in result_keys if key in observation}
                for name, observation in state["results"].items()
            },
        )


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
    observed, code, failure = run_command.execute(
        atk_script(*plan_args) if plan_args is not None else argv,
        cwd,
        timeout,
        verification=require_slot,
        capture_inputs=is_verification and not run_command.is_git_diff_check(argv),
        input_files=_range_input_files(state, key),
        descendant_slot=is_verification and not require_slot and not run_command.is_git_diff_check(argv),
        **({"extra_env": environment} if environment is not None else {}),
    )
    observed = _lane_records.persist_observed(record, key, observed)
    state.setdefault("results", {})[key] = observed
    if code == 0 and plan_args is None:
        state["completed"].append(key)
    _lane_records.save(pathlib.Path(record["record_path"]), record)
    if code:
        resume = RESUME_WITHOUT_RESTART_REVIEW if state["phase"] == "git-integrated" else "同じlane integrateで再開する"
        message = f"統合の{key}が終了{code}: {failure or observed['record_path']}。{resume}"
        raise IntegrationStepError(message, state, record["record_path"], key)
    if plan_args is not None:
        evidence = pathlib.Path(state["plan_saves"][key]["evidence"])
        if error := lane_plan_save.finish(record, state, key, plan_args, evidence, saved_state="local"):
            raise IntegrationStepError(error, state, record["record_path"], key)


_TRANSITION_STATES = {"adopt": "adopted", "reject": "rejected"}


def _resumes_saved_transition(state: dict[str, typing.Any], key: str, argv: list[str]) -> bool:
    # 前回の実行が非0で止まり、ローカルで既に目的の状態にある採否だけを、この統合が済ませた操作とみなす。  pyfltr: allow-comment
    # 前回の記録が無い場合は他の主体の操作と区別できないため、従来どおり実行して失敗させる。  pyfltr: allow-comment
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
    from agent_toolkit._atk import git_sync_diagnostics  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi import background_sync  # noqa: PLC0415  # pylint: disable=import-outside-toplevel
    from agent_toolkit._atk.wi import sync as wi_sync  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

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


def project_verification(cwd: pathlib.Path, base: str, candidate: str) -> list[tuple[list[str], bool]]:
    commands: dict[tuple[str, ...], tuple[list[str], bool]] = {}
    for commit in dict.fromkeys((base, candidate)):
        if not _lane_records.git(cwd, "ls-tree", commit, "--", "pyproject.toml"):
            continue
        project = tomllib.loads(_lane_records.git(cwd, "show", f"{commit}:pyproject.toml"))
        policy = project.get("tool", {}).get("agent-toolkit", {}).get("lane-integration", {})
        if not isinstance(policy, dict) or set(policy) - {"verification"}:
            raise ValueError("[tool.agent-toolkit.lane-integration]にはverificationのargvを指定する")
        if "verification" not in policy:
            continue
        argv = policy["verification"]
        if not isinstance(argv, list) or not argv or not all(isinstance(value, str) and value for value in argv):
            raise ValueError("lane-integration.verificationは空でない文字列のargv配列で指定する")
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
            )


def atk_script(*arguments: str) -> list[str]:
    # 統合先cwdやPATH上のプラグインへ切り替えず、現在のCLIと同じ実体・依存環境を使う。
    root = pathlib.Path(__file__).resolve().parents[2]
    source = (
        f"import sys; sys.path.insert(0, {str(root)!r}); from agent_toolkit import atk; "
        "raise SystemExit(atk.main(sys.argv[1:]))"
    )
    return [sys.executable, "-c", source, *arguments]


def verify_wi_revisions(
    record: dict[str, typing.Any],
    state: dict[str, typing.Any],
    revisions: dict[str, str],
    cwd: pathlib.Path,
) -> None:
    if not revisions:
        return
    key = "wi-revisions"
    if key in state["completed"]:
        state["completed"].remove(key)
    integration_command(
        record,
        state,
        key,
        atk_script("wi", "show", "--expect-revisions", json.dumps(revisions, ensure_ascii=False)),
        cwd,
        timeout=record["procedure_timeout"],
    )


def amend_finalization(state: dict[str, typing.Any], identity: dict[str, typing.Any], digest: str) -> None:
    previous = state["input"]
    if state["phase"] not in {"verified", "git-integrated"}:
        raise ValueError(
            "最終化入力の補完はmerge後の検証済み状態かGit統合済みの工程で行う。"
            f"現在の工程は{state['phase']}のため、--amend-finalizationを外して同じ入力で再実行する"
        )
    if any(
        previous.get(key) != identity.get(key) for key in ("reviewed_head", "target", "branch", "no_merge", "candidate_record")
    ):
        raise ValueError(
            "最終化入力の補完ではレビューHEADと統合先を変更しない。変更する場合はGit統合前に--restart-reviewで再開し、"
            "Git統合後は前回と同じレビューHEADと統合先を指定する"
        )
    old, new = manifest_snapshot(previous["manifest"]), identity["manifest"]
    if "selection-mark" in state["completed"] and set(processed_wis(old)) != set(processed_wis(new)):
        raise ValueError("記録済みの処置済みWIは変更できない。processed_wisを前回と同じ値へ戻して再実行する")
    if state["phase"] == "git-integrated" and set(processed_wis(old)) != set(processed_wis(new)):
        raise ValueError("Git統合後は処置済みWIを変更できない。processed_wisを前回と同じ値へ戻して再実行する")
    verification_keys = ("verification", "verification_input_files", "verification_timeout", "wi_revisions", "lane_started_at")
    if any(old.get(key) != new.get(key) for key in verification_keys):
        raise ValueError(
            "最終化入力の補完では検証・レーン開始時刻を変更しない。"
            "Git統合前なら--amend-finalizationを外して--restart-reviewで是正して再開し、"
            "Git統合後は前回と同じ値のまま未完了の最終化argvだけを補完する"
        )
    for group in ("plans", "wis"):
        if [row["name"] for row in old[group]] != [row["name"] for row in new[group]]:
            raise ValueError(
                "最終化入力の補完では全計画・WIの集合と順序を変更しない。前回と同じ名前と順序のmanifestへ直して再実行する"
            )
        for before, after in zip(old[group], new[group], strict=True):
            if before.get("no_merge", False) != after.get("no_merge", False):
                raise ValueError("最終化入力の補完では実装有無の区分を変更しない。前回と同じno_mergeの値で再実行する")
            for index, argv in enumerate(before["commands"]):
                key = f"{group}:{before['name']}:{index}"
                if key in state["completed"] and (index >= len(after["commands"]) or after["commands"][index] != argv):
                    raise ValueError(
                        f"成功済みの最終化操作を変更できない: {key}。このargvは前回と同じ値へ戻し、未完了の操作だけを補完する"
                    )
    state.update(previous_manifest=old, input=identity, input_digest=digest)


def has_worktree_changes(tree: pathlib.Path) -> bool:
    status = _lane_records.git(tree, "status", "--porcelain=v2", "-z", "--untracked-files=all", "--ignore-submodules=none")

    return any(entry and not entry.startswith(("# ", "1 .M SC.. ")) for entry in status.split("\0"))


def default_target_worktree(repo: pathlib.Path, branch: str) -> pathlib.Path:
    repo = repo.resolve()
    registered = _lane_records.worktrees(repo)
    if registered.get(str(repo)) == branch:
        return repo
    targets = sorted(path for path, checked_out in registered.items() if checked_out == branch)
    if len(targets) == 1:
        return pathlib.Path(targets[0])
    if targets:
        raise ValueError(
            f"統合先branch {branch} をcheckoutするworktreeが複数ある: {targets}。--target-worktree <絶対パス>で指定する"
        )
    raise ValueError(
        f"統合先branch {branch} をcheckoutするworktreeがない。"
        f"git worktree listで確認し、{branch}をcheckoutした後に--target-worktree <絶対パス>で指定する"
    )


_PACKED_REFS_WAIT_SECONDS = 2.0
_PACKED_REFS_POLL_SECONDS = 0.05


def _wait_for_packed_refs(lock: pathlib.Path) -> None:
    started = time.monotonic()
    while True:
        try:
            updated = lock.stat().st_mtime
        except FileNotFoundError:
            return
        elapsed = time.monotonic() - started
        remaining = _PACKED_REFS_WAIT_SECONDS - elapsed
        if remaining <= 0:
            age = max(0.0, time.time() - updated)
            raise ValueError(
                f"共有Gitロックが残っている: {lock}（待機 {elapsed:.2f}秒、更新から {age:.2f}秒）。"
                "gitプロセスの稼働を確かめ、動いていないと確認できた場合だけロックを手動で除いて再実行する"
            )
        time.sleep(min(_PACKED_REFS_POLL_SECONDS, remaining))


def assert_integration_tree(
    record: dict[str, typing.Any], target: pathlib.Path, branch: str, *, target_state: bool = True
) -> pathlib.Path:
    """レーンと統合先の登録と、作業ツリー・中断状態を確かめる。

    `target_state`をFalseにすると統合先の作業ツリーと中断状態を確かめない。
    統合先は他レーンの短い更新が統合先単位の排他の中で一時的にロックファイルを作るため、
    その排他の外（統合の開始時）では登録だけを確かめ、作業ツリーと中断状態は排他の中で確かめる。
    """
    worktree = pathlib.Path(record["worktree"])
    if not record.get("ready") or _lane_records.common(target) != record["common_dir"]:
        raise ValueError("準備状態または統合先のGit共通ディレクトリが所有記録と異なる")
    for tree, expected in ((worktree, record["branch"]), (target, branch)):
        registered = _lane_records.worktrees(tree)
        actual = registered.get(str(tree))
        if tree == target and actual != expected:
            candidates = sorted(path for path, checked_out in registered.items() if checked_out == expected)
            suggestion = f"--target-worktree {candidates[0]}" if len(candidates) == 1 else "--target-worktree <絶対パス>"
            raise ValueError(
                f"worktreeとbranchの登録が所有記録と異なる: {tree}（期待: {expected}、現在: {actual or 'なし'}、"
                f"候補: {candidates}）。{suggestion}を指定する"
            )
        if actual != expected or _lane_records.common(tree) != record["common_dir"]:
            raise ValueError(f"worktreeとbranchの登録が所有記録と異なる: {tree}")
        if tree == target and not target_state:
            continue
        assert_quiescent_tree(tree, expected)
    _wait_for_packed_refs(pathlib.Path(record["common_dir"]) / "packed-refs.lock")
    return worktree


def assert_quiescent_tree(tree: pathlib.Path, branch: str) -> None:
    if has_worktree_changes(tree):
        raise ValueError(f"統合作業ツリーに未commitまたは未追跡の変更がある: {tree}")
    for name in (*_lane_records.GIT_OPERATIONS, "index.lock", "HEAD.lock", f"refs/heads/{branch}.lock"):
        if pathlib.Path(_lane_records.git(tree, "rev-parse", "--path-format=absolute", "--git-path", name)).exists():
            raise ValueError(f"Gitの中断状態がある: {tree}: {name}")


def plan_check_location(argv: list[str], cwd: pathlib.Path, common_dir: str) -> tuple[list[str], pathlib.Path]:
    """計画の検査（`wi-processing-list-check`）を計画の`target_repo`の作業ツリーで実行する。  pyfltr: allow-comment

    検査は`--work-dir`のGitルートと`target_repo`の一致を求め、計画を作った作業ツリー（内部の作業用worktreeなど）と
    統合する作業ツリーが異なると、manifestの書き手が統合側を渡した時に最終化が止まるため。
    `target_repo`が同じリポジトリの実在する作業ツリーを1つだけ指す場合に限って置き換え、
    それ以外（回収済み、別リポジトリ、計画ごとに異なる）は渡されたargvのまま検査に判定させる。
    """
    if "wi-processing-list-check" not in argv:
        return argv, cwd
    declared: set[str] = set()
    after_prior_option = False
    for value in argv[argv.index("wi-processing-list-check") + 1 :]:
        if after_prior_option:
            after_prior_option = False
            continue
        if value == "--prior-plan":
            after_prior_option = True
            continue
        path = pathlib.Path(value)
        if path.suffix != ".md" or not path.is_absolute() or not path.is_file():
            continue
        metadata, _ = _plan_structure.parse_plan_metadata(path.read_text(encoding="utf-8"))
        repo = metadata.values.get("対象リポジトリ") if metadata is not None else None
        if repo:
            declared.add(repo.strip("`"))
    if len(declared) != 1:
        return argv, cwd
    repo = pathlib.Path(next(iter(declared))).expanduser()
    if not repo.is_absolute() or not repo.is_dir():
        return argv, cwd
    try:
        if _lane_records.common(repo) != common_dir:
            return argv, cwd
        root = pathlib.Path(_lane_records.git(repo, "rev-parse", "--show-toplevel")).resolve()
    except ValueError:
        return argv, cwd
    located: list[str] = []
    replace_next = False
    for value in argv:
        if replace_next:
            located.append(str(root))
            replace_next = False
        elif value == "--work-dir":
            located.append(value)
            replace_next = True
        elif value.startswith("--work-dir="):
            located.append(f"--work-dir={root}")
        else:
            located.append(value)
    return located, root


def processed_wis(manifest: dict[str, typing.Any]) -> list[str]:
    if "processed_wis" in manifest:
        return list(manifest["processed_wis"])
    return [row["name"] for row in manifest["wis"]]
