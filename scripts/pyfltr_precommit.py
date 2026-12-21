"""commitの軽量な静的検査と、初回実行レビュー前の静的検査を扱う。pyfltr: allow-comment"""

import argparse
import ast
import contextlib
import dataclasses
import functools
import hashlib
import importlib.metadata
import io
import json
import os
import pathlib
import shlex
import shutil
import subprocess
import sys
import tomllib
import typing

from agent_toolkit._common.rejection import Check
lazy import _pyfltr_precommit_listing as listing
lazy import pyfltr.verification_sync
lazy import yaml
lazy from agent_toolkit._atk import run_command
lazy from agent_toolkit._common import delegated_session, inherited_venv, json_lines, process_tree
lazy from agent_toolkit._git import command as git_command
lazy from agent_toolkit._testing import pytest_timeout_floor
lazy from pyfltr.command import execution_slot, targets
lazy from pyfltr.comment_check import cli as comment_cli
lazy from pyfltr.config.config import Config, load_config

_QUERY_TIMEOUT_SECONDS = 60
_COLLECT_TIMEOUT_SECONDS = 600
_STATIC_RECORD_ENV = "DOTFILES_PRECOMMIT_STATIC_RECORD"
_VERIFICATION_SKILLS = ".claude/skills/*/SKILL.md"
# pyfltrの結果キャッシュはtextlintの規則パッケージの更新をキーに含まないため、commit時は使わない。  pyfltr: allow-comment
FAST_ARGUMENTS = ("run", "--commands=fast", "--disable=pytest,prek,pre-commit", "--no-cache", "--")
# 既定の-mで外れる印のうち、変わった試験にあれば統合時に実行する印の式。  pyfltr: allow-comment
# live_agentsは実backendを使うため除く。  pyfltr: allow-comment
_MARKED_EXPRESSION = "(browser or perf_controls) and not live_agents"
# atk lane integrateが、失敗後に直した候補の再実行で前回の実行記録（record.json）を渡す環境変数。  pyfltr: allow-comment
_PREVIOUS_RECORD_ENV = "AGENT_TOOLKIT_PREVIOUS_VERIFICATION_RECORD"
_INPUTS_LINE = "統合の検証: 入力の同定値 "
_LINT_REUSED_LINE = "統合の検証: 前回のlintを使う: "
_MARKED_STAGE_LINE = "統合の検証: 印付きの試験の段へ進む"
# 変わると全試験の前提が変わるため、再実行を絞らずに全体を実行するファイル。  pyfltr: allow-comment
_TEST_PREMISE_NAMES = frozenset({"pyproject.toml", "uv.lock", "conftest.py", ".python-version"})
_TEST_PREMISE_PATHS = frozenset(
    {
        "agent-toolkit/agent_toolkit/_testing/pytest_plugin.py",
        "agent-toolkit/agent_toolkit/_testing/browser_evidence.py",
    }
)
# serveの画面のスクリプトが変わったら、模擬DOMで動かすNodeの画面試験を変わった試験と同じく実行する。  pyfltr: allow-comment
# 画面のスクリプトと試験の模擬DOMの食い違いは、importでは選べずpush後のCIで初めて見つかったため。  pyfltr: allow-comment
_SCREEN_SCRIPT_DIRECTORY = "agent-toolkit/agent_toolkit/_atk/serve/static/"
_SCREEN_SCRIPT_RUNNER = "_run_node_ui"
_SCREEN_BROWSER_GROUPS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("agents",), ("browser_agents*_test.py",)),
    (("plans", "app_plans"), ("browser_plans*_test.py",)),
    (("process_loop",), ("browser_process_loop*_test.py",)),
    (("session", "sessions", "app_sessions"), ("browser_session*_test.py",)),
    (("settings", "app_settings"), ("browser_settings*_test.py",)),
    (("usage",), ("browser_usage*_test.py",)),
    (("wi_push",), ("browser_wi*_test.py", "browser_web_push*_test.py")),
    (("wi", "app_wi"), ("browser_wi*_test.py",)),
    (("shell",), ("browser_shell*_test.py", "browser_preload_test.py", "browser_layout_stability_test.py")),
)
# 変更していないファイルとの関係（重複、呼び出し元の型）を見るため、作業ツリー全体へかける検査。  pyfltr: allow-comment
_WHOLE_TREE_LINTERS = ("arid", "ty")
WHOLE_TREE_ENV = "DOTFILES_PYFLTR_WHOLE_TREE"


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
        "--review-static",
        metavar="BASE",
        help=(
            "着手時のコミットからHEADまでに.pyで撤去・改名したPythonの定義名への残った参照の検査"
            "（元の定義を指すと静的に解決できた参照だけで止め、同名の候補は表示して続行する。"
            "実行時に組み立てる名前は解決できない）、変わったファイルのlint、"
            "リポジトリ全体の型検査、横断の不変条件の試験を初回実行レビューの前に実行する。"
        ),
    )
    parser.add_argument(
        "--integration",
        metavar="BASE",
        help=(
            "統合先のコミットからHEADまでに変わったファイルと、変わったモジュールを使う試験（試験の補助モジュールを1段たどる）をlintし、"
            "変わった試験（browser・perf_controlsの印を含む）と常時対象の試験を実行する。"
            f"環境変数{_PREVIOUS_RECORD_ENV}で前回の失敗した実行記録を受けた時は、条件を満たせば試験を"
            "前回の失敗とその後に変わった試験と常時対象に絞る。"
        ),
    )
    parser.add_argument(
        "--verification-manages-slot",
        action="store_true",
        help="atk lane integrateへ、共有実行枠をこのスクリプトが取ることを示す。--integrationと組で指定する。",
    )
    parser.add_argument(
        "--list-checks",
        action="store_true",
        help="--integrationと組で指定し、同じ選択で実行する検査の名前を、検査を起動せずにJSONの配列で出す。",
    )
    parser.add_argument("--comment-check", action="store_true", help="除外設定を適用してコメントだけを検査する。")
    parser.add_argument("--hook", action="store_true", help="prekの入口。変更ファイルの軽量な静的検査を実行する。")
    parser.add_argument(
        "--verification-records",
        action="store_true",
        help="prekの入口。削除を含むステージ済みの変更に当たる形式検証の記録だけを照合する。",
    )
    args = parser.parse_args(argv)
    if args.comment_check:
        if (
            not args.files
            or args.hook
            or args.static_record
            or args.review_static
            or args.integration
            or args.verification_records
            or args.verification_manages_slot
        ):
            parser.error(Check.MISTAKE.explain("--comment-checkには対象パスだけを指定する"))
        config = load_config()
        files = [file for file in args.files if targets.excluded(pathlib.Path(file), config) is None]
        return comment_cli.main(["--", *files]) if files else 0
    if args.verification_records:
        if args.files or args.hook or args.static_record or args.review_static or args.integration:
            parser.error(Check.MISTAKE.explain("--verification-recordsは単独で指定する"))
        return _check_verification_records(_staged_changes())
    base = args.review_static or args.integration
    if sum(value is not None for value in (args.static_record, args.review_static, args.integration)) > 1:
        parser.error(Check.MISTAKE.explain("検証方法を同時に指定できない"))
    if args.verification_manages_slot and args.integration is None:
        parser.error(Check.MISTAKE.explain("--verification-manages-slotは--integrationと組で指定する"))
    if args.list_checks and args.integration is None:
        parser.error(Check.MISTAKE.explain("--list-checksは--integrationと組で指定する"))
    if args.hook and (not args.files or args.static_record is not None or base is not None):
        parser.error(Check.MISTAKE.explain("--hookにはprekの対象パスを指定する"))
    if base is not None and args.files:
        parser.error(Check.MISTAKE.explain("--review-static・--integrationには基点のコミットだけを指定する"))
    if not args.files and base is None:
        parser.error(Check.MISTAKE.explain("検査する変更パスを指定する"))
    pyfltr = shutil.which("pyfltr")
    if pyfltr is None:
        print("pyfltr-precommit: pyfltrが見つからない。`uv sync --frozen`で開発環境を準備する。", file=sys.stderr)
        return 2
    if base is not None:
        label = "統合の検証" if args.integration is not None else "初回実行レビュー前の静的検査"
        try:
            run = functools.partial(
                _run_changed, pathlib.Path.cwd(), pyfltr, base, label=label, tests=args.integration is not None
            )
            return listing.run(run) if args.list_checks else run()
        except (OSError, ValueError, SyntaxError, subprocess.SubprocessError) as exc:
            stderr = exc.stderr if isinstance(exc, subprocess.CalledProcessError) else None
            diagnostic = stderr.decode("utf-8", errors="replace").strip() if isinstance(stderr, bytes) else stderr
            print(f"{label}を実行できない: {diagnostic or exc}", file=sys.stderr)
            print(
                "次の操作: 診断に従い、着手時の基点、作業ツリー、pyfltrの設定・実行環境を確認して再実行する。",
                file=sys.stderr,
            )
            return 2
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
    import _pyfltr_precommit_pipefail  # noqa: PLC0415

    _pyfltr_precommit_pipefail.observe(args.files)
    if (saved := os.environ.get(_STATIC_RECORD_ENV)) is not None and _has_static_result(pyfltr, args.files, saved):
        return 0
    return _run_fast(args.files, env=_static_environment())


def _staged_changes() -> list[str]:
    """ステージ済みの変更パスを、削除と改名の元を含めて返す（prekは削除したパスをhookへ渡さない）。

    pyfltr: allow-comment
    """
    output = git_command.run(
        ["diff", "--cached", "--no-renames", "--name-only", "-z"],
        pathlib.Path.cwd(),
        capture_output=True,
        check=True,
        timeout=_QUERY_TIMEOUT_SECONDS,
    ).stdout
    return [os.fsdecode(name) for name in output.split(b"\0") if name]


def _check_verification_records(files: list[str]) -> int:
    """commitする変更に当たる形式検証のスキルだけ、記録（`verified-digest`）をindexの内容と照合する。

    commitで照合しないと、push後のCIで初めて落ちる。全件を照合すると、統合先の記録が古いだけで
    無関係なcommitまで止めるため、スキル自体か`verifies`に当たるファイル（削除を含む）を含むcommitに限る。
    当たるかの判定はpyfltrの照合と同じ一致判定（`verification_sync.matches_path`）を使う。
    pyfltr: allow-comment
    """
    root = pathlib.Path.cwd()
    staged = {pathlib.Path(name).as_posix() for name in files}
    skills = {
        skill
        for path in root.glob(_VERIFICATION_SKILLS)
        if (skill := path.relative_to(root).as_posix()) in staged or _verifies_any(path, staged)
    }
    if not skills:
        return 0
    try:
        diagnostics = pyfltr.verification_sync.check(root, staged=True)
    except (OSError, subprocess.CalledProcessError) as error:
        print(f"verification-sync: {error}", file=sys.stderr)
        return 1
    failed = [diagnostic for diagnostic in diagnostics if diagnostic.partition(": ")[0] in skills]
    for diagnostic in failed:
        print(f"verification-sync: {diagnostic}", file=sys.stderr)
    if failed:
        print(Check.MISTAKE, file=sys.stderr)
    return 1 if failed else 0


def _verifies_any(skill: pathlib.Path, files: set[str]) -> bool:
    try:
        metadata, _body = pyfltr.verification_sync.parse_frontmatter(skill.read_bytes())
    except OSError, ValueError, yaml.YAMLError:
        return False
    patterns = metadata.get("verifies")
    if not isinstance(patterns, list):
        return False
    return any(
        isinstance(pattern, str) and pattern and pyfltr.verification_sync.matches_path(name, pattern)
        for name in files
        for pattern in patterns
    )


def _run_fast(files: list[str], *, env: dict[str, str] | None = None) -> int:
    entry = pathlib.Path(__file__).with_name("pyfltr_precommit_fast.py")
    # fastサブコマンドは形式検証記録を全件照合する。ここでは軽量コマンドの選定だけを使う。  # pyfltr: allow-comment
    return subprocess.run(
        [sys.executable, str(entry), *FAST_ARGUMENTS, *files],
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
    inherited_venv.strip_distribution_pythonpath(env, keep_under=pathlib.Path.cwd())
    env.pop(_STATIC_RECORD_ENV, None)
    env["PRE_COMMIT"] = "1"
    env.setdefault("PREK_HOOK_STAGE", "pre-commit")
    return env


def _record_static(pyfltr: str, files: list[str], path: pathlib.Path) -> int:
    if not files:
        print("--static-recordには検証する変更パスを指定してください。", file=sys.stderr)
        print(Check.MISTAKE, file=sys.stderr)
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


def _module_name(root: pathlib.Path, relative: str) -> str:
    path = pathlib.PurePosixPath(relative)
    parts = [] if path.name == "__init__.py" else [path.stem]
    directory = root / path.parent
    for name in reversed(path.parent.parts):
        if not (directory / "__init__.py").is_file():
            break
        parts.insert(0, name)
        directory = directory.parent
    return ".".join(parts)


def _imported_names(root: pathlib.Path, relative: str, tree: ast.Module) -> set[str]:
    package = _module_name(root, relative).split(".")[:-1]
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            prefix = package[: len(package) - node.level + 1] if node.level else []
            module = ".".join([*prefix, *(node.module.split(".") if node.module else [])])
            names.add(module)
            names.update(f"{module}.{alias.name}" if module else alias.name for alias in node.names)
    return names


def _used_modules(root: pathlib.Path, relative: str, cache: dict[str, set[str]]) -> set[str]:
    """ファイルが使うモジュール名を返す。

    importに加え、子プロセスへ渡す文字列のコード片のimport、`-m`へ渡す点付きのモジュール名、
    ファイル名で参照して起動する同じディレクトリのスクリプト（とそのimport）を含める。
    pyfltr: allow-comment
    """
    if relative in cache:
        return cache[relative]
    cache[relative] = set()
    try:
        tree = ast.parse((root / relative).read_text(encoding="utf-8"))
    except OSError, UnicodeError, SyntaxError, ValueError:
        return cache[relative]
    names = _imported_names(root, relative, tree)
    scripts: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        value = node.value
        if "import" in value:
            for line in value.splitlines():
                try:
                    names |= _imported_names(root, relative, ast.parse(line.strip()))
                except SyntaxError, ValueError:
                    continue
        elif value.endswith(".py") and "/" not in value and "\\" not in value:
            script = pathlib.PurePosixPath(relative).parent / value
            if (root / script).is_file():
                scripts.append(script.as_posix())
        elif "." in value and all(part.isidentifier() for part in value.split(".")):
            names.add(value)
    for script in scripts:
        names.add(_module_name(root, script))
        names |= _used_modules(root, script, cache)
    cache[relative] = names
    return names


def _is_test_support(relative: str) -> bool:
    path = pathlib.PurePosixPath(relative)
    return "_testing" in path.parts[:-1] or path.name == "conftest.py" or path.name.endswith(("_support.py", "_test.py"))


def _importing_tests(root: pathlib.Path, base: str) -> list[str]:
    """変わったモジュールを使う試験を返す（統合時検証のlintの対象に加える）。

    試験の単位（`_used_modules`）と、試験がimportする試験の補助モジュール（`_testing/`配下、`*_support.py`、
    `*_test.py`、`conftest.py`）の単位を1段だけたどる。本体から本体へはたどらない（全体の試験に近づくため）。
    pyfltr: allow-comment
    """
    changed = git_command.run(
        ["diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", base, "HEAD", "--", "*.py"],
        root,
        capture_output=True,
        check=True,
        timeout=_QUERY_TIMEOUT_SECONDS,
    ).stdout
    modules = {_module_name(root, os.fsdecode(name)) for name in changed.split(b"\0") if name}
    tracked = git_command.run(
        ["ls-files", "-z", "--", "*.py"], root, capture_output=True, check=True, timeout=_QUERY_TIMEOUT_SECONDS
    ).stdout
    relatives = [os.fsdecode(name) for name in tracked.split(b"\0") if name and (root / os.fsdecode(name)).is_file()]
    supports = {_module_name(root, relative): relative for relative in relatives if _is_test_support(relative)}
    cache: dict[str, set[str]] = {}
    selected: list[str] = []
    for relative in relatives:
        if not relative.endswith("_test.py"):
            continue
        used = _used_modules(root, relative, cache)
        path = str(root / relative)
        if _module_name(root, relative) in modules or used & modules:
            selected.append(path)
            continue
        if any(_used_modules(root, supports[name], cache) & modules for name in used if name in supports):
            selected.append(path)
    return selected


def _run_changed(root: pathlib.Path, executable: str, base: str, *, label: str, tests: bool) -> int:
    for comparison in ([], ["--cached", "HEAD"]):
        result = git_command.run(["diff", "--quiet", *comparison, "--"], root, timeout=_QUERY_TIMEOUT_SECONDS)
        if result.returncode == 1:
            raise ValueError(
                Check.MISTAKE.explain("追跡ファイルに未commitの差分がある。検証する対象コミットを確定してから再実行する")
            )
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
    if tests:
        import _pyfltr_precommit_statusline  # noqa: PLC0415
        import verification_records  # noqa: PLC0415

        if listing.active():
            listing.add_preconditions(root, commit, timeout=_QUERY_TIMEOUT_SECONDS)
        elif statusline := _pyfltr_precommit_statusline.check(root, commit, timeout=_QUERY_TIMEOUT_SECONDS):
            return statusline
        elif impact_error := verification_records.check_integration_impact_record(root, commit):
            return impact_error
    changes = git_command.run(
        ["diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", "--diff-filter=AMT", commit, "HEAD", "--"],
        root,
        capture_output=True,
        check=True,
        timeout=_QUERY_TIMEOUT_SECONDS,
    ).stdout
    paths = [str(path) for name in changes.split(b"\0") if name and (path := root / os.fsdecode(name)).is_file()]
    deleted = False
    lint_paths = paths
    if tests:
        # lintはimportで選ぶ試験まで広げ、pytestは変わった試験と常時対象に限る。  pyfltr: allow-comment
        # importで選ぶ試験はpush後のCIが実行する。  pyfltr: allow-comment
        selected = _importing_tests(root, commit)
        lint_paths = [*paths, *(path for path in selected if path not in paths)]
    else:
        import removed_names_check  # noqa: PLC0415

        removed = removed_names_check.check(root, commit)
        if text := removed_names_check.render(removed):
            print(text)
        if removed.blocking:
            return 1
        deleted = bool(
            git_command.run(
                ["diff", "--no-ext-diff", "--no-renames", "--name-only", "--diff-filter=D", commit, "HEAD", "--"],
                root,
                capture_output=True,
                check=True,
                timeout=_QUERY_TIMEOUT_SECONDS,
            ).stdout.strip()
        )
    if not paths and not deleted:
        print(f"{label}: 検査対象の変更ファイルなし")
        if not tests:
            import verification_records  # noqa: PLC0415

            verification_records.record_review_static_for_head(root, commit)
        return 0
    config = load_config(config_dir=root)
    excluded = [name for name, tool in config.commands.items() if tool.type != "linter" and not (tests and name == "pytest")]
    if not tests:
        if (code := _run_review_static(root, executable, excluded, paths, config, label=label)) == 0:
            import verification_records  # noqa: PLC0415

            verification_records.record_review_static_for_head(root, commit)
        return code
    changed_tests = [path for path in paths if path.endswith("_test.py")]
    changed_tests += [path for path in _screen_script_tests(root, paths) if path not in changed_tests]
    print(f"{_INPUTS_LINE}{_inputs_identity()}", flush=True)
    narrowed = _narrowed_tests(root, os.environ.get(_PREVIOUS_RECORD_ENV), label=label)
    # lintとpytestで共有実行枠を待ち直さないよう枠を1回取る。子のpyfltrは祖先の枠を引き継ぐ。  pyfltr: allow-comment
    slot = execution_slot.hold(
        label=label, on_wait=functools.partial(_notify_slot_wait, label), priority=delegated_session.slot_priority(os.environ)
    )
    with contextlib.nullcontext() if listing.active() else slot:
        # 短いlintを先に実行し、失敗したら長いpytestを始めない。  pyfltr: allow-comment
        same_head = narrowed is not None and _previous_head() == _head(root)
        others = [name for name in config.commands if name != "pytest"]
        if same_head:
            print(f"{_LINT_REUSED_LINE}前回と同じHEADのため、前回に成功した検査は実行しない", flush=True)
        else:
            if lint := _run_pyfltr(root, executable, [*excluded, "pytest", *_WHOLE_TREE_LINTERS], lint_paths):
                return lint
            if whole := _run_whole_tree_linters(root, executable, config):
                return whole
        if same_head and narrowed is not None and narrowed.marked:
            return _run_marked_tests(root, executable, others, narrowed.targets, label=label)
        patterns = [] if same_head else config.values.get("pytest-always-targets", [])
        targets = changed_tests if narrowed is None else narrowed.targets
        if code := _run_tests(root, executable, others, targets, patterns, label=label):
            return code
        # 前回がpytestの段で落ちたか、HEADが進んだ時は、印付きの試験は絞らずに選ぶ。  pyfltr: allow-comment
        marked_tests = [*changed_tests, *(path for path in _screen_browser_tests(root, paths) if path not in changed_tests)]
        return _run_marked_tests(root, executable, others, marked_tests, label=label)


def _screen_browser_tests(root: pathlib.Path, paths: list[str]) -> list[str]:
    """変わったファイルにserveの静的資産があれば、対応する実ブラウザー試験のファイルを返す。

    画面固有のスクリプト・CSSは対応するグループの`browser_*_test.py`を選び、共通資産や未知のファイルは全件を選ぶ。
    pyfltr: allow-comment
    """
    directory = root / _SCREEN_SCRIPT_DIRECTORY
    static_files = [pathlib.Path(path) for path in paths if pathlib.Path(path).is_relative_to(directory)]
    if not static_files:
        return []
    serve_dir = directory.parent
    patterns: set[str] = set()
    for path in static_files:
        stem = path.stem
        matched = next(
            (
                globs
                for prefixes, globs in _SCREEN_BROWSER_GROUPS
                if any(stem == p or stem.startswith(p + "_") for p in prefixes)
            ),
            None,
        )
        if matched is None:
            patterns = {"browser_*_test.py"}
            break
        patterns.update(matched)
    found = {str(test_path) for pattern in patterns for test_path in serve_dir.glob(pattern) if test_path.is_file()}
    return sorted(found)


def _screen_script_tests(root: pathlib.Path, paths: list[str]) -> list[str]:
    """変わったファイルにserveの画面のスクリプトがあれば、Nodeの画面試験のファイルを返す。

    pyfltr: allow-comment
    """
    directory = root / _SCREEN_SCRIPT_DIRECTORY
    if not any(pathlib.Path(path).is_relative_to(directory) for path in paths):
        return []
    listed = git_command.run(
        ["grep", "-l", "-F", _SCREEN_SCRIPT_RUNNER, "--", "*_test.py"],
        root,
        capture_output=True,
        timeout=_QUERY_TIMEOUT_SECONDS,
    ).stdout
    return sorted(str(root / os.fsdecode(name)) for name in listed.splitlines() if name)


def _inputs_identity() -> str:
    """HEADの外にあり試験の結果を変えうる入力の同定値を返す。

    pyfltrの全体設定の内容と、pyfltrとPythonのバージョンを含む。
    pyfltr: allow-comment
    """
    from pyfltr.config.model import default_global_config_path  # noqa: PLC0415

    digest = hashlib.sha256()
    config = default_global_config_path()
    try:
        content = config.read_bytes()
    except FileNotFoundError:
        content = b"absent"
    for value in (str(config).encode(), content, importlib.metadata.version("pyfltr2").encode(), sys.version.encode()):
        digest.update(hashlib.sha256(value).digest())
    return "sha256:" + digest.hexdigest()


@dataclasses.dataclass(frozen=True)
class _Narrowed:
    targets: list[str]
    marked: bool
    """前回が印付きの試験の段で落ちた（本体のpytestは成功した）時に真。  pyfltr: allow-comment"""


def _narrowed_tests(root: pathlib.Path, previous: str | None, *, label: str) -> _Narrowed | None:
    """前回の失敗した統合時検証から、今回のpytestへ渡す試験を返す。絞る条件を欠けば理由を示して`None`を返す。

    前回（H1）がlintを通りpytestの試験の失敗だけで終わり、失敗ファイルを取り出せ、HEADの外の入力が同じで、
    H1からHEADまでに試験の前提ファイルが変わっていないときだけ、前回の失敗ファイルとH1から変わった試験を返す。
    HEADがH1から進んでいれば、常時対象の試験は呼び出し側が加える。
    印付きの試験の段で落ちた時は、同じHEADなら呼び出し側がその段の失敗ファイルだけを実行する。
    pyfltr: allow-comment
    """
    if not previous:
        return None
    try:
        record = json.loads(pathlib.Path(previous).read_text(encoding="utf-8"))
        head = record["git_head"]
        output = pathlib.Path(record["stdout_path"]).read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError, KeyError, TypeError) as error:
        return _full_run(label, f"前回の実行記録を読めない（{error}）")
    if not isinstance(head, str) or not head:
        return _full_run(label, "前回の実行記録にHEADが無い")
    failed, detail = _previous_failures(root, output)
    marked = _MARKED_STAGE_LINE in json_lines.split_lines(output)
    if failed is None:
        return _full_run(label, detail)
    ancestor = git_command.run(
        ["merge-base", "--is-ancestor", head, "HEAD"], root, capture_output=True, timeout=_QUERY_TIMEOUT_SECONDS
    )
    if ancestor.returncode != 0:
        return _full_run(label, f"前回のHEAD（{head}）が今のHEADの祖先でない")
    names = [
        os.fsdecode(name)
        for name in git_command.run(
            ["diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", head, "HEAD", "--"],
            root,
            capture_output=True,
            check=True,
            timeout=_QUERY_TIMEOUT_SECONDS,
        ).stdout.split(b"\0")
        if name
    ]
    if premises := [
        name for name in names if pathlib.PurePosixPath(name).name in _TEST_PREMISE_NAMES or name in _TEST_PREMISE_PATHS
    ]:
        return _full_run(label, f"前回から試験の前提ファイルが変わった（{', '.join(premises)}）")
    changed = [str(root / name) for name in names if name.endswith("_test.py") and (root / name).is_file()]
    changed += [path for path in _screen_script_tests(root, [str(root / name) for name in names]) if path not in changed]
    targets = sorted({*failed, *changed})
    print(
        f"{label}: 前回の失敗した実行（{previous}、pyfltrのrun_id {detail}）から再実行を絞る: "
        f"前回の失敗{len(failed)}件と前回から変わった試験{len(changed)}件の計{len(targets)}ファイルを実行する"
    )
    return _Narrowed(targets, marked)


def _previous_head() -> str:
    return json.loads(pathlib.Path(os.environ[_PREVIOUS_RECORD_ENV]).read_text(encoding="utf-8"))["git_head"]


def _full_run(label: str, reason: str) -> None:
    print(f"{label}: 前回の実行から再実行を絞らず、全体を実行する: {reason}")


def _head(root: pathlib.Path) -> str:
    return (
        git_command.run(["rev-parse", "HEAD"], root, capture_output=True, check=True, timeout=_QUERY_TIMEOUT_SECONDS)
        .stdout.strip()
        .decode("ascii")
    )


class _PyfltrRun(typing.TypedDict):
    """前回の標準出力に並ぶpyfltrの1回の実行。各行はpyfltrが定める外部のJSONで、項目を固定しない。  pyfltr: allow-comment"""

    header: dict[str, typing.Any]
    commands: list[dict[str, typing.Any]]
    diagnostics: list[dict[str, typing.Any]]
    summary: dict[str, typing.Any] | None


def _previous_failures(root: pathlib.Path, output: str) -> tuple[set[str] | None, str]:
    """前回の標準出力から失敗した試験ファイルとpytestのrun_idを返す。

    取り出せなければ`None`と理由を返す。
    pyfltr: allow-comment
    """
    lines = json_lines.split_lines(output)
    identity = next((line[len(_INPUTS_LINE) :] for line in lines if line.startswith(_INPUTS_LINE)), None)
    if identity != _inputs_identity():
        return None, "HEADの外の入力（pyfltrの全体設定の内容、pyfltrかPythonのバージョン）が前回と同じと照合できない"
    runs: list[_PyfltrRun] = []
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        if item.get("kind") == "header":
            runs.append({"header": item, "commands": [], "diagnostics": [], "summary": None})
        elif runs and item.get("kind") in {"command", "diagnostic"}:
            (runs[-1]["commands"] if item["kind"] == "command" else runs[-1]["diagnostics"]).append(item)
        elif runs and item.get("kind") == "summary":
            runs[-1]["summary"] = item
    tests_from = next((index for index, run in enumerate(runs) if run["header"].get("commands") == ["pytest"]), len(runs))
    lints, tests = runs[:tests_from], runs[tests_from:]
    pytest_run = tests[-1] if tests else None
    reused = any(line.startswith(_LINT_REUSED_LINE) for line in lines)
    if (
        not (lints or reused)
        or pytest_run is None
        or any("pytest" in lint["header"].get("commands", []) for lint in lints)
        or any(run["header"].get("commands") != ["pytest"] for run in tests)
        or len(tests) > (2 if _MARKED_STAGE_LINE in lines else 1)
    ):
        return None, "前回の出力がlintの実行とpytestの実行で終わっていない"
    if any(not lint["summary"] or lint["summary"].get("exit") != 0 for lint in lints):
        return None, "前回のlintが成功していない"
    if any(not run["summary"] or run["summary"].get("exit") != 0 for run in tests[:-1]):
        return None, "印付きの試験の段の前のpytestが成功していない"
    summary = pytest_run["summary"] or {}
    command = next((item for item in pytest_run["commands"] if item.get("command") == "pytest"), None)
    if (
        summary.get("exit") in {None, 0}
        or summary.get("completion") != "completed"
        or command is None
        or command.get("status") != "failed"
        or command.get("rc") != 1
        or command.get("truncated")
    ):
        return None, "前回のpytestが試験の失敗だけで完了していない（時間切れ・収集の失敗・異常終了・出力の切り詰めを含む）"
    diagnostics = [item for item in pytest_run["diagnostics"] if item.get("command") == "pytest"]
    files = {item.get("file") for item in diagnostics}
    if not files or not all(isinstance(name, str) and name.endswith("_test.py") for name in files):
        return None, "前回の失敗した試験ファイルを取り出せない"
    # 打ち切りで実行されなかった試験は失敗にも差分にも現れないため、上限に達した実行からは絞らない。  pyfltr: allow-comment
    limit = _maxfail(root)
    failures = sum(len(item.get("messages") or [None]) for item in diagnostics)
    if limit is not None and failures >= limit:
        return None, f"前回のpytestが失敗{failures}件で--maxfail={limit}の打ち切りに達した可能性がある"
    failed = {
        str(path if (path := pathlib.Path(name)).is_absolute() else root / path) for name in files if isinstance(name, str)
    }
    return {path for path in failed if pathlib.Path(path).is_file()}, str(pytest_run["header"].get("run_id", "不明"))


def _maxfail(root: pathlib.Path) -> int | None:
    """pytestの設定と環境変数のaddoptsが指定する失敗の上限を返す。指定がなければ`None`。

    pyfltr: allow-comment
    """
    try:
        with (root / "pyproject.toml").open("rb") as stream:
            options = tomllib.load(stream).get("tool", {}).get("pytest", {}).get("ini_options", {}).get("addopts", [])
    except OSError, tomllib.TOMLDecodeError:
        options = []
    tokens = [*(shlex.split(options) if isinstance(options, str) else map(str, options))]
    tokens += shlex.split(os.environ.get("PYTEST_ADDOPTS", ""))
    limit: int | None = None
    for index, token in enumerate(tokens):
        if token in {"-x", "--exitfirst"}:
            limit = 1
        elif token.startswith("--maxfail="):
            limit = int(token.split("=", 1)[1])
        elif token == "--maxfail" and index + 1 < len(tokens):
            limit = int(tokens[index + 1])
    return limit if limit and limit > 0 else None


def _run_review_static(
    root: pathlib.Path, executable: str, excluded: list[str], paths: list[str], config: Config, *, label: str
) -> int:
    """変更ファイルのlintに加え、リポジトリ全体の型検査・重複検査と横断の不変条件の試験を、担当の選択によらず実行する。

    変更ファイルだけの型検査・重複検査は呼び出し側の不整合や変更していないファイルとの重複を拾えず、横断の試験は変更名から
    選ばれないため、push後のCIで初めて落ちていた。統合時検証と同じ常時対象の試験と全体の検査を、初回の実行レビューの前へ前倒しする。
    pyfltr: allow-comment
    """
    with execution_slot.hold(label=label, on_wait=functools.partial(_notify_slot_wait, label)):
        if paths and (lint := _run_pyfltr(root, executable, [*excluded, *_WHOLE_TREE_LINTERS], paths)):
            return lint
        if whole := _run_whole_tree_linters(root, executable, config):
            return whole
        always = _always_tests(root, config.values.get("pytest-always-targets", []))
        selected = _collected_files(root, always, []) if always else set()
        targets = always if selected is None else [path for path in always if path in selected]
        if not targets:
            return 0
        others = [name for name in config.commands if name != "pytest"]
        return _run_pyfltr(root, executable, others, targets, env=_integration_test_environment())


def _run_whole_tree_linters(root: pathlib.Path, executable: str, config: Config) -> int:
    """`_WHOLE_TREE_LINTERS`だけを作業ツリー全体へかける。

    aridは渡されたファイルの間でしか重複を比べず、tyは渡されたファイルだけを検査する。
    変更ファイルに絞ると、変更していないファイルとの重複や呼び出し元の型の不整合をpush後のCIで初めて見つけるため、全体へかける。
    pyfltr: allow-comment
    """
    excluded = [name for name in config.commands if name not in _WHOLE_TREE_LINTERS]
    if os.name == "nt" and pathlib.Path(executable).is_file():
        entry = pathlib.Path(__file__).with_name("pyfltr_precommit_fast.py")
        return _run_pyfltr(
            root,
            str(entry),
            excluded,
            [],
            env={**os.environ, WHOLE_TREE_ENV: "1"},
            prefix=[sys.executable],
        )
    return _run_pyfltr(root, executable, excluded, [])


def _run_tests(
    root: pathlib.Path, executable: str, excluded: list[str], paths: list[str], patterns: list[str], *, label: str
) -> int:
    env = _integration_test_environment()
    always = [path for path in _always_tests(root, patterns) if path not in paths]
    if always and _collected_files(root, always, []):
        # 常時対象の試験が1件でも選ばれればpytestは終了5にならない。  pyfltr: allow-comment
        # マーカー除外の判定を省き、常時対象をpyfltrに加えさせる。  pyfltr: allow-comment
        # 対象が空ならpyfltrは全体を対象にするため、常時対象を明示する。  pyfltr: allow-comment
        if not paths:
            return _run_pyfltr(root, executable, excluded, always, env=env)
        return _run_pyfltr(root, executable, excluded, paths, env=env, always_targets=True)
    candidates = [*(path for path in paths if path.endswith("_test.py")), *always]
    if not candidates:
        print(f"{label}: 実行する試験なし")
        return 0
    deselected = _marker_deselected_tests(root, candidates)
    if not deselected and not always:
        return _run_pyfltr(root, executable, excluded, paths, env=env)
    if deselected:
        print(f"{label}: マーカー除外で試験が全件外れるためpytestへ渡さないファイル: {', '.join(sorted(deselected))}")
    remaining = [path for path in candidates if path not in deselected]
    if not remaining:
        return 0
    return _run_pyfltr(root, executable, excluded, remaining, env=env)


def _run_marked_tests(root: pathlib.Path, executable: str, excluded: list[str], paths: list[str], *, label: str) -> int:
    """既定の`-m`で外れる`browser`・`perf_controls`の試験を、変わった試験にあれば印を含めて実行する。

    importで選ぶ試験の画面試験・性能の試験は、developへのpush後のCIの`browser-e2e`と`perf_controls`が実行する。
    `live_agents`は実backendを使うため実行しない。
    pyfltr: allow-comment
    """
    # 印の名前を本文に含まないファイルは収集しない（収集の所要を、印を持ちうるファイルに限る）。  pyfltr: allow-comment
    tests = [path for path in paths if path.endswith("_test.py") and _mentions_marks(pathlib.Path(path))]
    if not tests:
        return 0
    # 式は収集と実行の両方に使い、実backendの試験を実行しない。  pyfltr: allow-comment
    collected = _collected_files(root, tests, [f"-m={_MARKED_EXPRESSION}"])
    # 収集の失敗（時間切れ・異常終了）は該当なしと区別し、統合時検証の失敗とする。  pyfltr: allow-comment
    if collected is None:
        print(f"{label}: 既定で外れる印（{_MARKED_EXPRESSION}）の試験を収集できなかった: {', '.join(tests)}", file=sys.stderr)
        return 1
    targets = sorted(collected)
    if not targets:
        return 0
    print(f"{label}: 既定で外れる印（{_MARKED_EXPRESSION}）の試験を実行する: {', '.join(targets)}")
    print(_MARKED_STAGE_LINE, flush=True)
    env = _integration_test_environment()
    env["PYTEST_ADDOPTS"] = " ".join(filter(None, [env.get("PYTEST_ADDOPTS", ""), f'"-m={_MARKED_EXPRESSION}"']))
    return _run_pyfltr(root, executable, excluded, targets, env=env, prefix=_network_isolation_prefix())


def _network_isolation_prefix() -> list[str]:
    """画面試験を、ホストのリンク・アドレスの変化が届かないloだけのネットワーク名前空間で起動する前置きを返す。

    Chromiumはホストのネットワークの変化を検知すると読み込み中の要求を`net::ERR_NETWORK_CHANGED`で打ち切る。
    同じホストで他の作業のコンテナがブリッジやvethを増減させると、画面のモジュールの取得が打ち切られて画面が初期化されない。
    名前空間を作れない環境（Linux以外、非特権のユーザー名前空間が無効）では空を返し、今までどおり起動する。
    pyfltr: allow-comment
    """
    if not sys.platform.startswith("linux"):
        return []
    unshare = shutil.which("unshare")
    ip = shutil.which("ip") or next((path for path in ("/usr/sbin/ip", "/sbin/ip") if os.access(path, os.X_OK)), None)
    if unshare is None or ip is None:
        return []
    try:
        probe = process_tree.run_with_timeout(
            [unshare, "-rn", ip, "link", "set", "lo", "up"], capture_output=True, timeout=_QUERY_TIMEOUT_SECONDS
        )
    except OSError, subprocess.SubprocessError:
        return []
    if probe.returncode != 0:
        return []
    return [unshare, "-rn", "sh", "-c", f'{shlex.quote(ip)} link set lo up && exec "$@"', "sh"]


def _mentions_marks(path: pathlib.Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError, UnicodeError:
        return True
    return "browser" in text or "perf_controls" in text


def _notify_slot_wait(label: str, owner: execution_slot.SlotOwner | None) -> None:
    holder = f"（pid {owner.pid}、{owner.cwd}）" if owner is not None else ""
    print(f"{label}: 別の検証が共有実行枠を保持している{holder}。解放を待ってから検査を順に実行する。", file=sys.stderr)


def _always_tests(root: pathlib.Path, patterns: list[str]) -> list[str]:
    if not patterns:
        return []
    listed = git_command.run(
        ["ls-files", "-z", "--", *patterns], root, capture_output=True, check=True, timeout=_QUERY_TIMEOUT_SECONDS
    ).stdout
    return [str(path) for name in listed.split(b"\0") if name and (path := root / os.fsdecode(name)).is_file()]


def _integration_test_environment() -> dict[str, str]:
    env = dict(os.environ)
    inherited_venv.strip_distribution_pythonpath(env, keep_under=pathlib.Path.cwd())
    env.setdefault("PYTEST_TIMEOUT", pytest_timeout_floor.LANE_PYTEST_TIMEOUT)
    return env


def _run_pyfltr(
    root: pathlib.Path,
    executable: str,
    excluded: list[str],
    paths: list[str],
    *,
    env: dict[str, str] | None = None,
    always_targets: bool = False,
    prefix: list[str] | None = None,
) -> int:
    argv = [
        executable,
        "ci",
        "--disable",
        ",".join(excluded),
        *([] if always_targets else ["--no-always-targets"]),
        "--output-format=jsonl",
        "--no-quiet",
        *paths,
    ]
    if listing.active():
        return listing.add_pyfltr(root, argv, excluded, timeout=_QUERY_TIMEOUT_SECONDS)
    return subprocess.run([*(prefix or []), *argv], cwd=root, env=env, check=False).returncode


def _marker_deselected_tests(root: pathlib.Path, paths: list[str]) -> set[str]:
    tests = [path for path in paths if path.endswith("_test.py")]
    if not tests:
        return set()
    selected = _collected_files(root, tests, [])
    unfiltered = _collected_files(root, tests, ["-m="])
    if selected is None or unfiltered is None:
        return set()
    return {path for path in tests if path in unfiltered and path not in selected}


def _collected_files(root: pathlib.Path, tests: list[str], extra: list[str]) -> set[str] | None:
    try:
        result = process_tree.run_with_timeout(
            [sys.executable, "-m", "pytest", "--collect-only", "-q", f"--rootdir={root}", *extra, "--", *tests],
            cwd=root,
            capture_output=True,
            timeout=_COLLECT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return None
    if result.returncode not in {0, 5}:
        return None
    nodes = {line.partition("::")[0] for line in result.stdout.decode(errors="replace").splitlines() if "::" in line}
    return {str(root / node) for node in nodes}


if __name__ == "__main__":
    raise SystemExit(main())
