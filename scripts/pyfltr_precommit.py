"""commitの軽量な静的検査と、統合前の変更範囲の検証を扱う。pyfltr: allow-comment"""

import argparse
import hashlib
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys

from agent_toolkit._atk import run_command
from agent_toolkit._common import process_tree
from agent_toolkit._common.shell_segments import extract_execution_pipelines
from agent_toolkit._common.shell_tokens import strip_redirections
from agent_toolkit._git import command as git_command
from pyfltr_precommit_verification import (
    Reuse,
    find_reusable_run,
    required_run_targets,
    run_basetemp,
    verify_integration_cross_contracts,
)
from verification_targets import browser_scope, consumer_tests
lazy from pyfltr.config.config import load_config

from pytools._internal import pytest_verification_area
from scripts.verification_browser import check_browser_evidence, prepare_browser_evidence

_QUERY_TIMEOUT_SECONDS = 60
_STATIC_RECORD_ENV = "DOTFILES_PRECOMMIT_STATIC_RECORD"
_INTEGRATION_EVIDENCE_ENV = "DOTFILES_INTEGRATION_EVIDENCE"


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
    parser.add_argument("--against", metavar="OID", help="合成候補と比べる統合先の完全OID。比較差分から候補と横断試験を選ぶ。")
    parser.add_argument(
        "--integration-cross-contracts", metavar="OID", help="統合先の完全OIDから必要な横断試験を選び、合成候補で検証する。"
    )
    browser_operation = parser.add_mutually_exclusive_group()
    browser_operation.add_argument("--prepare-browser-evidence", action="store_true", help="必須Chromium試験の証拠索引を作る。")
    browser_operation.add_argument(
        "--check-browser-evidence", action="store_true", help="必須Chromium試験の証拠だけを照合する。"
    )
    parser.add_argument(
        "--integration-evidence",
        action="append",
        default=[],
        type=pathlib.Path,
        metavar="RECORD",
        help=(
            "同じ作業ツリー・環境で実行したChromiumまたはpyfltr run --no-fix --output-format=jsonlの検証記録。"
            "実行時から同じ絶対パスの設定ファイルをPYFLTR_GLOBAL_CONFIGで指定した場合に限り、検証済みコマンドを再利用する。"
            "追随差分がdocs/配下のMarkdown本文だけの場合は組み込みのtyを再利用できる。"
        ),
    )
    parser.add_argument(
        "--review-static",
        metavar="BASE",
        help="着手時のコミットからHEADまでに変わったファイルへ初回実行レビュー前の型・lintを実行する。",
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
        parser.error("--review-staticには着手時のコミットだけを指定する")
    if args.against is not None and not (args.consumer_tests or args.verify_run is not None or args.check_argv is not None):
        parser.error("--againstには--consumer-tests、--verify-run、--check-argvのいずれかを指定する")
    if args.verify_run is not None and args.against is None:
        parser.error("--verify-runには検証対象と比較する統合先の完全OIDを--againstに指定する")
    if args.pytest_shards is not None and args.verify_run is None:
        parser.error("--pytest-shardsは--verify-runと組で指定する")
    if args.verification_manages_slot and args.integration_cross_contracts is None:
        parser.error("--verification-manages-slotは--integration-cross-contractsと組で指定する")
    browser_operation_requested = args.prepare_browser_evidence or args.check_browser_evidence
    if browser_operation_requested and (args.integration_cross_contracts is None or args.integration_evidence):
        parser.error("Chromium証拠の事前操作には統合基点とDOTFILES_INTEGRATION_EVIDENCEを使う")
    if args.integration_evidence and args.integration_cross_contracts is None and args.verify_run is None:
        parser.error("--integration-evidenceは--integration-cross-contractsか--verify-runと組で指定する")
    try:
        review = json.loads(args.consumer_review.read_text(encoding="utf-8")) if args.consumer_review is not None else None
    except (OSError, ValueError) as exc:
        parser.error(
            f"意味判定を取得できない: {exc}\n"
            "次の操作: --consumer-reviewのパス・読取権限・UTF-8 JSONを確認する。"
            f"修正できない場合は`{_consumer_query(args.against)}`で候補を再取得し、"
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
    evidence = args.integration_evidence or [
        pathlib.Path(path) for path in os.environ.get(_INTEGRATION_EVIDENCE_ENV, "").split(os.pathsep) if path
    ]
    if browser_operation_requested:
        root = pathlib.Path.cwd()
        base = args.integration_cross_contracts
        try:
            targets = browser_scope(root, base)
            if args.prepare_browser_evidence:
                return prepare_browser_evidence(root, base, targets, evidence)
            return 0 if check_browser_evidence(root, base, targets, evidence) else 1
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"Chromium証拠の入力を確認できない: {error}", file=sys.stderr)
            return 2
    if args.integration_cross_contracts is not None:
        return verify_integration_cross_contracts(pyfltr, args.integration_cross_contracts, evidence)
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
            root = pathlib.Path.cwd()
            if not check_browser_evidence(root, args.against, browser_scope(root, args.against), evidence):
                return 1
            options = {"base": args.against}
            if args.consumer_review is not None:
                options["review"] = review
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
            raise ValueError("追跡ファイルに未commitの差分がある。初回実行レビューへ渡す対象コミットを確定してから再実行する")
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


def _consumer_query(base: str | None) -> str:
    scope = "--against <同じ比較元の完全OID>" if base is not None else "<変更ファイル...>"
    return f"uv run --frozen python scripts/pyfltr_precommit.py --consumer-tests {scope}"


def _check_planned_argv(value: str, review: object, *, base: str | None = None) -> int:
    try:
        planned = json.loads(value)
        if not isinstance(planned, list) or any(not isinstance(token, str) for token in planned):
            raise ValueError("argvは文字列のJSON配列で指定する")
        try:
            if (basetemp := run_basetemp(planned)) is not None:
                pytest_verification_area.require_unused(basetemp)
        except (ValueError, OSError) as error:
            reason = str(error)
        else:
            scope = required_run_targets(pathlib.Path.cwd(), planned, review, base=base)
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
                f"`{_consumer_query(base)}`で候補を再取得し、全曖昧候補へ根拠付きdecisionsを記録して--consumer-reviewへ渡す。"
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
    print(
        "予定argvと必須試験範囲は適合。実runの成功・pyfltrのバージョン・cwd・HEAD/index・実行後不変は未確認。verify-runで確認する。"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
