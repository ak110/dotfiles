"""commitの軽量な静的検査と、統合前の変更範囲の検証を扱う。pyfltr: allow-comment"""

import argparse
import datetime
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import shlex
import shutil
import subprocess
import sys
import typing
from collections.abc import Iterable

from agent_toolkit._atk import run_command
from agent_toolkit._common import process_tree
from agent_toolkit._common.json_lines import split_lines
from agent_toolkit._common.shell_segments import extract_execution_pipelines
from agent_toolkit._common.shell_tokens import strip_redirections
from agent_toolkit._git import command as git_command
from verification_targets import consumer_tests, cross_scope, required_tests, uncovered_tests
lazy from pyfltr.config.config import load_config

from pytools._internal import pytest_verification_area
from pytools._internal.common import format_cli_error, run_subprocess

_QUERY_TIMEOUT_SECONDS = 60
_EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC)
_REUSABLE_SUBCOMMANDS = frozenset({"run", "ci", "fast"})
_SHARDS_SCRIPT = (
    pathlib.Path(__file__).resolve().parents[1]
    / ".claude"
    / "skills"
    / "develop-dotfiles"
    / "scripts"
    / "full_pytest_shards.py"
)

_OVERRIDE_CHECK = "ty"
_STATIC_RECORD_ENV = "DOTFILES_PRECOMMIT_STATIC_RECORD"
_INTEGRATION_EVIDENCE_ENV = "DOTFILES_INTEGRATION_EVIDENCE"
_NON_NARROWING_FLAGS = frozenset(
    {
        "--no-fix",
        "--ui",
        "--no-ui",
        "--quiet",
        "--no-quiet",
        "-v",
        "--verbose",
        "--exit-zero-even-if-formatted",
        "--fail-fast",
        "--no-cache",
        "--no-exclude",
        "--no-always-targets",
    }
)
# 値を取る引数のうち、試験の対象を変えないもの。`--commands`はpytestの成功を別に確かめるため受け入れる。
_NEUTRAL_VALUE_OPTIONS = frozenset({"--output-format", "--commands"})
# `--pytest-args`のうち、並列数と失敗時の打ち切り数だけを変える引数。統合時の検証値（`-n 2 --maxfail=10`）を受け入れる。
# 打ち切り数は失敗時だけ作用し、pytestの成功を要件とする再利用の判定では対象を狭めない。
_NEUTRAL_PYTEST_OPTIONS = frozenset({"-n", "--numprocesses", "--maxfail"})


def _pytest_basetemp(args: Iterable[str]) -> str | None:
    tokens = iter(args)
    basetemp = None
    for token in tokens:
        name, separator, value = token.partition("=")
        if not separator:
            value = next(tokens, "")
        if name == pytest_verification_area.OPTION and value and basetemp is None:
            basetemp = value
        elif name not in _NEUTRAL_PYTEST_OPTIONS or not (value.isdecimal() or (name != "--maxfail" and value == "auto")):
            raise ValueError("試験範囲を変えない引数と確認できない")
    return basetemp


class Reuse(typing.NamedTuple):
    run_id: str | None
    reason: str


def _early_reader(tokens: tuple[str, ...]) -> str | None:
    if not tokens:
        return None
    name = pathlib.PurePosixPath(tokens[0]).name
    if name == "head":
        return name
    if name != "grep":
        return None
    args = iter(tokens[1:])
    for token in args:
        if token == "--":
            break
        if token in {"--quiet", "--silent", "--max-count"} or token.startswith("--max-count="):
            return name
        if token in {"--regexp", "--file", "--after-context", "--before-context", "--context", "--devices", "--directories"}:
            next(args, None)
        elif token.startswith("-") and not token.startswith("--"):
            letters = token[1:]
            for index, letter in enumerate(letters):
                if letter in "qm":
                    return name
                if letter in "efABCDd":
                    if index == len(letters) - 1:
                        next(args, None)
                    break
    return None


def _pipefail_candidate(source: str) -> str | None:
    if "pipefail" not in source:
        return None
    enabled = False
    for pipeline in extract_execution_pipelines(source, expand_shell=False):
        segments = [strip_redirections(part.tokens) for part in pipeline]
        if len(segments) == 1:
            tokens = segments[0]
            if len(tokens) == 3 and tokens[0] == "set" and tokens[1].endswith("o") and tokens[2] == "pipefail":
                enabled = tokens[1].startswith("-")
        elif enabled:
            for tokens in segments[1:]:
                if reader := _early_reader(tokens):
                    return reader
    return None


def _observe_pipefail(files: list[str]) -> None:
    root = pathlib.Path.cwd().resolve()
    for name in files:
        if not name.endswith((".sh", ".bash", ".sh.tmpl")):
            continue
        try:
            path = (root / name).resolve()
            if not path.is_relative_to(root):
                continue
            reader = _pipefail_candidate(path.read_text(encoding="utf-8"))
        except OSError, UnicodeError:
            continue
        if reader is not None:
            print(
                f"{name}: pipefailと後段{reader}の早期終了が重なる候補。"
                "前段の結果を確認し、必要なら全入力を読むか生成と検索を分ける。",
                file=sys.stderr,
            )


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="*")
    parser.add_argument(
        "--static-record", type=pathlib.Path, help="指定したステージ済み対象の静的検証を実行し、成功記録を作る。"
    )
    parser.add_argument(
        "--verification-manages-slot",
        action="store_true",
        help="横断試験を再実行する時だけ実行枠を取ることを統合側へ示す。",
    )
    parser.add_argument(
        "--consumer-tests", action="store_true", help="HEAD・本文ハッシュと、直接import/意味判定要の根拠付き候補をJSONで返す。"
    )
    parser.add_argument("--consumer-review", type=pathlib.Path, help="現在の候補JSONと根拠付きdecisionsを保持した検証証拠。")
    parser.add_argument("--check-argv", help="予定pyfltr argvのJSON配列を読み取り専用で確認する。run成功の証明ではない。")
    parser.add_argument("--against", metavar="OID", help="合成候補と比べる統合先の完全OID。横断試験の範囲を検査する。")
    parser.add_argument(
        "--integration-cross-contracts", metavar="OID", help="統合先の完全OIDから必要な横断試験を選び、合成候補で検証する。"
    )
    parser.add_argument(
        "--integration-evidence",
        action="append",
        default=[],
        type=pathlib.Path,
        metavar="RECORD",
        help=(
            "同じ作業ツリー・環境でpyfltr run --no-fix --output-format=jsonlを実行した検証記録。"
            "実行時から同じ絶対パスの設定ファイルをPYFLTR_GLOBAL_CONFIGで指定した場合に限り、検証済みコマンドを再利用する。"
            "追随差分がdocs/配下のMarkdown本文だけの場合は組み込みのtyを再利用できる。"
        ),
    )
    parser.add_argument(
        "--review-static",
        metavar="BASE",
        help="着手時の版からHEADまでに変わったファイルへ初回実行レビュー前の型・lintを実行する。",
    )
    parser.add_argument(
        "--verify-run",
        metavar="RUN_ID",
        help="commitせずに、指定した実行が現在のHEADの内容で必要なpytestに成功したかを確かめる。"
        "統合する側が、統合入力の作業ツリーでff統合の前に使う。成立すれば終了0、しなければ終了1。",
    )
    parser.add_argument(
        "--pytest-shards",
        type=pathlib.Path,
        metavar="RECORD_DIR",
        help="--verify-runと組で、pytestを`--disable=pytest`で除いたrunのpytestの成功を、"
        "full_pytest_shards.pyの保存先の判定と現在の入力との一致で確かめる。",
    )
    parser.add_argument("--hook", action="store_true", help="prekの入口。変更ファイルの軽量な静的検査を実行する。")
    args = parser.parse_args(argv)
    modes = (
        args.consumer_tests,
        args.verify_run,
        args.check_argv,
        args.integration_cross_contracts,
        args.static_record,
        args.review_static,
    )
    if sum(mode is not None and mode is not False for mode in modes) > 1:
        parser.error("検証方法を同時に指定できない")
    if args.hook and (not args.files or any(mode is not None and mode is not False for mode in modes)):
        parser.error("--hookにはprekの対象パスを指定する")
    if not args.files and not any(mode is not None and mode is not False for mode in modes):
        parser.error("検査する変更パスを指定する")
    if args.review_static is not None and (args.files or args.consumer_review is not None):
        parser.error("--review-staticには着手時の版だけを指定する")
    if args.against is not None and not (args.consumer_tests or args.verify_run is not None or args.check_argv is not None):
        parser.error("--againstには--consumer-tests、--verify-run、--check-argvのいずれかを指定する")
    if args.pytest_shards is not None and args.verify_run is None:
        parser.error("--pytest-shardsは--verify-runと組で指定する")
    if args.verification_manages_slot and args.integration_cross_contracts is None:
        parser.error("--verification-manages-slotは--integration-cross-contractsと組で指定する")
    if args.integration_evidence and args.integration_cross_contracts is None:
        parser.error("--integration-evidenceは--integration-cross-contractsと組で指定する")
    try:
        review = json.loads(args.consumer_review.read_text(encoding="utf-8")) if args.consumer_review is not None else None
    except (OSError, ValueError) as exc:
        parser.error(
            f"意味判定を取得できない: {exc}\n"
            "次の操作: --consumer-reviewのパス・読取権限・UTF-8 JSONを確認する。"
            "修正できない場合は--consumer-tests <変更ファイル...>で候補を再取得し、"
            "根拠付きdecisionsを記録したJSONのパスを--consumer-reviewへ渡して再実行する。"
        )
    if args.check_argv is not None:
        return _check_planned_argv(args.check_argv, review, base=args.against)
    if args.consumer_tests:
        try:
            print(json.dumps(consumer_tests(pathlib.Path.cwd(), args.files, base=args.against), ensure_ascii=False))
        except (ValueError, OSError, SyntaxError, subprocess.TimeoutExpired) as exc:
            print(f"候補列挙を確認できない: {exc}", file=sys.stderr)
            print(
                "次の操作: 入力パスが実在するか、比較基点から削除されたリポジトリ内のファイルか確認せよ。"
                "取得や読取に失敗した場合は、診断に示したGit状態とファイルの読取権限を確認せよ。"
                "問題を直し、同じ引数で--consumer-testsを再実行せよ。",
                file=sys.stderr,
            )
            return 1
        return 0
    pyfltr = shutil.which("pyfltr")
    if pyfltr is None:
        print("pyfltr-precommit: pyfltrが見つからない。`uv sync --frozen`で開発環境を準備する。", file=sys.stderr)
        return 2
    if args.integration_cross_contracts is not None:
        evidence = args.integration_evidence or [
            pathlib.Path(path) for path in os.environ.get(_INTEGRATION_EVIDENCE_ENV, "").split(os.pathsep) if path
        ]
        return _verify_integration_cross_contracts(pyfltr, args.integration_cross_contracts, evidence)
    if args.review_static is not None:
        try:
            return _run_review_static(pathlib.Path.cwd(), pyfltr, args.review_static)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            stderr = exc.stderr if isinstance(exc, subprocess.CalledProcessError) else None
            diagnostic = stderr.decode("utf-8", errors="replace").strip() if isinstance(stderr, bytes) else stderr
            print(f"初回実行レビュー前の静的検査を実行できない: {diagnostic or exc}", file=sys.stderr)
            print(
                "次の操作: 診断に従い、着手時の基点、作業ツリー、pyfltrの設定・実行環境を確認して再実行する。",
                file=sys.stderr,
            )
            return 2
    if args.verify_run is not None:
        try:
            options = {"review": review} if args.consumer_review is not None else {}
            if args.against is not None:
                options["base"] = args.against
            if args.pytest_shards is not None:
                options["shards"] = args.pytest_shards
            verified = find_reusable_run(pathlib.Path.cwd(), pyfltr, run_id=args.verify_run, **options)
        except (KeyError, TypeError, AttributeError, ValueError, OSError, SyntaxError, subprocess.SubprocessError) as exc:
            verified = Reuse(None, f"判定できない: {type(exc).__name__}: {exc}")
        if verified.run_id is None:
            print(
                f"pyfltr-precommit: run {args.verify_run}は現在のHEADの内容の成功と確かめられない（{verified.reason}）。",
                file=sys.stderr,
            )
            print(
                "次の操作: 対象HEAD、必須のパスとコマンド、除外設定を確認してpyfltr runを成功させる。"
                "その実行IDを--verify-runへ渡せ。"
                + (
                    "分割実行の記録が不足か不一致なら、同じ保存先でfull_pytest_shards.pyを再実行して残りの分割を完了させる。"
                    if args.pytest_shards is not None
                    else ""
                ),
                file=sys.stderr,
            )
            return 1
        if args.pytest_shards is not None:
            print(
                f"pyfltr-precommit: run {args.verify_run}と分割実行{args.pytest_shards}で、"
                "現在のHEADの内容のpytestを含む検証に成功している。"
            )
            return 0
        print(f"pyfltr-precommit: run {args.verify_run}は現在のHEADの内容でpytestに成功している。")
        return 0
    try:
        return _run_precommit(pyfltr, args)
    except process_tree.ReclaimError as error:
        residual = error.retry()
        diagnostic = (
            process_tree.residual_message(residual, context=error.context, retryable=False)
            if residual
            else "事前検査が中断し、再試行で子孫を回収した"
        )
        print(f"pyfltr-precommit: {diagnostic}。回収を確認してから同じ操作を再実行する。", file=sys.stderr)
        return 1


def _run_precommit(pyfltr: str, args: argparse.Namespace) -> int:
    if args.static_record is not None:
        return _record_static(pyfltr, args.files, args.static_record)
    _observe_pipefail(args.files)
    if (saved := os.environ.get(_STATIC_RECORD_ENV)) is not None and _has_static_result(pyfltr, args.files, saved):
        return 0
    return _run_fast(args.files, env=_static_environment())


def _run_fast(files: list[str], *, env: dict[str, str] | None = None) -> int:
    entry = pathlib.Path(__file__).with_name("pyfltr_precommit_fast.py")
    # fastサブコマンドは形式検証記録を全件照合する。ここでは軽量コマンドの選定だけを使う。  # pyfltr: allow-comment
    return subprocess.run(
        [sys.executable, str(entry), "run", "--commands=fast", "--disable=pytest,prek,pre-commit", "--", *files],
        env=env,
        check=False,
    ).returncode


def _static_inputs(pyfltr: str, files: list[str]) -> dict[str, object] | None:
    root = pathlib.Path.cwd()
    env = _static_environment()
    try:
        state = git_command.run(["diff", "--quiet"], cwd=root, timeout=_QUERY_TIMEOUT_SECONDS)
        if state.returncode:
            return None
        tree = git_command.run(["write-tree"], cwd=root, capture_output=True, text=True, timeout=_QUERY_TIMEOUT_SECONDS)
        if tree.returncode:
            return None
        untracked = git_command.run(
            ["ls-files", "-z", "--others", "--exclude-standard"], cwd=root, capture_output=True, timeout=_QUERY_TIMEOUT_SECONDS
        )
        if untracked.returncode or untracked.stdout:
            return None
        attributes = run_command.verification_input_attributes([pyfltr], root)
        if attributes is None:
            return None
        settings = process_tree.run_with_timeout(
            [pyfltr, "config", "list", "--global", "--output-format", "json"],
            cwd=root,
            env=env,
            capture_output=True,
            timeout=_QUERY_TIMEOUT_SECONDS,
        )
        if settings.returncode:
            return None
        conditions = {key: value for key, value in env.items() if key != "GIT_INDEX_FILE"}
        return {
            "tree": tree.stdout.strip(),
            "files": sorted(files),
            "inputs": attributes,
            "global_config": hashlib.sha256(settings.stdout).hexdigest(),
            "conditions": run_command.execution_conditions(conditions),
        }
    except OSError, ValueError, subprocess.SubprocessError:
        return None


def _static_environment() -> dict[str, str]:
    env = dict(os.environ)
    env.pop(_STATIC_RECORD_ENV, None)
    env["PRE_COMMIT"] = "1"
    env.setdefault("PREK_HOOK_STAGE", "pre-commit")
    return env


def _record_static(pyfltr: str, files: list[str], path: pathlib.Path) -> int:
    if not files:
        print("--static-recordには検証する変更パスを指定してください。", file=sys.stderr)
        return 2
    before = _static_inputs(pyfltr, files)
    code = _run_fast(files, env=_static_environment())
    if code:
        return code
    if before is None or before != _static_inputs(pyfltr, files):
        print("静的検証は成功したが再利用条件を確かめられない。commitでは通常どおり検証する。", file=sys.stderr)
        return 0
    try:
        with path.open("x", encoding="utf-8") as stream:
            json.dump(before, stream, ensure_ascii=False)
    except OSError as error:
        print(f"静的検証の記録を保存できない: {error}", file=sys.stderr)
        return 1
    return 0


def _has_static_result(pyfltr: str, files: list[str], saved: str) -> bool:
    path = pathlib.Path(saved)
    if not path.is_absolute():
        return False
    try:
        recorded = json.loads(path.read_text(encoding="utf-8"))
        current = _static_inputs(pyfltr, files)
        matches = current is not None and current == recorded
    except OSError, ValueError:
        return False
    if matches:
        print(f"pyfltr-precommit: 同じ対象の静的検証を再利用する: {path}", file=sys.stderr)
    return matches


def _run_review_static(root: pathlib.Path, executable: str, base: str) -> int:
    for comparison in ([], ["--cached", "HEAD"]):
        result = git_command.run(["diff", "--quiet", *comparison, "--"], root, timeout=_QUERY_TIMEOUT_SECONDS)
        if result.returncode == 1:
            raise ValueError("追跡ファイルに未commitの差分がある。初回実行レビューへ渡す版を確定してから再実行する")
        result.check_returncode()
    commit = (
        git_command.run(
            ["rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}"],
            root,
            capture_output=True,
            check=True,
            timeout=_QUERY_TIMEOUT_SECONDS,
        )
        .stdout.strip()
        .decode("ascii")
    )
    changes = git_command.run(
        ["diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", "--diff-filter=AMT", commit, "HEAD", "--"],
        root,
        capture_output=True,
        check=True,
        timeout=_QUERY_TIMEOUT_SECONDS,
    ).stdout
    paths = [str(path) for name in changes.split(b"\0") if name and (path := root / os.fsdecode(name)).is_file()]
    if not paths:
        print("初回実行レビュー前の静的検査: 検査対象の変更ファイルなし")
        return 0
    config = load_config(config_dir=root)
    excluded = [name for name, tool in config.commands.items() if tool.type != "linter"]
    return subprocess.run(
        [
            executable,
            "ci",
            "--disable",
            ",".join(excluded),
            "--no-always-targets",
            "--output-format=jsonl",
            "--no-quiet",
            *paths,
        ],
        cwd=root,
        check=False,
    ).returncode


def _verify_integration_cross_contracts(pyfltr: str, base: str, evidence: typing.Sequence[pathlib.Path] = ()) -> int:
    root = pathlib.Path.cwd()
    try:
        scope = cross_scope(root, base)
        required = scope.by_command(_OVERRIDE_CHECK)
        if not required:
            return 0
        remaining = required.copy()
        for path in evidence:
            if proof := _integration_record_run(path, root, pyfltr):
                run_id, docs = proof
                latest = _latest_change_ns(root, excluded=docs)
                if not isinstance(latest, int):
                    continue
                for command, paths in list(remaining.items()):
                    if docs is not None and command != _OVERRIDE_CHECK:
                        continue
                    if not _archived_coverage_problem(
                        pyfltr, root, run_id, {command: paths}, latest=latest, basetemp=None, builtin_ty=docs is not None
                    ):
                        print(f"合成候補の{command}にrun {run_id}の成功を再利用する。")
                        del remaining[command]
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"横断試験の範囲または実行情報を取得できない: {exc}", file=sys.stderr)
        return 1
    return _run_cross_checks(pyfltr, root, remaining) if remaining else 0


def _integration_record_run(path: pathlib.Path, root: pathlib.Path, pyfltr: str) -> tuple[str, frozenset[str] | None] | None:
    try:
        if not path.is_absolute():
            return None
        record = json.loads(path.read_text(encoding="utf-8"))
        argv = record["argv"]
        if not isinstance(argv, list) or len(argv) < 2 or not all(isinstance(arg, str) for arg in argv):
            return None
        executable = shutil.which(argv[0])
        if executable is None or pathlib.Path(executable).resolve() != pathlib.Path(pyfltr).resolve() or argv[1] != "run":
            return None
        if "--no-fix" not in argv or "--output-format=jsonl" not in argv or _run_basetemp(argv[1:]) is not None:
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
        if report := run_command.reusable_success(path, argv, root, equivalent_head=previous):
            global_config = pathlib.Path(os.environ.get("PYFLTR_GLOBAL_CONFIG", ""))
            if not global_config.is_absolute() or not global_config.is_file():
                return None
            boundary = _to_ns(report.get("timing", {}).get("command_started_at"))
            for stat in (global_config.lstat(), global_config.stat()):
                if max(_upper_bound_ns(stat.st_mtime_ns), _upper_bound_ns(stat.st_ctime_ns)) >= boundary:
                    return None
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
) -> str:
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
            or _to_ns(record.get("launch_boundary_at") or record.get("started_at")) <= latest
            or not isinstance(argv, list)
            or not isinstance(count, int)
            or not 0 < count < len(argv)
            or not all(isinstance(path, str) and not path.startswith("-") for path in argv[-count:])
        ):
            return f"指定runで{command}の実検査対象と成功を確認できない"
        if builtin_ty and (
            command != _OVERRIDE_CHECK
            or not _builtin_ty_input(root, typing.cast("list[str]", argv[:-count]), _to_ns(record.get("started_at")))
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


def _builtin_ty_input(root: pathlib.Path, argv: list[str], started: int) -> bool:
    if argv[:5] != ["uv", "run", "--frozen", "ty", "check"]:
        return False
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
        value = _pytest_basetemp(options[:-1] if options[-1:] == ["--tb=short"] else options)
        if (
            value is not None
            and pytest_verification_area.fixtures(value) == basetemp
            and pytest_verification_area.used_during(
                basetemp, started_ns=_to_ns(record.get("started_at")), finished_ns=_to_ns(record.get("finished_at"))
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
    # `GIT_INDEX_FILE`を含む環境を引き継ぐため、`git commit <path>`の一時indexとも比べる。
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
        return Reuse(None, f"pyfltrの版を取得できない: {format_cli_error(version)}")
    shown = _query_json(pyfltr, root, ["show-run", run_id, "--output-format", "json"])
    if isinstance(shown, str):
        return Reuse(None, shown)
    meta = shown.get("meta", {})
    cwd = meta.get("cwd")
    archived_argv = meta.get("argv", [])
    if not isinstance(cwd, str) or not cwd or pathlib.Path(cwd).resolve() != root:
        return Reuse(None, "cwdが現在の作業ツリーと一致しない")
    if f"pyfltr {meta.get('version')}" != version.stdout.strip():
        return Reuse(None, "pyfltrの版が現在と一致しない")
    try:
        basetemp = _run_basetemp(archived_argv, disable_pytest=shards is not None)
    except ValueError as exc:
        return Reuse(None, str(exc))
    if basetemp is not None and (meta.get("status") != "completed" or meta.get("exit_code") != 0):
        return Reuse(None, "指定runが成功していないためpytest専用領域の結果を再利用できない")
    if shards is not None:
        if meta.get("status") != "completed" or meta.get("exit_code") != 0:
            return Reuse(None, "指定runが成功していない")
        if _to_ns(meta.get("started_at")) <= latest:
            return Reuse(None, "現在の内容でpytestが成功した実行が無い")
    else:
        passed = [
            row for row in shown.get("commands", []) if row.get("command") == "pytest" and row.get("status") == "succeeded"
        ]
        if not passed:
            return Reuse(None, "指定runでpytestの成功を確認できない")
        if all(_to_ns(row.get("launch_boundary_at") or row.get("started_at")) <= latest for row in passed):
            return Reuse(None, "現在の内容でpytestが成功した実行が無い")

    required = _required_run_targets(root, archived_argv, review, base=base, pytest_external=shards is not None)
    if isinstance(required, str):
        return Reuse(None, required)
    if shards is not None:
        required = dict(required)
        if problem := _shards_problem(root, shards, archived_argv, required.pop("pytest", set())):
            return Reuse(None, problem)
    if problem := _archived_coverage_problem(pyfltr, root, run_id, required, latest=latest, basetemp=basetemp):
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


def _run_basetemp(argv: object, *, disable_pytest: bool = False) -> pathlib.Path | None:
    if not isinstance(argv, list) or any(not isinstance(token, str) for token in argv):
        raise ValueError("argvが文字列配列でない")
    if not argv or argv[0] not in _REUSABLE_SUBCOMMANDS:
        raise ValueError("argvの先頭はrun、ci、fastのいずれかにする")
    pytest_args = None
    tokens = iter(argv[1:])
    for token in tokens:
        if token in _NON_NARROWING_FLAGS:
            continue
        if token in _NEUTRAL_VALUE_OPTIONS:
            if next(tokens, None) is None:
                raise ValueError(f"argv不適合: {token}の値が無い")
            continue
        if token.split("=", 1)[0] in _NEUTRAL_VALUE_OPTIONS and "=" in token:
            continue
        if disable_pytest and token == "--disable=pytest":
            continue
        name, separator, value = token.partition("=")
        if name == "--pytest-args":
            if pytest_args is not None:
                raise ValueError("argv不適合: --pytest-argsは1回だけ指定する")
            pytest_args = value if separator else next(tokens, None)
            if pytest_args is None:
                raise ValueError("argv不適合: --pytest-argsの値が無い")
            continue
        if token.startswith("-"):
            raise ValueError(f"argv不適合: {token}は試験範囲を変えない引数と確認できない")
    try:
        value = _pytest_basetemp(shlex.split(pytest_args or ""))
    except ValueError as error:
        raise ValueError(f"argv不適合: --pytest-args={pytest_args}: {error}") from error
    return None if value is None else pytest_verification_area.fixtures(value)


def _required_run_targets(
    root: pathlib.Path, argv: list[str], review: object, *, base: str | None = None, pytest_external: bool = False
) -> dict[str, set[str]] | str:
    if argv[0] == "fast":
        return "実行範囲不足: fastのpytestは不変条件試験だけなので、最終検証にはrunまたはciを使う"
    tokens = iter(argv[1:])
    selected = None
    for token in tokens:
        commands = (
            next(tokens, "") if token == "--commands" else token.partition("=")[2] if token.startswith("--commands=") else None
        )
        if commands is not None:
            selected = set(commands.split(","))
    if selected is not None and "pytest" not in selected and not pytest_external:
        return "argv不適合: --commandsにpytestが含まれていない"
    targets = _argv_targets(argv)
    sources = [target for target in targets if target.endswith(".py") or (root / target).is_file()]
    try:
        snapshot = consumer_tests(root, sources, base=base)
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


def _shards_problem(root: pathlib.Path, record: pathlib.Path, argv: list[str], required: set[str]) -> str:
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
    if conditions["targets"]:
        return "分割実行が全量でない: 対象を限定している"
    try:
        if _pytest_basetemp(conditions["pytest_args"]) is not None:
            raise ValueError("--basetempは分割実行では使わない")
    except ValueError as error:
        return f"分割実行の追加引数が不適合: {shlex.join(conditions['pytest_args'])}: {error}"
    tokens = iter(argv[1:])
    for token in tokens:
        name, separator, value = token.partition("=")
        if (
            name == "--pytest-args"
            and shlex.split((value if separator else next(tokens, None)) or "") != conditions["pytest_args"]
        ):
            return "runの--pytest-argsが分割実行の追加引数と一致しない"
    collected = {nodeid.split("::", 1)[0] for nodeid in report["collected"]}
    if missing := sorted(required - collected):
        return f"分割実行で未収集の必須試験: {', '.join(missing)}"
    return ""


def _check_planned_argv(value: str, review: object, *, base: str | None = None) -> int:
    try:
        planned = json.loads(value)
        if not isinstance(planned, list) or any(not isinstance(token, str) for token in planned):
            raise ValueError("argvは文字列のJSON配列で指定する")
        try:
            if (basetemp := _run_basetemp(planned)) is not None:
                pytest_verification_area.require_unused(basetemp)
        except (ValueError, OSError) as error:
            reason = str(error)
        else:
            scope = _required_run_targets(pathlib.Path.cwd(), planned, review, base=base)
            reason = scope if isinstance(scope, str) else ""
    except (ValueError, OSError, SyntaxError, subprocess.TimeoutExpired) as exc:
        print(f"事前確認を確定できない: {exc}", file=sys.stderr)
        print(
            "次の操作: `uv run --frozen python scripts/pyfltr_precommit.py --help`で公開入力を確認し、"
            "予定argvのJSONと対象パスを修正して再実行する。",
            file=sys.stderr,
        )
        return 2
    if reason:
        print(reason, file=sys.stderr)
        if "判定" in reason or "曖昧候補" in reason:
            action = (
                "`uv run --frozen python scripts/pyfltr_precommit.py --consumer-tests <変更ファイル...>`で候補を再取得し、"
                "現行HEADの全曖昧候補へ根拠付きdecisionsを記録して--consumer-reviewへ渡す。"
            )
        elif reason.startswith("argv不適合: --commands"):
            action = "表示した必須コマンドを--commandsへ加え、run/ciの予定argvを--check-argvへ再度渡す。"
        elif reason.startswith("--basetemp"):
            action = (
                "現在のセッションのmanaged-temp直下に空のpytest-verification-*を作り、その直下のfixturesを1回だけ指定する。"
            )
        elif reason.startswith("argv不適合:"):
            action = "表示した未確認の追加オプションを予定argvから外し、pytestを含むrun/ciの予定argvを--check-argvへ再度渡す。"
        else:
            action = "表示した必要試験と対象パスを予定argvへ加え、run/ciを使って--check-argvを再実行する。"
        print(f"次の操作: {action}", file=sys.stderr)
        return 1
    print("予定argvと必須試験範囲は適合。実runの成功・版・cwd・HEAD/index・実行後不変は未確認。verify-runで確認する。")
    return 0


def _argv_targets(argv: list[str]) -> list[str]:
    targets: list[str] = []
    tokens = iter(argv[1:])
    for token in tokens:
        if token in _NEUTRAL_VALUE_OPTIONS or token == "--pytest-args":
            next(tokens)
        elif not token.startswith("-"):
            targets.append(token)
    return targets


def _to_ns(value: typing.Any) -> int:
    if not isinstance(value, str):
        return -1
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        return -1
    if parsed.tzinfo is None:
        return -1
    return (parsed - _EPOCH) // datetime.timedelta(microseconds=1) * 1_000


if __name__ == "__main__":
    raise SystemExit(main())
