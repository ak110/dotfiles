"""予定の検証範囲と、保存済みの実行結果を検査する。pyfltr: allow-comment"""

import importlib.util
import json
import os
import pathlib
import shlex
import shutil
import subprocess
import sys
import tomllib
import typing
from collections.abc import Iterable

import check_file_lines
import pyfltr_precommit_archive_input as archive_input
from agent_toolkit._atk import run_command, verification_pyfltr
from agent_toolkit._common.json_lines import split_lines
from agent_toolkit._git import command as git_command
from pyfltr import verification_sync
from verification_targets import (
    browser_scope,
    consumer_tests,
    duplicate_scope,
    integration_scope,
    required_tests,
    uncovered_tests,
)

from pytools._internal import pytest_verification_area
from pytools._internal.common import format_cli_error, run_subprocess
from scripts.verification_browser import check_browser_evidence

_QUERY_TIMEOUT_SECONDS = 60
_SHARDS_SCRIPT = (
    pathlib.Path(__file__).resolve().parents[1]
    / ".claude"
    / "skills"
    / "develop-dotfiles"
    / "scripts"
    / "full_pytest_shards.py"
)
_OVERRIDE_CHECK = "ty"
_INTEGRATION_RESULT = "DOTFILES_INTEGRATION_RESULT "
_INTEGRATION_PYTEST_TIMEOUT = "60"


class Reuse(typing.NamedTuple):
    run_id: str | None
    reason: str


def verify_integration_cross_contracts(pyfltr: str, base: str, evidence: typing.Sequence[pathlib.Path] = ()) -> int:
    root = pathlib.Path.cwd()
    try:
        if not check_browser_evidence(root, base, browser_scope(root, base), evidence):
            return 1
        scope, changed = integration_scope(root, base)
        required = scope.by_command(_OVERRIDE_CHECK)
        if reused := _complete_integration_evidence(root, base, evidence, required):
            print(f"同じ合成候補と基点の横断検証を再利用する: {reused}")
            _report_integration_result(required)
            return 0
        if status := _run_import_check(root):
            return status
        if status := _run_duplicate_check(root, changed):
            return status
        if status := _run_integration_static(pyfltr, root, base, changed):
            return status
        if not required:
            _report_integration_result(required)
            return 0
        remaining = required.copy()
        for path in evidence:
            if proof := _integration_record_run(path, root, pyfltr):
                run_id, docs = proof
                latest = _latest_change_ns(root, excluded=docs)
                if not isinstance(latest, int):
                    continue
                shown = _query_json(pyfltr, root, ["show-run", run_id, "--output-format", "json"])
                if isinstance(shown, str) or not isinstance(meta := shown.get("meta"), dict):
                    continue
                structured = "verification_input" in meta
                if structured and isinstance(
                    archive_input.structured_verification_input(meta["verification_input"], pytest_external=False), str
                ):
                    continue
                for command, paths in list(remaining.items()):
                    if docs is not None and command != _OVERRIDE_CHECK:
                        continue
                    if not _archived_coverage_problem(
                        pyfltr,
                        root,
                        run_id,
                        {command: paths},
                        latest=latest,
                        basetemp=None,
                        builtin_ty=docs is not None,
                        structured=structured,
                    ):
                        print(f"合成候補の{command}にrun {run_id}の成功を再利用する。")
                        del remaining[command]
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"横断試験の範囲または実行情報を取得できない: {exc}", file=sys.stderr)
        return 1
    status = _run_cross_checks(pyfltr, root, remaining) if remaining else 0
    if status == 0:
        _report_integration_result(required)
    return status


def _report_integration_result(checked: dict[str, set[str]]) -> None:
    print(_INTEGRATION_RESULT + json.dumps({name: sorted(paths) for name, paths in checked.items()}, ensure_ascii=False))


def _complete_integration_evidence(
    root: pathlib.Path, base: str, evidence: typing.Sequence[pathlib.Path], required: dict[str, set[str]]
) -> pathlib.Path | None:
    if not evidence or not base or any(char not in "0123456789abcdefABCDEF" for char in base) or len(base) not in (40, 64):
        return None
    command = [
        "uv",
        "run",
        "--frozen",
        "python",
        "scripts/pyfltr_precommit.py",
        "--verification-manages-slot",
        "--integration-cross-contracts",
        base,
    ]
    for path in evidence:
        if not path.is_absolute():
            continue
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            continue
        if isinstance(value, dict) and value.get("argv_digest") == run_command.argv_digest(command):
            report = run_command.reusable_success(path, command, root)
            if report is not None and _integration_config_unchanged(report) and _covers_integration_result(report, required):
                return path
    return None


def _covers_integration_result(report: dict[str, typing.Any], required: dict[str, set[str]]) -> bool:
    try:
        output = pathlib.Path(report["stdout_path"])
        if not output.is_absolute():
            return False
        last = ""
        with output.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if line.strip():
                    last = line
        if not last.startswith(_INTEGRATION_RESULT):
            return False
        covered = json.loads(last.removeprefix(_INTEGRATION_RESULT))
        if not isinstance(covered, dict):
            return False
        return all(
            isinstance(items := covered.get(command), list)
            and all(isinstance(item, str) for item in items)
            and paths.issubset(items)
            for command, paths in required.items()
        )
    except KeyError, OSError, TypeError, ValueError:
        return False


def _integration_config_unchanged(report: dict[str, typing.Any]) -> bool:
    config = pathlib.Path(os.environ.get("PYFLTR_GLOBAL_CONFIG", ""))
    if not config.is_absolute() or not config.is_file():
        return False
    try:
        boundary = archive_input.to_ns(report.get("timing", {}).get("command_started_at"))
        return all(
            max(_upper_bound_ns(stat.st_mtime_ns), _upper_bound_ns(stat.st_ctime_ns)) < boundary
            for stat in (config.lstat(), config.stat())
        )
    except AttributeError, OSError, TypeError, ValueError:
        return False


def _run_duplicate_check(root: pathlib.Path, changed: list[str]) -> int:
    config = root / "pyproject.toml"
    if not config.is_file() or "arid" not in tomllib.loads(config.read_text(encoding="utf-8")).get("tool", {}):
        return 0
    focused, paths = duplicate_scope(root, changed)
    if not focused:
        return 0
    argv = [
        "uv",
        "run",
        "--frozen",
        "arid",
        "--config",
        str(config),
        "--project-root",
        str(root),
        "--format=json",
        *[part for name in focused for part in ("--focus", str(root / name))],
        *[str(root / name) for name in paths],
    ]
    return _run_recorded_check(root, argv, f"重複検査（変更{len(focused)}、対象{len(paths)}）")


def _run_import_check(root: pathlib.Path) -> int:
    config = root / "pyproject.toml"
    if not config.is_file():
        return 0
    commands = tomllib.loads(config.read_text(encoding="utf-8")).get("tool", {}).get("pyfltr", {}).get("custom-commands", {})
    if "check-script-imports" not in commands:
        return 0
    command = commands["check-script-imports"]
    executable = command.get("path") if isinstance(command, dict) else None
    arguments = command.get("args") if isinstance(command, dict) else None
    if not isinstance(executable, str) or not isinstance(arguments, list) or not all(isinstance(arg, str) for arg in arguments):
        raise ValueError("check-script-importsのpathまたはargsが不正です")
    return _run_recorded_check(root, [executable, *arguments], "check-script-imports（全体）")


def _run_recorded_check(root: pathlib.Path, argv: list[str], label: str) -> int:
    record, status, failure = run_command.execute(argv, root, 120, verification=True, capture_inputs=False)
    print(f"合成候補の{label}: {record.get('record_path')}")
    for field, stream in (("stdout_path", sys.stdout), ("stderr_path", sys.stderr)):
        if output := record.get(field):
            stream.write(pathlib.Path(output).read_text(encoding="utf-8", errors="replace"))
    if failure:
        print(failure, file=sys.stderr)
    return status


def _run_integration_static(pyfltr: str, root: pathlib.Path, base: str, changed: list[str]) -> int:
    if errors := verification_sync.check(root, staged=False):
        for error in errors:
            print(f"verification-sync: {error}", file=sys.stderr)
        return 1
    if status := check_file_lines.check_repository(root, integration_base=base):
        return status
    if not changed:
        return 0
    result = subprocess.run(
        [
            pyfltr,
            "run",
            "--no-fix",
            "--no-always-targets",
            "--commands=textlint",
            *[str(root / path) if path.startswith("-") else path for path in changed],
        ],
        cwd=root,
        check=False,
    )
    return result.returncode


def _integration_record_run(path: pathlib.Path, root: pathlib.Path, pyfltr: str) -> tuple[str, frozenset[str] | None] | None:
    try:
        if not path.is_absolute():
            return None
        record = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(record, dict) or "pyfltr_run" not in record:
            return None
        head = git_command.run(
            ["rev-parse", "--verify", "HEAD"], root, capture_output=True, text=True, timeout=_QUERY_TIMEOUT_SECONDS
        )
        if head.returncode:
            return None
        current = head.stdout.strip()
        old = record["git_head"]
        docs: frozenset[str] | None = None
        if old != current:
            docs = _type_check_neutral_docs(root, old, current)
            if docs is None:
                return None
        previous = old if docs is not None else None
        if (
            report := run_command.reusable_pyfltr_run(path, pyfltr, root, equivalent_head=previous)
        ) and _integration_config_unchanged(report):
            with pathlib.Path(report["stdout_path"]).open(encoding="utf-8") as stream:
                header = json.loads(stream.readline())
            if header.get("kind") == "header" and isinstance(run_id := header.get("run_id"), str):
                return run_id, docs
    except OSError, ValueError, KeyError, TypeError, AttributeError:
        return None
    return None


def _type_check_neutral_docs(root: pathlib.Path, old: object, current: str) -> frozenset[str] | None:
    if not isinstance(old, str) or len(old) != len(current) or any(char not in "0123456789abcdef" for char in old):
        return None
    if os.environ.get("PYTHONPATH"):
        return None
    ancestor = git_command.run(["merge-base", "--is-ancestor", old, current], root, timeout=_QUERY_TIMEOUT_SECONDS)
    if ancestor.returncode:
        return None
    changes = git_command.run(
        ["diff", "--raw", "--no-renames", "--no-ext-diff", "-z", old, current],
        root,
        capture_output=True,
        timeout=_QUERY_TIMEOUT_SECONDS,
    )
    if changes.returncode:
        return None
    fields = iter(changes.stdout.rstrip(b"\0").split(b"\0")) if changes.stdout else iter(())
    docs = set()
    for detail, name in zip(fields, fields, strict=True):
        path = os.fsdecode(name)
        if (
            not detail.startswith(b":100644 100644 ")
            or not detail.endswith(b" M")
            or not path.startswith("docs/")
            or not path.endswith(".md")
        ):
            return None
        docs.add(path)
    return frozenset(docs)


def _required_by_command(tests: Iterable[str], typed: Iterable[str]) -> dict[str, set[str]]:
    return {command: paths for command, paths in (("pytest", set(tests)), (_OVERRIDE_CHECK, set(typed))) if paths}


def _succeeded_commands(records: Iterable[dict[str, typing.Any]]) -> set[str]:
    return {record["command"] for record in records if record.get("status") == "succeeded"}


def _run_cross_checks(pyfltr: str, root: pathlib.Path, required: dict[str, set[str]]) -> int:
    targets = sorted(set().union(*required.values()))
    environment = None
    if "pytest" in required:
        environment = os.environ.copy()
        environment.setdefault("PYTEST_TIMEOUT", _INTEGRATION_PYTEST_TIMEOUT)
    result = subprocess.run(
        [
            pyfltr,
            "run",
            "--no-fix",
            f"--commands={','.join(sorted(required))}",
            "--no-always-targets",
            "--no-exclude",
            "--no-quiet",
            "--output-format=jsonl",
            *[str(root / path) if path.startswith("-") else path for path in targets],
        ],
        cwd=root,
        env=environment,
        stdout=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.stdout:
        sys.stdout.write(result.stdout)
    if result.returncode:
        return result.returncode
    try:
        rows = [json.loads(line) for line in split_lines(result.stdout or "")]
        records = [row for row in rows if row.get("kind") == "command"]
        if missing := required.keys() - _succeeded_commands(records):
            raise ValueError(f"必須コマンドの成功がない: {', '.join(sorted(missing))}")
        # 同じ限定runでもpytestはテスト名に合うファイルだけを受け取る。pyfltr: allow-comment
        expected = {"pytest": sum(path.endswith("_test.py") for path in targets), _OVERRIDE_CHECK: len(targets)}
        counts = {row["command"]: row.get("files") for row in records}
        if partial := [command for command in required if counts[command] != expected[command]]:
            raise ValueError(f"必須対象をすべて検査していない: {', '.join(partial)}")
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        print(f"合成候補の横断検証の成功を確認できない: {exc}", file=sys.stderr)
        print("次の操作: 対象パスとツールの除外設定を確認し、同じ候補で横断検証を再実行する。", file=sys.stderr)
        return 1
    return 0


def _archived_coverage_problem(
    pyfltr: str,
    root: pathlib.Path,
    run_id: str,
    required: dict[str, set[str]],
    *,
    latest: int,
    basetemp: pathlib.Path | None,
    builtin_ty: bool = False,
    structured: bool = False,
) -> str:
    if structured:
        return _structured_coverage_problem(
            pyfltr, root, run_id, required, latest=latest, basetemp=basetemp, builtin_ty=builtin_ty
        )
    commands = set(required)
    if basetemp is not None:
        commands.add("pytest")
    if not commands:
        return ""
    detail = _query_json(
        pyfltr, root, ["show-run", run_id, "--output-format", "json", f"--commands={','.join(sorted(commands))}"]
    )
    if isinstance(detail, str):
        return detail
    rows = [detail] if len(commands) == 1 else detail.get("commands")
    if not isinstance(rows, list):
        return "指定runのコマンド別の記録を確認できない"
    records = {
        record["command"]: record
        for row in rows
        if isinstance(row, dict) and isinstance(record := row.get("command"), dict) and isinstance(record.get("command"), str)
    }
    for command in sorted(commands):
        record = records.get(command, {})
        argv, count = record.get("commandline"), record.get("files")
        if (
            record.get("status") != "succeeded"
            or archive_input.to_ns(record.get("launch_boundary_at") or record.get("started_at")) <= latest
            or not isinstance(argv, list)
            or not isinstance(count, int)
            or not 0 < count < len(argv)
            or not all(isinstance(path, str) and not path.startswith("-") for path in argv[-count:])
        ):
            return f"指定runで{command}の実検査対象と成功を確認できない"
        if builtin_ty and (
            command != _OVERRIDE_CHECK
            or not _builtin_ty_input(
                root, typing.cast("list[str]", argv[:-count]), archive_input.to_ns(record.get("started_at"))
            )
        ):
            return "追随前の型検査がMarkdown本文を入力にしないことを確認できない"
        if (
            command == "pytest"
            and basetemp is not None
            and (problem := _archived_basetemp_problem(argv[:-count], record, basetemp))
        ):
            return problem
        # pyfltrはオプションの後へ対象ファイルを追加する。pyfltr: allow-comment
        actual = {(root / path).resolve() for path in argv[-count:]}
        if missing := sorted(path for path in required.get(command, ()) if root / path not in actual):
            return f"指定runの{command}で未検査の必須対象: {', '.join(missing)}"
    return ""


def _structured_coverage_problem(
    pyfltr: str,
    root: pathlib.Path,
    run_id: str,
    required: dict[str, set[str]],
    *,
    latest: int,
    basetemp: pathlib.Path | None,
    builtin_ty: bool = False,
    require_pytest: bool = False,
) -> str:
    commands = set(required)
    if basetemp is not None or require_pytest:
        commands.add("pytest")
    static = sorted(commands - {"pytest"})
    tools: dict[str, object] = {}
    query = ["show-run", run_id, "--output-format=json"]
    if static:
        detail = _query_json(pyfltr, root, [*query, f"--commands={','.join(static)}", "--execution-details"])
        if isinstance(detail, str):
            return detail
        if (
            detail.get("kind") != "static_check_execution"
            or detail.get("run_id") != run_id
            or not archive_input.recorded_cwd_within(root, detail.get("cwd"))
            or not isinstance(value := detail.get("tools"), dict)
        ):
            return "指定runの静的検査の実行単位を確認できない"
        tools = value
    for command in sorted(commands):
        result = _query_json(pyfltr, root, [*query, f"--commands={command}"])
        if isinstance(result, str):
            return result
        record = result.get("command")
        if (
            not isinstance(record, dict)
            or record.get("command") != command
            or record.get("status") != "succeeded"
            or type(record.get("returncode")) is not int
            or record["returncode"] != 0
            or archive_input.to_ns(record.get("launch_boundary_at") or record.get("started_at")) <= latest
        ):
            return f"指定runで{command}の新しい成功を確認できない"
        if builtin_ty and (
            command != _OVERRIDE_CHECK or not _ty_executables_fresh(archive_input.to_ns(record.get("started_at")))
        ):
            return "追随前の型検査がMarkdown本文を入力にしないことを確認できない"
        if command == "pytest":
            actual = archive_input.recorded_pytest_paths(root, record, latest, basetemp, allow_basetemp=require_pytest)
        else:
            tool = tools.get(command)
            actual = (
                archive_input.recorded_static_paths(root, tool, builtin_ty=builtin_ty)
                if (isinstance(tool, dict) and tool.get("command") == command)
                else None
            )
        if not actual:
            return f"指定runで{command}の実検査対象と設定を確認できない"
        if missing := sorted(path for path in required.get(command, ()) if root / path not in actual):
            return f"指定runの{command}で未検査の必須対象: {', '.join(missing)}"
    return ""


def _ty_executables_fresh(started: int) -> bool:
    for command in ("uv", "ty"):
        executable = shutil.which(command)
        if executable is None:
            return False
        try:
            stat = pathlib.Path(executable).stat()
        except OSError:
            return False
        if max(_upper_bound_ns(stat.st_mtime_ns), _upper_bound_ns(stat.st_ctime_ns)) >= started:
            return False
    return True


def _builtin_ty_input(root: pathlib.Path, argv: list[str], started: int) -> bool:
    if argv[:5] != ["uv", "run", "--frozen", "ty", "check"] or not _ty_executables_fresh(started):
        return False
    options = iter(argv[5:])
    for arg in options:
        if arg in {"--python-version", "--output-format", "--error", "--warn", "--ignore"}:
            if not isinstance(value := next(options, None), str) or value.startswith("-"):
                return False
        elif arg == "--extra-search-path":
            if not isinstance(directory := next(options, None), str):
                return False
            path = (root / directory).resolve()
            if not path.is_relative_to(root) or not path.is_dir():
                return False
        elif arg != "--error-on-warning":
            return False
    return True


def _archived_basetemp_problem(argv: list[str], record: dict[str, typing.Any], basetemp: pathlib.Path) -> str:
    try:
        options = argv[argv.index("pytest") + 1 :]
        value = verification_pyfltr.pytest_basetemp(options[:-1] if options[-1:] == ["--tb=short"] else options)
        if (
            value is not None
            and pytest_verification_area.fixtures(value) == basetemp
            and pytest_verification_area.used_during(
                basetemp,
                started_ns=archive_input.to_ns(record.get("started_at")),
                finished_ns=archive_input.to_ns(record.get("finished_at")),
            )
        ):
            return ""
    except (ValueError, TypeError, AttributeError) as exc:
        return f"指定runのpytest専用領域を確認できない: {exc}"
    return "指定runのpytest専用領域が予定と一致しないか、この実行で初期化していない"


def find_reusable_run(
    directory: pathlib.Path,
    pyfltr: str,
    *,
    run_id: str,
    review: object = None,
    base: str | None = None,
    shards: pathlib.Path | None = None,
) -> Reuse:
    toplevel = git_command.run(
        ["-C", str(directory), "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=_QUERY_TIMEOUT_SECONDS
    )
    if toplevel.returncode:
        return Reuse(None, f"作業ツリーを特定できない: {format_cli_error(toplevel)}")
    root = pathlib.Path(toplevel.stdout.rstrip("\n")).resolve()
    # `GIT_INDEX_FILE`を含む環境を引き継ぐため、`git commit <path>`の一時indexとも比べる。  pyfltr: allow-comment
    diff = git_command.run(["-C", str(root), "diff", "--quiet"], capture_output=True, text=True, timeout=_QUERY_TIMEOUT_SECONDS)
    if diff.returncode == 1:
        return Reuse(None, "作業ツリーにindexと異なる変更がある")
    if diff.returncode:
        return Reuse(None, f"作業ツリーとindexを比較できない: {format_cli_error(diff)}")
    cached = git_command.run(
        ["-C", str(root), "diff", "--cached", "--quiet"], capture_output=True, text=True, timeout=_QUERY_TIMEOUT_SECONDS
    )
    if cached.returncode:
        return Reuse(None, "indexにHEADと異なる変更がある")

    latest = _latest_change_ns(root)
    if isinstance(latest, str):
        return Reuse(None, latest)

    version = run_subprocess([pyfltr, "--version"], timeout=_QUERY_TIMEOUT_SECONDS, cwd=root, tag="pyfltr")
    if version is None or version.returncode:
        return Reuse(None, f"pyfltrのバージョンを取得できない: {format_cli_error(version)}")
    shown = _query_json(pyfltr, root, ["show-run", run_id, "--output-format", "json"])
    if isinstance(shown, str):
        return Reuse(None, shown)
    meta = shown.get("meta", {})
    if not isinstance(meta, dict):
        return Reuse(None, "指定runの概要を確認できない")
    cwd = meta.get("cwd")
    archived_argv = meta.get("argv", [])
    if not isinstance(cwd, str) or not cwd or pathlib.Path(cwd).resolve() != root:
        return Reuse(None, "cwdが現在の作業ツリーと一致しない")
    if f"pyfltr {meta.get('version')}" != version.stdout.strip():
        return Reuse(None, "pyfltrのバージョンが現在と一致しない")
    if "verification_input" in meta:
        return _reusable_structured_run(root, pyfltr, run_id, meta, latest=latest, review=review, base=base, shards=shards)
    try:
        basetemp = run_basetemp(archived_argv, disable_pytest=shards is not None)
    except ValueError as exc:
        return Reuse(None, str(exc))
    if basetemp is not None and (meta.get("status") != "completed" or meta.get("exit_code") != 0):
        return Reuse(None, "指定runが成功していないためpytest専用領域の結果を再利用できない")
    if shards is not None:
        if meta.get("status") != "completed" or meta.get("exit_code") != 0:
            return Reuse(None, "指定runが成功していない")
        if archive_input.to_ns(meta.get("started_at")) <= latest:
            return Reuse(None, "現在の内容でpytestが成功した実行が無い")
    else:
        passed = [
            row for row in shown.get("commands", []) if row.get("command") == "pytest" and row.get("status") == "succeeded"
        ]
        if not passed:
            return Reuse(None, "指定runでpytestの成功を確認できない")
        if all(archive_input.to_ns(row.get("launch_boundary_at") or row.get("started_at")) <= latest for row in passed):
            return Reuse(None, "現在の内容でpytestが成功した実行が無い")

    required = required_run_targets(root, archived_argv, review, base=base, pytest_external=shards is not None)
    if isinstance(required, str):
        return Reuse(None, required)
    if shards is not None:
        required = dict(required)
        if problem := _shards_problem(root, shards, archived_argv, required.pop("pytest", set())):
            return Reuse(None, problem)
    if problem := _archived_coverage_problem(pyfltr, root, run_id, required, latest=latest, basetemp=basetemp):
        return Reuse(None, problem)
    return Reuse(run_id, "")


def _reusable_structured_run(
    root: pathlib.Path,
    pyfltr: str,
    run_id: str,
    meta: dict[str, typing.Any],
    *,
    latest: int,
    review: object,
    base: str | None,
    shards: pathlib.Path | None,
) -> Reuse:
    options = archive_input.structured_verification_input(meta["verification_input"], pytest_external=shards is not None)
    if isinstance(options, str):
        return Reuse(None, options)
    area = options.pytest_options[0]
    try:
        basetemp = pytest_verification_area.fixtures(area) if area is not None else None
    except ValueError as exc:
        return Reuse(None, str(exc))
    if (shards is not None or basetemp is not None) and (
        meta.get("status") != "completed" or type(meta.get("exit_code")) is not int or meta["exit_code"] != 0
    ):
        return Reuse(None, "指定runが成功していない")
    if shards is not None and archive_input.to_ns(meta.get("started_at")) <= latest:
        return Reuse(None, "現在の内容で指定runが成功した実行が無い")
    required = _required_verification_targets(
        root, options.mode, options.targets, options.selected, review, base=base, pytest_external=shards is not None
    )
    if isinstance(required, str):
        return Reuse(None, required)
    if shards is not None and (
        problem := _shards_problem(root, shards, [], required.pop("pytest", set()), pytest_options=options.pytest_options)
    ):
        return Reuse(None, problem)
    if problem := _structured_coverage_problem(
        pyfltr, root, run_id, required, latest=latest, basetemp=basetemp, require_pytest=shards is None
    ):
        return Reuse(None, problem)
    return Reuse(run_id, "")


def _latest_change_ns(root: pathlib.Path, *, excluded: frozenset[str] | None = None) -> int | str:
    listed = git_command.run(
        ["-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        capture_output=True,
        timeout=_QUERY_TIMEOUT_SECONDS,
    )
    if listed.returncode:
        return f"ファイル一覧を取得できない: exit {listed.returncode}"
    paths: set[pathlib.Path] = set()
    for name in listed.stdout.split(b"\0"):
        if not name:
            continue
        filename = os.fsdecode(name)
        if excluded is not None and filename in excluded:
            continue
        path = root / filename
        paths.add(path)
    latest = 0
    for path in paths:
        try:
            stat = path.lstat()
            if excluded is not None and path.is_symlink():
                target = path.resolve(strict=True)
                if not target.is_relative_to(root) or any((root / doc).is_relative_to(target) for doc in excluded):
                    return "型検査の参照先が追随差分で変わる"
                linked = target.stat()
                latest = max(latest, _upper_bound_ns(linked.st_mtime_ns), _upper_bound_ns(linked.st_ctime_ns))
        except FileNotFoundError:
            return f"indexにあるファイルが作業ツリーに無い: {path.relative_to(root).as_posix()}"

        latest = max(latest, _upper_bound_ns(stat.st_mtime_ns), _upper_bound_ns(stat.st_ctime_ns))
    return latest


def _upper_bound_ns(timestamp_ns: int) -> int:
    if timestamp_ns % 1_000_000_000:
        return timestamp_ns
    return timestamp_ns + 999_999_999


def _query_json(pyfltr: str, root: pathlib.Path, arguments: list[str]) -> dict[str, typing.Any] | str:
    result = run_subprocess([pyfltr, *arguments], timeout=_QUERY_TIMEOUT_SECONDS, cwd=root, tag="pyfltr")
    if result is None or result.returncode:
        return f"`pyfltr {arguments[0]}`が失敗した: {format_cli_error(result)}"
    try:
        parsed = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        return f"`pyfltr {arguments[0]}`の出力をJSONとして読めない: {exc}"
    if not isinstance(parsed, dict):
        return f"`pyfltr {arguments[0]}`の出力がJSONオブジェクトでない"
    return parsed


def run_basetemp(argv: object, *, disable_pytest: bool = False) -> pathlib.Path | None:
    value = verification_pyfltr.run_options(argv, disable_pytest=disable_pytest).basetemp
    return None if value is None else pytest_verification_area.fixtures(value)


def required_run_targets(
    root: pathlib.Path, argv: list[str], review: object, *, base: str | None = None, pytest_external: bool = False
) -> dict[str, set[str]] | str:
    tokens = iter(argv[1:])
    selected = None
    for token in tokens:
        commands = (
            next(tokens, "") if token == "--commands" else token.partition("=")[2] if token.startswith("--commands=") else None
        )
        if commands is not None:
            selected = set(commands.split(","))
    return _required_verification_targets(
        root, argv[0], _argv_targets(argv), selected, review, base=base, pytest_external=pytest_external
    )


def _required_verification_targets(
    root: pathlib.Path,
    mode: str,
    targets: list[str],
    selected: set[str] | None,
    review: object,
    *,
    base: str | None,
    pytest_external: bool,
) -> dict[str, set[str]] | str:
    if mode == "fast":
        return "実行範囲不足: fastのpytestは不変条件試験だけなので、最終検証にはrunまたはciを使う"
    if selected is not None and "pytest" not in selected and not pytest_external:
        return "argv不適合: --commandsにpytestが含まれていない"
    execution_files = [target for target in targets if target.endswith(".py") or (root / target).is_file()]
    try:
        snapshot = consumer_tests(root, execution_files, base=base)
        required = required_tests(snapshot, review)
    except ValueError as exc:
        return str(exc)
    typed = sorted({row["path"] for row in snapshot.get("type_checks", [])})
    if typed:
        if selected is not None and _OVERRIDE_CHECK not in selected:
            return f"argv不適合: --commandsに{_OVERRIDE_CHECK}が含まれていない"
        if missing := uncovered_tests(root, typed, targets):
            return f"型検査対象の派生クラスが不足: {', '.join(missing)}。予定argvへ追加する"
    if not pytest_external and (missing := uncovered_tests(root, required, targets)):
        return f"利用試験が不足: {', '.join(missing)}。予定argvへ追加する"
    return _required_by_command(required, typed)


def _shards_problem(
    root: pathlib.Path,
    record: pathlib.Path,
    argv: list[str],
    required: set[str],
    *,
    pytest_options: tuple[str | None, int | str | None, int | None] | None = None,
) -> str:
    spec = importlib.util.spec_from_file_location("full_pytest_shards", _SHARDS_SCRIPT)
    if spec is None or spec.loader is None:
        return f"分割実行のスクリプトを読み込めない: {_SHARDS_SCRIPT}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    report = module.recorded_report(root, record.resolve())
    if report.get("status") != "passed":
        detail = {key: value for key, value in report.items() if key not in {"conditions", "collected"} and value}
        return f"分割実行の判定が成功でない: {json.dumps(detail, ensure_ascii=False)}"
    conditions = report["conditions"]
    if conditions["targets_digest"] != run_command.argv_digest([]):
        return "分割実行が全量でない: 対象を限定している"
    if conditions["integration_compatible"] is not True:
        return "分割実行の追加引数が不適合"
    if pytest_options is not None:
        if archive_input.recorded_pytest_options(conditions.get("pytest_options")) != pytest_options:
            return "runのpytest設定が分割実行の追加引数と一致することを確認できない"
    else:
        tokens = iter(argv[1:])
        for token in tokens:
            name, separator, value = token.partition("=")
            if (
                name == "--pytest-args"
                and run_command.argv_digest(shlex.split((value if separator else next(tokens, None)) or ""))
                != conditions["pytest_args_digest"]
            ):
                return "runの--pytest-argsが分割実行の追加引数と一致しない"
    collected = {nodeid.split("::", 1)[0] for nodeid in report["collected"]}
    if missing := sorted(required - collected):
        return f"分割実行で未収集の必須試験: {', '.join(missing)}"
    return ""


def _argv_targets(argv: list[str]) -> list[str]:
    targets: list[str] = []
    tokens = iter(argv[1:])
    for token in tokens:
        if token in verification_pyfltr.NEUTRAL_VALUE_OPTIONS or token == "--pytest-args":
            next(tokens)
        elif not token.startswith("-"):
            targets.append(token)
    return targets
