from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import math
import pathlib
import sys
import time
import typing

from agent_toolkit._atk import lane_integration_steps, lane_plan_save, plans_save_evidence, run_command
from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._atk.wi.constants import WI_STATE_HOLD, WI_STATE_INBOX
from agent_toolkit._common import display_time
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import lane_deferred


def integration_input_digest(identity: dict[str, typing.Any]) -> str:
    """検証argvを保存用の形へ変換する前の統合入力を識別する。  pyfltr: allow-comment"""
    return hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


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
        if unknown := set(row) - {"name", "commands", "saved", "no_merge", "partial_continue"}:
            issues.append(f"{label}の未対応の欄: {', '.join(sorted(unknown))}")
        if "no_merge" in row and not isinstance(row["no_merge"], bool):
            issues.append(f"{label}.no_mergeは真偽値で指定する")
        if "partial_continue" in row:
            if name != "wis" or not isinstance(row["partial_continue"], bool):
                issues.append(f"{label}.partial_continueはwisの行に真偽値で指定する")
            elif row["partial_continue"] and row.get("commands"):
                issues.append(f"{label}.partial_continueを真にするときはcommandsを空配列にする")
        argvs = row.get("commands")
        commands.extend(_input_argvs(argvs, f"{label}.commands", issues))
        if name == "plans" and argvs == [] and isinstance(row_name, str):
            saved = row.get("saved")
            path = pathlib.Path(saved) if isinstance(saved, str) else None
            if path is None or not path.is_absolute() or not path.is_file() or path.name != row_name:
                issues.append(f"保存済み計画の所在をsavedへ絶対パスで指定する: {row_name}")
            elif problem := plans_save_evidence.explicit_saved_problem(path):
                issues.append(
                    f"{label}.saved（{row_name}）: {problem}。正規の保存済み原本を指定するか、"
                    "commandsでatk wi-processing-lists commitを実行する"
                )
    return (names if names_complete else None), commands


def _check_finalization_references(commands: list[list[str]], *, has_started_at: bool, issues: list[str]) -> None:
    references = dict.fromkeys(
        reference for argv in commands for value in argv for reference in lane_integration_steps.REFERENCE.findall(value)
    )
    for reference in references:
        name, separator, file = reference.partition(":")
        if separator and name == "expand-file":
            template = pathlib.Path(file)
            if not template.is_absolute() or not template.is_file():
                issues.append(f"展開するテンプレートは実在する絶対パスで指定する: {file}")
        elif separator or reference not in lane_integration_steps.VALUE_REFERENCES:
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


def check_initial_plan_paths(manifest: dict[str, typing.Any], *, reused: typing.Container[str]) -> None:
    for row in manifest["plans"]:
        for index, argv in enumerate(row["commands"]):
            key = f"plans:{row['name']}:{index}"
            if key in reused or (args := lane_plan_save.commit_arguments(key, argv)) is None:
                continue
            value = lane_plan_save.input_file(args)
            if value is None or lane_integration_steps.REFERENCE.search(value):
                continue
            if problem := lane_plan_save.path_problem(value):
                raise ValueError(
                    Check.MISTAKE.explain(
                        f"統合の{key}: 計画保存引数 {value!r}: {problem.reason}。"
                        f"manifestのplans[].commandsの引数を指定し直す: {problem.next_action}"
                    )
                )


def _default_manifest(record: dict[str, typing.Any], reviewed: str) -> dict[str, typing.Any]:
    """`--manifest`を省いた統合の入力を返す。割当のうち前回までに処置していない全件を採用する。

    途中で止まった統合では、不採用・未完の指定を落とさないよう、段階を問わず保存した入力を使う。
    最終化の後は、同じ承認HEADの再実行だけを再開とみなす。
    観測だけを残すWIの採用は観測の約束を、途中成果のWIの採用は残りの作業を失わせうるため、書いた入力を求める。
    pyfltr: allow-comment
    """
    saved = record.get("integration") or {}
    if saved and (saved["phase"] != "finalized" or saved["input"]["reviewed_head"] == reviewed):
        manifest = saved["input"]["manifest"]
        if manifest.get("verification"):
            raise ValueError(Check.MISTAKE.explain("前回の統合の入力に検証の指定がある。同じ入力を--manifestで渡して再開する"))
        return dict(manifest)
    allocation = _lane_records.allocation(record)
    names = [name for name in allocation["lane_wis"] if name not in set(allocation["processed_wis"])]
    if unfinished := sorted(lane_deferred.partly_integrated_wis(names)):
        raise ValueError(
            Check.MISTAKE.explain(
                f"反映後の観測か途中成果の記録を持つWIがある: {', '.join(unfinished)}。"
                "今回で終えるWIは採否のコマンドを書き、残すWIはcommands: []としてprocessed_wisへ入れない入力を--manifestで渡す"
            )
        )
    note = "--note=実行レビューを通した変更を{{integrated_head_short}}で統合した"
    return {
        "plans": [],
        "wis": [
            {"name": name, "commands": [["atk", "wi", "adopt", name, note]] if name in names else []}
            for name in allocation["lane_wis"]
        ],
        "processed_wis": names,
    }


MISSING_MERGE_VERIFICATION = "merge後の検証argvがmanifestに無い: verificationへ指定する"


def integration_input(
    args: argparse.Namespace,
    record: dict[str, typing.Any],
    *,
    reviewed: str,
    target: pathlib.Path,
    requires_verification: typing.Callable[[dict[str, typing.Any]], bool] | None = None,
) -> dict[str, typing.Any]:
    """manifestを読み、入力の不正をすべて集めて1回で拒否する。

    `requires_verification`はmanifestを受けてmerge後の検証argvが要るかを返す。
    統合状態を保存する前に呼ぶため、この拒否の後はmanifestを直した同じコマンドで再実行できる。

    pyfltr: allow-comment
    """
    manifest = (
        _default_manifest(record, reviewed) if args.manifest is None else json.loads(args.manifest.read_text(encoding="utf-8"))
    )
    if not isinstance(manifest, dict):
        raise ValueError(Check.MISTAKE.explain("manifestはwisを持つobjectで指定する"))
    manifest.setdefault("plans", [])
    issues: list[str] = []
    # wi_revisionsは撤去したWIの版の照合の欄で、旧い手順のmanifestを止めないよう受理して読み捨てる。  pyfltr: allow-comment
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

    _, plans = _input_rows(manifest, "plans", issues)
    names, wis = _input_rows(manifest, "wis", issues)
    if "processed_wis" in manifest:
        processed = manifest["processed_wis"]
        if (
            not isinstance(processed, list)
            or not all(isinstance(wi, str) and (names is None or wi in names) for wi in processed)
            or len(processed) != len(set(processed))
        ):
            issues.append("processed_wisはmanifestのwisに含まれるWI名だけを重複なしの配列で指定する")
        elif isinstance(manifest.get("wis"), list):
            partial = {
                row["name"]
                for row in manifest["wis"]
                if isinstance(row, dict) and row.get("partial_continue") is True and isinstance(row.get("name"), str)
            }
            if overlap := sorted(set(processed) & partial):
                issues.append(f"partial_continueを宣言したWIはprocessed_wisに入れない: {', '.join(overlap)}")
    if "lane_started_at" in manifest:
        try:
            started = lane_started_at(manifest["lane_started_at"])
            check_lane_started_before_now(started)
            if "lane_started_at" in record and started != lane_started_at(record["lane_started_at"]):
                issues.append(
                    f"lane_started_atが所有登録の最初のレーン開始時刻と異なる: "
                    f"{display_time.format_display_iso(record['lane_started_at'], seconds=True)}。"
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
    lane_integration_steps.check_wi_transitions(manifest.get("wis"), issues)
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
    if requires_verification is not None and verification == [] and requires_verification(manifest):
        issues.append(MISSING_MERGE_VERIFICATION)
    if issues:
        raise ValueError(
            Check.MISTAKE.explain(
                "manifestの入力が不正:\n- " + "\n- ".join(issues) + "\n全て直して同じatk lane integrateを再実行する"
            )
        )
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
        if name in idle and (state := lane_integration_steps.local_wi_state(name)) in {WI_STATE_HOLD, WI_STATE_INBOX}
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
    # 承認HEADに実装commitを含む延期の候補を足した入力は、前回の未送信の統合に続けて統合する。  pyfltr: allow-comment
    if added and lane_deferred.observed_deferred_wis(
        {"wis": [new_rows[name] for name in added]}, expected, pathlib.Path(record["worktree"]), reviewed
    ):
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
    if not _saved_input_phase(phase):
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


_SavedInputPhase = typing.Literal["prepared", "merging", "verified", "git-integrated", "finalized"]
_SAVED_INPUT_PHASES = frozenset(typing.get_args(_SavedInputPhase))


def _saved_input_phase(phase: object) -> typing.TypeGuard[_SavedInputPhase]:
    return phase in _SAVED_INPUT_PHASES


def finalization_wis(manifest: dict[str, typing.Any]) -> set[str]:
    return set(processed_wis(manifest)) | {row["name"] for row in manifest["wis"] if row["commands"]}


def implementation_adoptions(manifest: dict[str, typing.Any], *, reused: typing.Container[str] = ()) -> set[str]:
    finalized = finalization_wis(manifest)
    return {
        row["name"]
        for row in manifest["wis"]
        if row["name"] in finalized
        and not row.get("no_merge")
        and any(
            lane_integration_steps.wi_adopt(argv) and f"wis:{row['name']}:{index}" not in reused
            for index, argv in enumerate(row["commands"])
        )
    }


def check_finalization_ownership(record: dict[str, typing.Any], manifest: dict[str, typing.Any]) -> None:
    expected = set(_lane_records.allocation(record)["lane_wis"])
    if missing := finalization_wis(manifest) - expected:
        raise ValueError(Check.OWNER.explain(f"今回最終化するWIが選定のレーンに属さない: {sorted(missing)}"))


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
        raise ValueError(Check.MISTAKE.explain(f"lane_started_atは時差付きISO 8601で指定する: {value}"))
    return started


def check_lane_started_before_now(started: datetime.datetime) -> datetime.datetime:
    now = datetime.datetime.now().astimezone()
    if started > now:
        raise ValueError(
            Check.MISTAKE.explain(
                f"lane_started_atが現在時刻より後にある: "
                f"受け取った値={display_time.format_display_time(started, seconds=True)}, "
                f"現在時刻={display_time.format_display_time(now, seconds=True)}。"
                "最初のレーン担当の起動時刻を時差付きISO 8601（例: 2026-10-19T09:00:00+09:00）で指定し直して再実行する"
            )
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


def amend_finalization(
    state: dict[str, typing.Any], identity: dict[str, typing.Any], digest: str, *, force: bool = False
) -> None:
    previous = state["input"]
    if state["phase"] not in {"verified", "git-integrated"}:
        raise ValueError(
            Check.MISTAKE.explain(
                "最終化入力の補完はmerge後の検証済み状態かGit統合済みの工程で行う。"
                f"現在の工程は{state['phase']}のため、--amend-finalizationを外して同じ入力で再実行する"
            )
        )
    if (
        any(
            previous.get(key) != identity.get(key)
            for key in ("reviewed_head", "target", "branch", "no_merge", "candidate_record")
        )
        and not force
    ):
        raise ValueError(
            Check.MISTAKE.explain(
                "最終化入力の補完ではレビューHEADと統合先を変更しない。変更する場合はGit統合前に--restart-reviewで再開し、"
                "Git統合後は前回と同じレビューHEADと統合先を指定する"
            )
        )
    old, new = manifest_snapshot(previous["manifest"]), identity["manifest"]
    if "selection-mark" in state["completed"] and set(processed_wis(old)) != set(processed_wis(new)):
        raise ValueError(
            Check.MISTAKE.explain("記録済みの処置済みWIは変更できない。processed_wisを前回と同じ値へ戻して再実行する")
        )
    if not force:
        if state["phase"] == "git-integrated" and set(processed_wis(old)) != set(processed_wis(new)):
            raise ValueError(
                Check.MISTAKE.explain("Git統合後は処置済みWIを変更できない。processed_wisを前回と同じ値へ戻して再実行する")
            )
        verification_keys = ("verification", "verification_input_files", "lane_started_at")
        if any(old.get(key) != new.get(key) for key in verification_keys):
            raise ValueError(
                Check.MISTAKE.explain(
                    "最終化入力の補完では検証・レーン開始時刻を変更しない。"
                    "Git統合前なら--amend-finalizationを外して--restart-reviewで是正して再開し、"
                    "Git統合後は前回と同じ値のまま未完了の最終化argvだけを補完する"
                )
            )
        for group in ("plans", "wis"):
            if [row["name"] for row in old[group]] != [row["name"] for row in new[group]]:
                raise ValueError(
                    Check.MISTAKE.explain(
                        "最終化入力の補完では全計画・WIの集合と順序を変更しない。前回と同じ名前と順序のmanifestへ直して再実行する"
                    )
                )
            for before, after in zip(old[group], new[group], strict=True):
                if before.get("no_merge", False) != after.get("no_merge", False):
                    raise ValueError(
                        Check.MISTAKE.explain(
                            "最終化入力の補完では実装有無の区分を変更しない。前回と同じno_mergeの値で再実行する"
                        )
                    )
                for index, argv in enumerate(before["commands"]):
                    key = f"{group}:{before['name']}:{index}"
                    if key in state["completed"] and (index >= len(after["commands"]) or after["commands"][index] != argv):
                        raise ValueError(
                            Check.MISTAKE.explain(
                                f"成功済みの最終化操作を変更できない: {key}。"
                                "このargvは前回と同じ値へ戻し、未完了の操作だけを補完する"
                            )
                        )
    state.update(previous_manifest=old, input=identity, input_digest=digest)


def _worktree_status(tree: pathlib.Path) -> tuple[bool, list[str]]:
    status = _lane_records.git(tree, "status", "--porcelain=v2", "-z", "--untracked-files=all", "--ignore-submodules=none")
    entries = iter(status.split("\0"))
    tracked = False
    untracked: list[str] = []
    for entry in entries:
        if not entry or entry.startswith("# "):
            continue
        if entry.startswith("? "):
            untracked.append(entry[2:])
            continue
        if entry.startswith("2 "):
            # 改名・複製の行は、直後のNUL区切りの要素に元のパスを持つ。  pyfltr: allow-comment
            next(entries, None)
        if not entry.startswith("1 .M SC.. "):
            tracked = True
    return tracked, untracked


def has_worktree_changes(tree: pathlib.Path) -> bool:
    tracked, untracked = _worktree_status(tree)
    return tracked or bool(untracked)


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
            Check.DATA.explain(
                f"統合先branch {branch} をcheckoutするworktreeが複数ある: {targets}。--target-worktree <絶対パス>で指定する"
            )
        )
    raise ValueError(
        Check.DATA.explain(
            f"統合先branch {branch} をcheckoutするworktreeがない。"
            f"git worktree listで確認し、{branch}をcheckoutした後に--target-worktree <絶対パス>で指定する"
        )
    )


_PACKED_REFS_WAIT_SECONDS = 2.0
_PACKED_REFS_POLL_SECONDS = 0.05


def _wait_for_shared_lock(lock: pathlib.Path) -> None:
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
                Check.DATA.explain(
                    f"共有Gitロックが残っている: {lock}（待機 {elapsed:.2f}秒、更新から {age:.2f}秒）。"
                    "gitプロセスの稼働を確かめ、動いていないと確認できた場合だけロックを手動で除いて再実行する"
                )
            )
        time.sleep(min(_PACKED_REFS_POLL_SECONDS, remaining))


def assert_integration_tree(
    record: dict[str, typing.Any], target: pathlib.Path, branch: str, *, target_state: bool = True
) -> pathlib.Path:
    """レーンと統合先の登録と、作業ツリー・中断状態を確かめる。

    `target_state`をFalseにすると統合先の作業ツリーと中断状態を確かめない。
    統合先は他レーンの短い更新が統合先単位の排他の中で一時的にロックファイルを作るため、
    その排他の外（統合の開始時）では登録だけを確かめ、作業ツリーと中断状態は排他の中で確かめる。
    レーン側は検証を実行する場所なので未追跡ファイルも拒否する。
    統合先の未追跡ファイルは、差分を進める直前に`assert_target_untracked_clear`で差分のパスと照合する。
    pyfltr: allow-comment
    """
    worktree = pathlib.Path(record["worktree"])
    if not record.get("ready") or _lane_records.common(target) != record["common_dir"]:
        raise ValueError(Check.DATA.explain("準備状態または統合先のGit共通ディレクトリが所有記録と異なる"))
    for tree, expected in ((worktree, record["branch"]), (target, branch)):
        registered = _lane_records.worktrees(tree)
        actual = registered.get(str(tree))
        if tree == target and actual != expected:
            candidates = sorted(path for path, checked_out in registered.items() if checked_out == expected)
            suggestion = f"--target-worktree {candidates[0]}" if len(candidates) == 1 else "--target-worktree <絶対パス>"
            raise ValueError(
                Check.DATA.explain(
                    f"worktreeとbranchの登録が所有記録と異なる: {tree}（期待: {expected}、現在: {actual or 'なし'}、"
                    f"候補: {candidates}）。{suggestion}を指定する"
                )
            )
        if actual != expected or _lane_records.common(tree) != record["common_dir"]:
            raise ValueError(Check.DATA.explain(f"worktreeとbranchの登録が所有記録と異なる: {tree}"))
        if tree == target and not target_state:
            continue
        assert_quiescent_tree(tree, expected, untracked=tree != target)
    for name in ("packed-refs.lock", "reftable/tables.list.lock"):
        _wait_for_shared_lock(pathlib.Path(record["common_dir"]) / name)
    return worktree


def assert_quiescent_tree(tree: pathlib.Path, branch: str, *, untracked: bool = True) -> None:
    tracked, untracked_paths = _worktree_status(tree)
    if tracked or (untracked and untracked_paths):
        raise ValueError(Check.DATA.explain(f"統合作業ツリーに未commitまたは未追跡の変更がある: {tree}"))
    for name in (*_lane_records.GIT_OPERATIONS, "index.lock", "HEAD.lock"):
        if pathlib.Path(_lane_records.git(tree, "rev-parse", "--path-format=absolute", "--git-path", name)).exists():
            raise ValueError(Check.DATA.explain(f"Gitの中断状態がある: {tree}: {name}"))
    # reftable形式ではrefs/headsがファイルなので、`--git-path`へ渡すとGitが失敗する。  # pyfltr: allow-comment
    branch_lock = f"refs/heads/{branch}.lock"
    if (pathlib.Path(_lane_records.common(tree)) / branch_lock).exists():
        raise ValueError(Check.DATA.explain(f"Gitの中断状態がある: {tree}: {branch_lock}"))


def _paths_conflict(untracked: str, changed: str) -> bool:
    # 入れ子のリポジトリと登録済みworktreeは末尾`/`付きのディレクトリ1件で返る。  pyfltr: allow-comment
    untracked = untracked.rstrip("/")
    return untracked == changed or changed.startswith(f"{untracked}/") or untracked.startswith(f"{changed}/")


def assert_target_untracked_clear(target: pathlib.Path, new_head: str) -> None:
    """統合先の`HEAD`から`new_head`までの差分のパスと衝突する未追跡ファイルを拒否する。

    衝突は同じパス、差分のパスの祖先（未追跡の`a`と差分の`a/b`）、子孫（未追跡の`a/b`と差分のファイル`a`）とする。
    統合先へ行う操作はfast-forwardだけなので、衝突しない未追跡ファイルは統合の結果を変えない。
    `--force`でも外さない。未追跡ファイルは変更しない。
    pyfltr: allow-comment
    """
    _tracked, untracked = _worktree_status(target)
    if not untracked:
        return
    diff = _lane_records.git(target, "diff", "--name-only", "-z", "--no-renames", "HEAD", new_head)
    changed = [path for path in diff.split("\0") if path]
    conflicts = sorted({path for path in untracked if any(_paths_conflict(path, other) for other in changed)})
    if conflicts:
        raise ValueError(
            Check.DATA.explain(
                f"統合先の作業ツリーに、統合の差分のパスと衝突する未追跡ファイルがある: {target}: {conflicts}。"
                "統合先を変えずに止めた。担当外のファイルは削除せず統合先の外へ移して退避し、同じlane integrateを再実行する"
            )
        )


def processed_wis(manifest: dict[str, typing.Any]) -> list[str]:
    if "processed_wis" in manifest:
        return list(manifest["processed_wis"])
    return [row["name"] for row in manifest["wis"]]
