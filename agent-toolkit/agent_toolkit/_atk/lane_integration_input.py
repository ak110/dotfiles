from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import math
import pathlib
import re
import sys
import tomllib
import typing

from agent_toolkit._atk import help_text, run_command
from agent_toolkit._atk import lane_records as _lane_records
from agent_toolkit._common import atomic_file
from agent_toolkit._plan import commit_mapping
lazy from agent_toolkit._atk.wi import arguments as wi_arguments
lazy from agent_toolkit._atk.wi import filenames as wi_filenames
lazy from agent_toolkit._atk.wi.effect_check import validate_adoption_effect


def integration_input(args: argparse.Namespace, record: dict[str, typing.Any]) -> dict[str, typing.Any]:
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or set(manifest) - {
        "plans",
        "wis",
        "verification",
        "verification_records",
        "verification_timeout",
        "handoff",
        "lane_started_at",
        "processed_wis",
    }:
        raise ValueError(
            "manifestはplans・wis・verification・verification_records・verification_timeout・handoff・"
            "lane_started_at・processed_wisを持つobjectで指定する"
        )
    verification_timeout = manifest.get("verification_timeout")
    if verification_timeout is not None and (
        isinstance(verification_timeout, bool)
        or not isinstance(verification_timeout, int | float)
        or verification_timeout <= 0
        or verification_timeout > sys.float_info.max
        or not math.isfinite(verification_timeout)
    ):
        raise ValueError("verification_timeoutは正の有限秒数かnullで指定する")
    reuse = manifest.get("verification_records", [])
    if not isinstance(reuse, list) or any(not isinstance(path, str) or not pathlib.Path(path).is_absolute() for path in reuse):
        raise ValueError("verification_recordsは保存済み実行記録JSONの絶対パスの配列で指定する")
    for name in ("plans", "wis"):
        rows = manifest.get(name)
        if not isinstance(rows, list):
            raise ValueError(f"manifestの{name}は順序付き配列で指定する")
        seen = set()
        for row in rows:
            if (
                not isinstance(row, dict)
                or not {"name", "commands"} <= set(row)
                or set(row) - {"name", "commands", "saved", "no_merge", "commit_record"}
                or not isinstance(row["name"], str)
                or ("no_merge" in row and not isinstance(row["no_merge"], bool))
            ):
                raise ValueError(f"{name}の各項目はnameとcommandsを持つobjectで指定する")
            if row["name"] in seen:
                raise ValueError(f"{name}の名前が重複している: {row['name']}")
            seen.add(row["name"])
            if "commit_record" in row:
                source = row["commit_record"]

                if (
                    name != "wis"
                    or not isinstance(source, str)
                    or not pathlib.Path(source).is_absolute()
                    or pathlib.Path(source).suffix != ".md"
                ):
                    raise ValueError(f"commit_recordは計画か引き継ぎ記録Markdownの絶対パスで指定する: {row['name']}")
            if name == "plans" and not row["commands"]:
                saved = pathlib.Path(row.get("saved", ""))
                if not saved.is_absolute() or not saved.is_file() or saved.name != row["name"]:
                    raise ValueError(f"保存済み計画の所在をsavedへ絶対パスで指定する: {row['name']}")
    commands = [*manifest.get("verification", [])]
    for name in ("plans", "wis"):
        for row in manifest[name]:
            commands.extend(row["commands"])
    for argv in commands:
        if not isinstance(argv, list) or not argv or not all(isinstance(value, str) for value in argv):
            raise ValueError("各操作は空でない文字列のargv配列で指定する")
    if not manifest["plans"] and "handoff" in manifest:
        handoff = manifest["handoff"]
        if not isinstance(handoff, str) or not pathlib.Path(handoff).is_absolute():
            raise ValueError("handoffを指定する場合は絶対パスで指定する")
    expected = set(_lane_records.selection_state(record)["lane_wis"])
    names = {row["name"] for row in manifest["wis"]}
    if expected != names and not _continues_frozen_wis(args, record, manifest, names, expected):
        raise ValueError("manifestのWI集合が選定の今回のレーン集合と一致しない")
    if "processed_wis" in manifest:
        processed = manifest["processed_wis"]
        if (
            not isinstance(processed, list)
            or not all(isinstance(wi, str) and wi in names for wi in processed)
            or len(processed) != len(set(processed))
        ):
            raise ValueError("processed_wisはmanifestのwisに含まれるWI名だけを重複なしの配列で指定する")
    if "lane_started_at" in manifest:
        check_lane_started_before_now(lane_started_at(manifest["lane_started_at"]))
    finalization = [value for name in ("plans", "wis") for row in manifest[name] for argv in row["commands"] for value in argv]
    referenced = False
    for value in finalization:
        for reference in REFERENCE.findall(value):
            referenced = True
            name, separator, file = reference.partition(":")
            if separator and name == "expand-file":
                template = pathlib.Path(file)
                if not template.is_absolute() or not template.is_file():
                    raise ValueError(f"展開するテンプレートは実在する絶対パスで指定する: {file}")
            elif separator or reference not in VALUE_REFERENCES:
                raise ValueError(
                    f"最終化argvの参照が不明: {{{{{reference}}}}}。受理する参照は"
                    "{{integrated_head_short}}・{{completed_at}}・{{lane_seconds}}・{{expand-file:<絶対パス>}}で、"
                    "manifestのargvをこのいずれかへ直して同じlane integrateを再実行する"
                )
    if referenced and "lane_started_at" not in manifest:
        raise ValueError("最終化argvが確定値を参照する場合はmanifestのlane_started_atを指定する")
    return manifest


def _continues_frozen_wis(
    args: argparse.Namespace,
    record: dict[str, typing.Any],
    manifest: dict[str, typing.Any],
    names: set[str],
    expected: set[str],
) -> bool:
    integration = record.get("integration") or {}
    phase = integration.get("phase")
    if phase not in {"git-integrated", "finalized"}:
        return False
    identity = integration["input"]
    if phase == "finalized" and (
        integration.get("selection_integrated", True)
        or manifest != identity["manifest"]
        or not identity["reviewed_head"].startswith(args.reviewed_head.lower())
        or args.no_merge != identity["no_merge"]
    ):
        return False
    frozen = identity["manifest"]["wis"]
    return {row["name"] for row in frozen} == names <= expected


REFERENCE = re.compile(r"\{\{([^{}]*)\}\}")

VALUE_REFERENCES = frozenset({"integrated_head_short", "completed_at", "lane_seconds"})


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


def expand(record: dict[str, typing.Any], values: dict[str, str] | None, argv: list[str]) -> list[str]:
    if not values:
        return argv
    replacements = values

    def replace(text: str) -> str:
        return REFERENCE.sub(lambda match: replacements.get(match.group(1), match.group(0)), text)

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
    if key in state["completed"]:
        return
    is_verification = key.startswith("verification-")
    require_slot = is_verification if shared_slot is None else shared_slot
    observed, code, failure = run_command.execute(argv, cwd, timeout, verification=require_slot, capture_inputs=is_verification)
    observed = _lane_records.persist_observed(record, key, observed)
    state.setdefault("results", {})[key] = observed
    if code == 0:
        state["completed"].append(key)
    _lane_records.save(pathlib.Path(record["record_path"]), record)
    if code:
        message = f"統合の{key}が終了{code}: {failure or observed['record_path']}。同じlane integrateで再開する"
        raise IntegrationStepError(message, state, record["record_path"], key)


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
) -> None:

    for index, invocation in enumerate(argvs):
        argv, shared_slot = invocation if isinstance(invocation, tuple) else (invocation, True)
        key = f"{prefix}-{index}"
        sources = [*state["input"]["manifest"].get("verification_records", [])]
        previous = state.get("results", {}).get(key, {}).get("record_path")
        if previous:
            sources.append(previous)
        for source in sources:
            observed = run_command.reusable_success(pathlib.Path(source), argv, cwd)
            if observed is not None:
                state.setdefault("results", {})[key] = _lane_records.persist_observed(
                    record, key, {**observed, "reused_from": source}
                )
                if key not in state["completed"]:
                    state["completed"].append(key)
                _lane_records.save(pathlib.Path(record["record_path"]), record)
                break
        else:
            state["completed"] = [value for value in state["completed"] if value != key]
            integration_command(
                record,
                state,
                key,
                argv,
                cwd,
                timeout=state["input"]["manifest"].get("verification_timeout"),
                shared_slot=shared_slot,
            )


def atk_script(*arguments: str) -> list[str]:
    # 統合先cwdやPATH上の旧プラグインへ版を切り替えず、現在のCLIと同じ実体・依存環境を使う。
    root = pathlib.Path(__file__).resolve().parents[2]
    source = (
        f"import sys; sys.path.insert(0, {str(root)!r}); from agent_toolkit import atk; "
        "raise SystemExit(atk.main(sys.argv[1:]))"
    )
    return [sys.executable, "-c", source, *arguments]


def amend_finalization(state: dict[str, typing.Any], identity: dict[str, typing.Any], digest: str) -> None:
    previous = state["input"]
    if state["phase"] not in {"verified", "git-integrated"}:
        raise ValueError(
            "最終化入力の補完はmerge後の検証済み状態かGit統合済みの工程で行う。"
            f"現在の工程は{state['phase']}のため、--amend-finalizationを外して同じ入力で再実行する"
        )
    if any(previous[key] != identity[key] for key in ("reviewed_head", "target", "branch", "no_merge")):
        raise ValueError(
            "最終化入力の補完ではレビューHEADと統合先を変更しない。変更する場合はGit統合前に--restart-reviewで再開し、"
            "Git統合後は前回と同じレビューHEADと統合先を指定する"
        )
    old, new = previous["manifest"], identity["manifest"]
    if "selection-mark" in state["completed"] and set(processed_wis(old)) != set(processed_wis(new)):
        raise ValueError("記録済みの処置済みWIは変更できない。processed_wisを前回と同じ値へ戻して再実行する")
    if any(old.get(key) != new.get(key) for key in ("verification", "verification_timeout", "handoff", "lane_started_at")):
        raise ValueError(
            "最終化入力の補完では検証・引き継ぎ記録・レーン開始時刻を変更しない。"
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
        if _lane_records.worktrees(tree).get(str(tree)) != expected or _lane_records.common(tree) != record["common_dir"]:
            raise ValueError(f"worktreeとbranchの登録が所有記録と異なる: {tree}")
        if tree == target and not target_state:
            continue
        if has_worktree_changes(tree):
            raise ValueError(f"統合作業ツリーに未commitまたは未追跡の変更がある: {tree}")
        for name in (
            "rebase-merge",
            "rebase-apply",
            "MERGE_HEAD",
            "CHERRY_PICK_HEAD",
            "REVERT_HEAD",
            "index.lock",
            "HEAD.lock",
            "packed-refs.lock",
            f"refs/heads/{expected}.lock",
        ):
            if pathlib.Path(_lane_records.git(tree, "rev-parse", "--path-format=absolute", "--git-path", name)).exists():
                raise ValueError(f"Gitの中断状態がある: {tree}: {name}")
    return worktree


def processed_wis(manifest: dict[str, typing.Any]) -> list[str]:
    if "processed_wis" in manifest:
        return list(manifest["processed_wis"])
    return [row["name"] for row in manifest["wis"]]


def validate_adopt_commits(manifest: dict[str, typing.Any], worktree: pathlib.Path) -> None:
    parser = None
    for row in manifest["wis"]:
        for argv in row["commands"]:
            position = next((index for index in range(len(argv) - 1) if argv[index : index + 2] == ["wi", "adopt"]), None)
            if position is None:
                continue
            if parser is None:
                parser = argparse.ArgumentParser(prog="atk wi", allow_abbrev=False)
                sub = help_text.add_subcommands(parser, dest="wi_subcommand", required=False, show_help_when_missing=True)
                wi_arguments.add_adopt_parser(sub)

            validation_argv = [
                REFERENCE.sub(
                    lambda match: (
                        match.group(1).removeprefix("expand-file:")
                        if match.group(1).startswith("expand-file:")
                        else match.group(0)
                    ),
                    value,
                )
                for value in argv[position + 1 :]
            ]
            try:
                adopted = parser.parse_args(validation_argv)
            except SystemExit as error:
                raise ValueError(f"adoptのargvが不正: {row['name']}。atk wi adoptの公開入力へ直す") from error
            specified = adopted.commit or []
            source = pathlib.Path(row.get("commit_record", ""))
            action = (
                f"commit_recordのMarkdownを対象に、atk run-script wi-processing-list-commitsの--worktreeへ{worktree}を指定して"
                "現在の一覧を取得しmanifestを作り直す。引き継ぎ記録には--handoffと対象AWI全件の--allowed-awiも指定する"
            )
            planned = source.name in {plan["name"] for plan in manifest["plans"]}
            no_commits = not manifest["plans"] and row.get("no_merge") and not specified
            if not source.is_absolute() or not (
                source.is_file() or (not planned and (no_commits or commit_mapping.mapping_path(source).is_file()))
            ):
                raise ValueError(f"{row['name']}: commit_recordへ計画か引き継ぎ記録Markdownの絶対パスを指定し、{action}")
            try:
                content = source.read_text(encoding="utf-8") if planned else commit_mapping.handoff_content(source)
                events = commit_mapping.read_events(source, content)
                allowed = {row["name"]}
                if planned:
                    allowed = commit_mapping.plan_allowed_wis(content, source)
                else:
                    for event in events:
                        names = event.get("awi")
                        if isinstance(names, list):
                            allowed.update(name for name in names if isinstance(name, str))
                commit_mapping.validate_targets([row["name"]], allowed)
                mapping = commit_mapping.read_mapping(worktree, events, allowed, allow_missing=True)
                expected = {
                    commit_mapping.resolve_commit(worktree, oid) for oid, names in mapping.items() if row["name"] in names
                }
            except (OSError, ValueError) as error:
                raise ValueError(
                    f"{row['name']}: 指定値={specified}、期待集合を取得できない: {source}。{error}。{action}"
                ) from error
            effective_commits = specified
            if any("{{integrated_head_short}}" in value for value in specified):
                short = _lane_records.git(worktree, "rev-parse", "--short=7", "HEAD")
                effective_commits = [value.replace("{{integrated_head_short}}", short) for value in specified]
            try:
                commits = {commit_mapping.resolve_commit(worktree, value) for value in effective_commits}
            except commit_mapping.CommitMappingError as error:
                raise ValueError(
                    f"{row['name']}: 指定値={specified}、期待集合={sorted(expected)}。{error}。{action}"
                ) from error
            names = {wi_filenames.normalize_md_filename(name) for name in adopted.filenames}
            if names != {row["name"]} or commits != expected or (row.get("no_merge") and commits):
                raise ValueError(f"{row['name']}: 指定値={specified}、期待集合={sorted(expected)}。{action}")
            if commits:
                try:
                    validate_adoption_effect(adopted.effect_check, adopted.effect_check_reason)
                except ValueError as error:
                    raise ValueError(f"{row['name']}: {error}") from error


def check_legacy_mapping(state: dict[str, typing.Any], manifest: dict[str, typing.Any], worktree: pathlib.Path) -> None:
    sources = {row["commit_record"] for row in manifest["wis"] if row.get("commit_record")}
    if manifest.get("handoff"):
        sources.add(manifest["handoff"])
    for source in sorted(sources):
        path = pathlib.Path(source)
        if not path.is_file() and not commit_mapping.mapping_path(path).is_file():
            raise ValueError(f"旧rebaseのWI対応の原本を確認できない: {path}")
        content = (
            path.read_text(encoding="utf-8")
            if path.name in {plan["name"] for plan in manifest["plans"]}
            else commit_mapping.handoff_content(path)
        )
        events = commit_mapping.read_events(path, content)
        names = {
            name for event in events if isinstance(values := event.get("awi"), list) for name in values if isinstance(name, str)
        }
        if not names:
            continue
        mapping = commit_mapping.read_mapping(worktree, events, names, allow_missing=True)
        if commit_mapping.rewritten_commits(worktree, mapping, state["old_head"]):
            raise ValueError(
                "旧rebaseのWI対応が未継承。保存した成果・対応表・状態は変更していない。"
                "atk run-script wi-processing-list-rewrite -- --worktree <対象worktree> "
                f"--previous-head {state['old_head']} --rewrite-map {state.get('rewrite_map', '<保存した対応表>')} "
                "--completed-step 移行 --result 旧rebaseの対応継承 "
                "--plan <関係する計画> --handoff <関係する引き継ぎ記録>で全記録を継承し、"
                "wi-processing-list-commitsでmanifestを更新して、現在HEADを--reviewed-headへ渡して再開する"
            )
