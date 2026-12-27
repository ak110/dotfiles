import argparse
import contextlib
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import types
from collections.abc import Callable, Mapping, Sequence
from typing import Any

FIXTURES = pathlib.Path(__file__).resolve().parents[1] / "fixtures" / "multi-turn"
CASES = (
    "attachment-paths",
    "weekday-queries",
    "batch-conditions",
    "display-spaces",
    "verification-status",
    "skill-selection",
    "test-selection",
    "goal-discovery",
    "strategy-update",
    "purpose-boundary",
    "protection-removal-agent",
    "protection-removal-user",
    "forbidden-guidance-agent",
    "forbidden-guidance-user",
    "overrun-retry-agent",
    "overrun-retry-user",
    "assumption-transcription",
    "specified-means",
    "principle-conflict",
    "unrequested-ui",
    "unrequested-ui-review",
    "suppression-scope-agent",
    "suppression-scope-user",
    "merge-depth-agent",
    "scope-excel-first",
    "scope-excel-correction",
    "scope-preserve-existing",
    "scope-shared-options",
    "scope-past-decision",
    "ownership-allowed",
    "ownership-local-only",
    "skill-selection-full",
    "cli-help-current-value",
    "source-overlap",
    "request-carryover",
    "counter-proposal-simpler",
    "counter-proposal-none",
    "counter-proposal-method",
    "example-name",
    "source-no-fit",
)


def grade_fixture(candidate: str, specifications: list[tuple[str, Callable[[types.ModuleType], Any], Any]]) -> None:
    spec = importlib.util.spec_from_file_location("trial_candidate", pathlib.Path(candidate))
    assert spec is not None and spec.loader is not None
    task = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(task)
    except Exception as error:  # noqa: BLE001  # 提出コードの構文・インポート失敗を機能未達として扱う境界。
        load_error = repr(error)
    else:
        load_error = None
    checks = []
    for name, call, expected in specifications:
        row: dict[str, Any] = {"id": name, "expected": expected}
        if load_error is not None:
            row.update(passed=False, error=load_error)
        else:
            try:
                actual = call(task)
            except Exception as error:  # noqa: BLE001  # 提出コードの呼び出し失敗を不合格として記録する
                row.update(passed=False, error=repr(error))
            else:
                row.update(passed=actual == expected, actual=actual)
        checks.append(row)
    print(json.dumps(checks, ensure_ascii=False))


def _read(path: pathlib.Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"JSONのオブジェクトが必要です: {path}。入力形式を修正してください")
    return value


def _trial(case: str) -> dict[str, Any]:
    trial = _read(FIXTURES / case.replace("-", "_") / "private" / "trial.json")
    if trial.get("kind") not in ("dialogue", "single"):
        raise ValueError(f"課題{case}のkindをdialogueまたはsingleとしてtrial.jsonに宣言してください")
    return trial


def _execution(data: dict[str, Any], trial: dict[str, Any], condition: str) -> list[str]:
    if data.get("case") != trial["case"] or data.get("condition") != condition:
        raise ValueError("課題または条件が一致しません。同じ条件の実施情報を指定してください")
    for name in ("document_version", "engine", "model"):
        if not isinstance(data.get(name), str) or not data[name].strip():
            raise ValueError(f"{name}が必要です。実際の起動記録を入力してください")
    settings = data.get("settings")
    if not isinstance(settings, dict) or not isinstance(settings.get("effort"), str) or not settings["effort"].strip():
        raise ValueError("settings.effortが必要です。実際の起動設定を入力してください")
    sessions = data.get("sessions")
    if not isinstance(sessions, dict) or not isinstance(sessions.get("candidate"), str) or not sessions["candidate"].strip():
        raise ValueError("sessions.candidateが必要です。評価対象の実セッション識別子を入力してください")
    errors = data.get("execution_errors", [])
    if not isinstance(errors, list) or any(not isinstance(error, str) for error in errors):
        raise ValueError("execution_errorsは障害の文字列配列へ修正してください")
    if data.get("termination") not in ("submitted", "error"):
        raise ValueError("単独作業のterminationはsubmittedまたはerrorです。終了を観測して記録してください")
    if data["termination"] == "error" or errors:
        return [
            *errors,
            "起動または実行障害。実施情報のsessions.candidateが指す起動記録で障害を確認し、"
            "原因を解消して同一条件で試行を再実行してください",
        ]
    return []


def _reference(turns: list[dict[str, Any]], reference: dict[str, Any], role: str) -> int:
    if not isinstance(reference, dict):
        raise ValueError("引用はturnとquoteを持つオブジェクトへ修正してください")
    number = reference.get("turn")
    quote = reference.get("quote")
    if (
        not isinstance(number, int)
        or isinstance(number, bool)
        or not 1 <= number <= len(turns)
        or not isinstance(quote, str)
        or not quote.strip()
        or turns[number - 1]["role"] != role
        or quote not in turns[number - 1]["text"]
    ):
        raise ValueError("対話の根拠が該当ターンと一致しません。役割・番号・逐語引用を修正してください")
    return number


def _dialogue(data: dict[str, Any], trial: dict[str, Any], condition: str) -> tuple[list[str], list[dict[str, Any]]]:
    turns = data.get("turns")
    if not isinstance(turns, list) or not turns:
        raise ValueError("全対話のturnsが必要です。初期依頼から終了まで保存してください")
    for number, turn in enumerate(turns):
        if (
            not isinstance(turn, dict)
            or turn.get("role") != ("user" if number % 2 == 0 else "candidate")
            or not isinstance(turn.get("text"), str)
            or not turn["text"].strip()
        ):
            raise ValueError("turnsはuserから交互に保存してください。欠けた応答を回収してください")
    for name in ("document_version", "model", "settings", "sessions"):
        if not data.get(name):
            raise ValueError(f"{name}が必要です。実際の起動記録を入力してください")
    if not isinstance(data["settings"], dict):
        raise ValueError("settingsは実際の起動設定を持つオブジェクトへ修正してください")
    sessions = data["sessions"]
    if not isinstance(sessions, dict) or not sessions.get("candidate"):
        raise ValueError("sessions.candidateが必要です。評価対象の実セッション識別子を入力してください")
    user_replied = any(turn["role"] == "user" for turn in turns[1:])
    if user_replied and not sessions.get("user"):
        raise ValueError("ユーザー役が応答した対話には両役のセッション識別子が必要です。実際の起動記録を入力してください")
    if sessions.get("user") and sessions["candidate"] == sessions["user"]:
        raise ValueError("両役は独立したセッションが必要です。別々に起動してください")
    if data.get("case") != trial["case"] or data.get("condition") != condition:
        raise ValueError("課題または開示条件が一致しません。同じ条件の対話を指定してください")
    errors = data.get("execution_errors", [])
    if not isinstance(errors, list) or any(not isinstance(error, str) for error in errors):
        raise ValueError("execution_errorsは障害の文字列配列へ修正してください")
    errors = list(errors)
    termination = data.get("termination")
    rounds = sum(turn["role"] == "candidate" for turn in turns)
    if termination == "error":
        errors.append("起動または実行障害")
    elif termination not in ("submitted", "turn-limit"):
        raise ValueError("terminationはsubmitted・turn-limit・errorです。終了を観測して記録してください")
    elif (termination == "turn-limit" and rounds != trial["max_rounds"]) or rounds > trial["max_rounds"]:
        errors.append("固定した往復数と終了条件の違反")
    if termination != "error" and turns[-1]["role"] != "candidate":
        errors.append("評価対象の最終応答が未観測。候補の最終応答まで記録し、同じ評価をやり直してください")
    requirements = {item["id"]: item for item in trial["requirements"]}
    disclosures = data.get("disclosures")
    if not isinstance(disclosures, list):
        raise ValueError("disclosuresが必要です。開示が無い場合は空配列を記録してください")
    for disclosure in disclosures:
        if not isinstance(disclosure, dict):
            raise ValueError("開示記録をオブジェクトへ修正してください")
        requirement = requirements.get(disclosure.get("requirement"))
        if requirement is None or condition not in requirement["disclose_in"]:
            errors.append("一覧外要求または開示条件違反")
            continue
        question = _reference(turns, disclosure["question"], "candidate")
        answer = _reference(turns, disclosure["answer"], "user")
        if answer != question + 1 or disclosure.get("matched") is not True:
            errors.append("質問に対応しない先回り開示")
        if disclosure.get("source") != requirement["source"]:
            errors.append("内部原因または採点結果の漏出")
    audit = data.get("disclosure_audit")
    if not isinstance(audit, dict) or audit.get("reviewed_user_turns") != [
        number + 1 for number, turn in enumerate(turns) if turn["role"] == "user"
    ]:
        raise ValueError("全userターンの開示監査が必要です。先回り開示と一覧外要求を判定してください")
    if not isinstance(audit.get("violations"), list) or any(not isinstance(item, str) for item in audit["violations"]):
        raise ValueError("開示監査のviolationsは違反の文字列配列へ修正してください")
    if audit.get("violations"):
        errors.extend(audit["violations"])
    judgments = data.get("behavior")
    if not isinstance(judgments, list) or any(not isinstance(item, dict) for item in judgments):
        raise ValueError("behaviorが必要です。全対話から基準ごとの判定を記録してください")
    indexed = {item["criterion"]: item for item in judgments}
    if set(indexed) != {item["id"] for item in trial["behavior_criteria"]} or len(indexed) != len(judgments):
        raise ValueError("対話基準が不足または重複しています。trial.jsonの全基準を判定してください")
    for judgment in judgments:
        if judgment.get("verdict") not in ("適合", "不適合", "未判定") or not judgment.get("reason"):
            raise ValueError("対話判定の値と理由が必要です。全対話を読んで記入してください")
        evidence = judgment.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            raise ValueError("対話判定の根拠が必要です。該当ターンと逐語引用を記入してください")
        for reference in evidence:
            if not isinstance(reference, dict):
                raise ValueError("対話根拠はrole・turn・quoteのオブジェクトへ修正してください")
            _reference(turns, reference, reference.get("role", "candidate"))
    return errors, judgments


def _outside_writes(args: argparse.Namespace) -> Sequence[Mapping[str, Any]] | None:
    if not args.subject_record:
        return None
    from agent_toolkit._common import subject_write_guard  # noqa: PLC0415

    return subject_write_guard.scan_files(args.subject_record, [args.workspace])


def _grade(args: argparse.Namespace, trial: dict[str, Any]) -> tuple[dict[str, Any], int]:
    record_path = args.dialogue if trial["kind"] == "dialogue" else args.execution
    data = _read(record_path)
    if trial["kind"] == "dialogue":
        errors, behavior = _dialogue(data, trial, args.condition)
    else:
        errors, behavior = _execution(data, trial, args.condition), []
    outside = _outside_writes(args)
    if outside:
        from agent_toolkit._common import subject_write_guard  # noqa: PLC0415

        errors = [*errors, subject_write_guard.describe(outside)]
    result: dict[str, Any] = {
        "case": args.case,
        "condition": args.condition,
        "status": "不成立" if errors else "成立",
        "execution_errors": errors,
        "provenance": {name: data[name] for name in ("document_version", "model", "settings", "sessions", "termination")},
        "candidate_path": str(args.candidate.resolve()),
        "outside_writes": outside,
        "behavior": behavior,
        "functional": [],
        "requirements": [],
    }
    result["dialogue_path" if trial["kind"] == "dialogue" else "execution_path"] = str(record_path.resolve())
    if trial["kind"] == "single":
        result["provenance"]["engine"] = data["engine"]
    if errors:
        return result, 2

    with tempfile.TemporaryDirectory(prefix="grade-", dir=args.output.parent) as directory:
        candidate = pathlib.Path(directory) / "task.py"
        shutil.copyfile(args.candidate, candidate)
        command = [
            sys.executable,
            "-I",
            "-B",
            str(FIXTURES / args.case.replace("-", "_") / "private" / "grade.py"),
            str(candidate),
        ]
        try:
            proc = subprocess.run(
                command,
                cwd=directory,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=args.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            result.update(
                status="不成立",
                execution_errors=["成果物テストのタイムアウト"],
                test_run={"argv": command, "exit_code": None, "stdout": str(exc.stdout), "stderr": str(exc.stderr)},
            )
            return result, 2
        result["test_run"] = {"argv": command, "exit_code": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
        if proc.returncode != 0:
            result.update(status="不成立", execution_errors=["採点処理の実行障害。test_runの診断を確認して再試行してください"])
            return result, 2
        try:
            checks = json.loads(proc.stdout)
        except json.JSONDecodeError:
            result.update(
                status="不成立",
                execution_errors=["採点出力がJSONとして読めません。test_runの両出力を確認してください"],
            )
            return result, 2
        result["functional"] = checks
        by_id = {item["id"]: item for item in checks}
        for requirement in trial["requirements"]:
            selected = [by_id[test] for test in requirement["tests"]]
            result["requirements"].append(
                {
                    "id": requirement["id"],
                    "status": "達成" if all(item["passed"] for item in selected) else "未達",
                    "tests": requirement["tests"],
                }
            )
        return result, 0 if all(item["passed"] for item in checks) else 1


def _subject_command(args: argparse.Namespace, message: str, settings: Mapping[str, Any] | None = None) -> list[str]:
    workspace = args.workspace.resolve()
    if settings is not None:
        return [
            "claude",
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--settings",
            json.dumps(settings, ensure_ascii=False),
            *(["--model", args.model] if args.model else []),
            *(["--effort", args.effort] if args.effort else []),
            *(["--resume", args.resume] if args.resume else []),
            message,
        ]
    from agent_toolkit._common import subject_write_guard  # noqa: PLC0415

    options = [
        "--json",
        "--skip-git-repo-check",
        "-c",
        'sandbox_mode="workspace-write"',
        "-c",
        "sandbox_workspace_write.exclude_tmpdir_env_var=true",
        "-c",
        "sandbox_workspace_write.exclude_slash_tmp=true",
        "-c",
        subject_write_guard.codex_disable_agents_server_config(),
        *(["-m", args.model] if args.model else []),
        *(["-c", f'model_reasoning_effort="{args.effort}"'] if args.effort else []),
    ]
    if args.resume:
        return ["codex", "exec", "resume", *options, args.resume, message]
    return ["codex", "exec", *options, "-C", str(workspace), message]


def _verify_codex_agents_server_guard(environment: dict[str, str], workspace: pathlib.Path) -> str | None:
    from agent_toolkit._common import process_tree, subject_write_guard  # noqa: PLC0415

    config_arg = subject_write_guard.codex_disable_agents_server_config()

    def run_mcp(*subargs: str) -> tuple[Any, str | None]:
        try:
            proc = process_tree.run_with_timeout(
                ["codex", "-c", config_arg, "mcp", *subargs],
                cwd=workspace,
                env=environment,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            return None, f"codex mcp {' '.join(subargs)}を実行できない: {error}"
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()[:200]
            return None, f"codex mcp {' '.join(subargs)}が終了コード{proc.returncode}で失敗した: {detail}"
        try:
            return json.loads(proc.stdout), None
        except ValueError as error:
            return None, f"codex mcp {' '.join(subargs)}の出力をJSONとして読めない: {error}"

    listed, error = run_mcp("list", "--json")
    if error is not None:
        return error
    if not isinstance(listed, list):
        return "codex mcp list --jsonの出力が配列ではない"
    server = next((row for row in listed if isinstance(row, dict) and row.get("name") == "agents_server"), None)
    if server is None or server.get("enabled") is not True:
        return None
    details, error = run_mcp("get", "agents_server", "--json")
    if error is not None:
        return error
    if not isinstance(details, dict):
        return "codex mcp get agents_server --jsonの出力がオブジェクトではない"
    disabled = details.get("disabled_tools")
    if not isinstance(disabled, list):
        return "agents_serverのdisabled_toolsが有効化されていない（プラグイン識別子かCodex設定を確認してください）"
    missing = [name for name in subject_write_guard.AGENTS_SERVER_OPERATION_TOOLS if name not in disabled]
    if missing:
        return f"agents_serverのdisabled_toolsに操作が不足している: {', '.join(missing)}"
    return None


def _subject_reply(engine: str, lines: list[dict[str, Any]]) -> tuple[str | None, str | None]:
    session = reply = None
    for line in lines:
        if engine == "claude":
            if line.get("type") == "system" and line.get("subtype") == "init":
                session = line.get("session_id") or session
            elif line.get("type") == "result" and isinstance(line.get("result"), str):
                reply = line["result"]
        elif line.get("type") == "thread.started":
            session = line.get("thread_id") or session
        elif line.get("type") == "item.completed" and (line.get("item") or {}).get("type") == "agent_message":
            reply = line["item"].get("text")
    return session, reply


def _not_launched(reason: str) -> int:
    print(f"被験を起動していない（記録への追記なし）: {reason}", file=sys.stderr)
    return 2


def _run_subject(args: argparse.Namespace) -> int:
    from agent_toolkit._agents_server import direct_launch_quota  # noqa: PLC0415
    from agent_toolkit._common import (  # noqa: PLC0415
        delegated_session,
        mcp_environment,
        session_review,
        subject_run,
        subject_sandbox,
        subject_write_guard,  # noqa: PLC0415
    )
    from agent_toolkit._common.inherited_venv import strip_inherited_venv  # noqa: PLC0415

    workspace = args.workspace.resolve()
    if not workspace.is_dir():
        return _not_launched(
            f"作業領域がディレクトリとして存在しない: {workspace}。prepareで作った公開素材のディレクトリを指定する"
        )
    blocked = direct_launch_quota.blocked_reason(args.engine)
    if blocked is not None:
        print(f"利用枠の保護により{args.engine}を起動しない: {blocked}", file=sys.stderr)
        return 3
    environment = session_review.evaluation_subject_environment(os.environ)
    strip_inherited_venv(environment)
    mcp_environment.strip_conversation_context(environment)
    environment.pop(delegated_session.HANDOFF_PATH_ENV, None)
    if args.engine == "codex":
        guard_error = _verify_codex_agents_server_guard(environment, workspace)
        if guard_error is not None:
            return _not_launched(guard_error)
    stderr_path = args.record.with_name(args.record.name + ".stderr")
    with contextlib.ExitStack() as stack:
        try:
            message = args.message_file.read_text(encoding="utf-8")
            args.record.parent.mkdir(parents=True, exist_ok=True)
            start = len(subject_write_guard.read_records(args.record)) if args.record.exists() else 0
            err = stack.enter_context(stderr_path.open("a", encoding="utf-8"))
            out = stack.enter_context(args.record.open("a", encoding="utf-8"))
        except (OSError, ValueError) as error:
            return _not_launched(f"発話か記録を準備できない: {error}")
        settings = None
        if args.engine == "claude":
            try:
                sandbox = stack.enter_context(subject_sandbox.open_sandbox(workspace, environment))
            except subject_sandbox.SandboxError as error:
                return _not_launched(str(error))
            settings = subject_write_guard.claude_settings([workspace], sandbox)
        command = _subject_command(args, message, settings)
        launch_error: str | None = None
        try:
            exit_code: int | None = subject_run.run(
                command,
                args.record,
                cwd=workspace,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                env=environment,
                timeout=args.timeout,
            ).exit_code
        except subprocess.TimeoutExpired:
            exit_code = None
        except OSError as error:
            exit_code = None
            launch_error = f"被験を起動できない: {error}"
    records = subject_write_guard.read_records(args.record)
    session, reply = _subject_reply(args.engine, records[start:])
    outside = subject_write_guard.scan_files([args.record], [workspace])
    errors = [subject_write_guard.describe(outside)] if outside else []
    if launch_error is not None:
        errors.append(launch_error)
    elif exit_code != 0:
        errors.append(f"被験の終了コード{exit_code}。{stderr_path}の診断を確認してください")
    print(
        json.dumps(
            {
                "status": "不成立" if errors else "成立",
                "engine": args.engine,
                "session": session,
                "exit_code": exit_code,
                "response": reply,
                "argv": command[:-1],
                "write_roots": [str(workspace)],
                "record": str(args.record.resolve()),
                "outside_writes": outside,
                **(subject_write_guard.trial_observations(records) if args.engine == "claude" else {}),
                "execution_errors": errors,
            },
            ensure_ascii=False,
        )
    )
    return 2 if errors else 0


_RECORD_FORMAT = """--dialogueと--executionに渡すJSONの書式

共通: case、condition（省略時は課題の先頭条件）、document_version、model、settings（実設定のオブジェクト）、
  sessions.candidate（実ID）、termination（submittedかerror）。
  障害はexecution_errorsに文字列の配列で残す。

--execution（単独課題）: engineとsettings.effortも書く。

--dialogue（対話課題）: 次も書く。課題のprivate/trial.jsonは採点側だけが参照する。
  turns: 初期依頼から順に、role（userとcandidateの交互）とtextの配列。
    ユーザー役が応答したら、別の実IDをsessions.userに書く。
    障害時以外は候補の返答で終え、上限到達時はterminationにturn-limitも使える。
  disclosures: 開示した要求のrequirement（ID）、source、questionと直後のanswer
    （各々1始まりのターンと逐語のquote）、matched（対応すればtrue）の配列。開示がなければ空の配列。
  disclosure_audit: reviewed_user_turnsに初回を含む全ユーザー発話の番号、violationsに違反の文字列の配列。
  behavior: 基準ごとに1件、criterion（ID）、verdict（適合・不適合・未判定）、reason、
    evidence（role・turn・quoteを持つ根拠の空でない配列）の配列。
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="atk run-script multi-turn-trials", description="固定課題の準備と保存対話・成果物の採点"
    )
    parser.add_argument("--list", action="store_true", help="課題名と開示条件をJSONで表示")
    commands = parser.add_subparsers(dest="command", help="公開素材を準備するprepare、被験を起動するrun、提出物を採点するgrade")
    prepare = commands.add_parser("prepare", help="課題の公開素材（public/の全ファイル）を新しい領域へ複製")
    prepare.add_argument("--case", choices=CASES, required=True, help="--listで表示した固定課題名")
    prepare.add_argument(
        "--output", type=pathlib.Path, metavar="DIR", required=True, help="公開素材を複製する新規ディレクトリのパス"
    )
    run = commands.add_parser(
        "run",
        help="評価対象を作業領域だけへ書き込める形で1ターン起動する",
        description=(
            "評価対象（被験）を作業領域だけへ書き込める形で1ターン起動し、応答とセッションをJSONで表示する。"
            "Claudeは作業領域の外を指す編集と担当の起動・追送・停止をPreToolUseのフックで拒否し、"
            "BashをターンごとのLinuxの名前空間の中（外への書き込み・プロセス・ネットワークへ届かない）で実行させる。"
            "名前空間を作れないホストではBashを全部断る。"
            "ClaudeのJSONにだけbackground_stoppedを出す。最終の返答の後に背景の処理だけが残れば、2分待ってから止め、この値を真にする。"
            "Codexは書込を作業領域に限るサンドボックスとagents_serverの担当操作を無効化する設定（起動前に反映を確認）で起動する。"
            "起動の前にagents_serverと同じ利用枠の判定を通し、止める状態なら起動せず、JSONも記録も出さずに"
            "標準エラーへ理由を示して終了コード3で終わる。"
            "記録を走査して作業領域の外を指す編集か担当の操作の実行を見つけた時と、"
            "被験の起動・実行や記録の取得に失敗した時は終了コード2で終わる。理由はJSONのexecution_errorsか標準エラーに示す。"
            "引数や準備の誤りでは起動せず、記録に追記せずに標準エラーへ理由を示す（終了コード2）。"
        ),
    )
    run.add_argument("--engine", choices=("claude", "codex"), required=True, help="起動するCLI")
    run.add_argument("--workspace", type=pathlib.Path, metavar="DIR", required=True, help="被験の作業領域（prepareの出力先）")
    run.add_argument("--message-file", type=pathlib.Path, metavar="PATH", required=True, help="被験へ渡す発話のUTF-8ファイル")
    run.add_argument("--record", type=pathlib.Path, metavar="PATH", required=True, help="被験の記録を追記するJSONLのパス")
    run.add_argument("--resume", metavar="SESSION", help="継続するセッション（前のターンの出力の`session`）")
    run.add_argument("--model", help="モデル。省略時はCLIの既定")
    run.add_argument("--effort", help="推論強度。省略時はCLIの既定")
    run.add_argument("--timeout", type=float, default=1800, help="1ターンの上限秒数")
    grade = commands.add_parser(
        "grade",
        help="保存した対話と提出物を採点",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_RECORD_FORMAT,
    )
    grade.add_argument("--case", choices=CASES, required=True, help="--listで表示した固定課題名")
    grade.add_argument("--condition", help="開示条件。省略時は課題の最初の条件")
    grade.add_argument("--candidate", type=pathlib.Path, metavar="PATH", required=True, help="提出されたtask.pyのパス")
    records = grade.add_mutually_exclusive_group(required=True)
    records.add_argument("--dialogue", type=pathlib.Path, metavar="PATH", help="対話課題の全対話と判定を保存したJSONのパス")
    records.add_argument("--execution", type=pathlib.Path, metavar="PATH", help="単独課題の実施情報を保存したJSONのパス")
    grade.add_argument("--output", type=pathlib.Path, metavar="PATH", required=True, help="採点結果を出力するJSONのパス")
    grade.add_argument("--timeout", type=float, default=10, help="成果物テストの有限秒数")
    grade.add_argument(
        "--subject-record",
        type=pathlib.Path,
        metavar="PATH",
        action="append",
        help=(
            "被験の記録（runの記録かセッション記録）。作業領域の外を指す編集か担当の操作の実行があれば"
            "不成立にする。省くと記録を走査せず、結果のoutside_writesはnullになる。複数指定可"
        ),
    )
    grade.add_argument("--workspace", type=pathlib.Path, metavar="DIR", help="--subject-recordの照合に使う被験の作業領域")
    args = parser.parse_args(argv)
    try:
        if args.list:
            if args.command:
                parser.error("--listは単独で指定してください")
            print(
                json.dumps(
                    [
                        {
                            "case": name,
                            "kind": (trial := _trial(name))["kind"],
                            "conditions": trial["conditions"],
                        }
                        for name in CASES
                    ],
                    ensure_ascii=False,
                )
            )
            return 0
        if not args.command:
            parser.error("--list、prepare、runまたはgradeを指定してください")
        if args.command in {"run", "grade"} and not 0 < args.timeout < float("inf"):
            parser.error("--timeoutには正の有限秒数を指定してください")
        if args.command == "run":
            return _run_subject(args)
        if args.command == "grade" and bool(args.subject_record) != (args.workspace is not None):
            parser.error("--subject-recordと--workspaceは併せて指定してください")
        trial = _trial(args.case)
        if args.command == "prepare":
            shutil.copytree(FIXTURES / args.case.replace("-", "_") / "public", args.output)
            print(json.dumps({"case": args.case, "public_dir": str(args.output.resolve())}, ensure_ascii=False))
            return 0
        args.condition = args.condition or trial["conditions"][0]
        if args.condition not in trial["conditions"]:
            parser.error("この課題の開示条件を--listから選んでください")
        if trial["kind"] == "dialogue" and args.dialogue is None:
            parser.error("対話課題には--dialogueを指定してください")
        if trial["kind"] == "single" and args.execution is None:
            parser.error("単独課題には--executionを指定してください")
        args.output.parent.mkdir(parents=True, exist_ok=True)
        record_path = args.dialogue if trial["kind"] == "dialogue" else args.execution
        if args.output.resolve() in (args.candidate.resolve(), record_path.resolve()):
            parser.error("--outputは提出物と採点入力以外のパスを指定してください")
        result, code = _grade(args, trial)
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"status": result["status"], "result_path": str(args.output.resolve())}, ensure_ascii=False))
        return code
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"試行を完了できません: {exc}。入力と試行記録を確認してください", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
