"""commitの軽量な静的検査と、初回実行レビュー前の静的検査を扱う。pyfltr: allow-comment"""

import argparse
import contextlib
import functools
import io
import json
import os
import pathlib
import shlex
import shutil
import subprocess
import sys

from agent_toolkit._common.rejection import Check
lazy import _pyfltr_precommit_listing as listing
lazy import _pyfltr_precommit_rerun as rerun
lazy import _pyfltr_precommit_selection as selection
lazy import _pyfltr_precommit_static as static_record
lazy import pyfltr.verification_sync
lazy import yaml
lazy from agent_toolkit._common import delegated_session, inherited_venv, process_tree
lazy from agent_toolkit._git import command as git_command
lazy from agent_toolkit._testing import pytest_timeout_floor
lazy from pyfltr.command import execution_slot, targets
lazy from pyfltr.comment_check import cli as comment_cli
lazy from pyfltr.config.config import Config, load_config

_QUERY_TIMEOUT_SECONDS = 60
_COLLECT_TIMEOUT_SECONDS = 600
_VERIFICATION_SKILLS = ".claude/skills/*/SKILL.md"
# pyfltrの結果キャッシュはtextlintの規則パッケージの更新をキーに含まないため、commit時は使わない。  pyfltr: allow-comment
FAST_ARGUMENTS = ("run", "--commands=fast", "--disable=pytest,prek,pre-commit", "--no-cache", "--")
# 既定の-mで外れる印のうち、変わった試験にあれば統合時に実行する印の式。  pyfltr: allow-comment
# live_agentsは実backendを使うため除く。  pyfltr: allow-comment
_MARKED_EXPRESSION = "(browser or perf_controls) and not live_agents"
# 候補のCIが`browser`・`perf_controls`の印の試験を実行する場所。ほかの場所の試験はどのjobも実行しない。  pyfltr: allow-comment
_CI_MARKED_TESTS = ("agent-toolkit/agent_toolkit/_atk/serve/", "agent-toolkit/agent_toolkit/perf_regression_controls_test.py")
# 変更していないファイルとの関係（重複、呼び出し元の型）を見るため、作業ツリー全体へかける検査。  pyfltr: allow-comment
_WHOLE_TREE_LINTERS = ("arid", "ty")
WHOLE_TREE_ENV = "DOTFILES_PYFLTR_WHOLE_TREE"
_FAST_ENTRY = str(pathlib.Path(__file__).with_name("pyfltr_precommit_fast.py"))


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
            f"環境変数{rerun.PREVIOUS_RECORD_ENV}で前回の失敗した実行記録を受けた時は、条件を満たせば試験を"
            "前回の失敗とその後に変わった試験と常時対象に絞る。"
            "HEADそのものが候補のCI全体に成功し、統合先を含み、未commitの変更が無い時は、"
            "statuslineの版の検査と、CIが実行しない印付きの試験の変更だけを確かめる。"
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
    if (saved := os.environ.get(static_record.STATIC_RECORD_ENV)) is not None and static_record.has_static_result(
        pyfltr, args.files, saved
    ):
        return 0
    return _run_fast(args.files, env=static_record.static_environment())


def _staged_changes() -> list[str]:
    """ステージ済みの変更パスを、削除と改名の元を含めて返す（prekは削除したパスをhookへ渡さない）。

    pyfltr: allow-comment
    """
    output = git_command.run(
        ["diff", "--cached", "--no-renames", "--name-only", "-z"],
        pathlib.Path.cwd(),
        env=os.environ,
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


def _record_static(pyfltr: str, files: list[str], path: pathlib.Path) -> int:
    if not files:
        print("--static-recordには検証する変更パスを指定してください。", file=sys.stderr)
        print(Check.MISTAKE, file=sys.stderr)
        return 2
    before = static_record.static_inputs(pyfltr, files)
    code = _run_fast(files, env=static_record.static_environment())
    if code:
        return code
    if before is None or before != static_record.static_inputs(pyfltr, files):
        print("静的検証は成功したが再利用条件を確かめられない。commitでは通常どおり検証する。", file=sys.stderr)
        return 0
    try:
        with path.open("x", encoding="utf-8") as stream:
            json.dump(before, stream, ensure_ascii=False)
    except OSError as error:
        print(f"静的検証の記録を保存できない: {error}", file=sys.stderr)
        return 1
    return 0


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
    ci_record = None
    if tests:
        import _pyfltr_precommit_statusline  # noqa: PLC0415
        import verification_records  # noqa: PLC0415

        ci_record = verification_records.exact_ci_record(root, commit)
        if listing.active():
            listing.add_preconditions(root, commit, ci_passed=ci_record is not None, timeout=_QUERY_TIMEOUT_SECONDS)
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
    if ci_record is not None:
        print(f"{label}: HEADは候補のCI全体に成功済みのため、CIが実行した検査を省く（成功記録: {ci_record}）", flush=True)
        return _run_tests_outside_ci(root, executable, paths, label=label)
    deleted = False
    lint_paths = paths
    if tests:
        # lintはimportで選ぶ試験まで広げ、pytestは変わった試験と常時対象に限る。  pyfltr: allow-comment
        # importで選ぶ試験はpush後のCIが実行する。  pyfltr: allow-comment
        selected = selection.importing_tests(root, commit)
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
    changed_tests += [path for path in selection.screen_script_tests(root, paths) if path not in changed_tests]
    print(f"{rerun.INPUTS_LINE}{rerun.inputs_identity()}", flush=True)
    narrowed = rerun.narrowed_tests(root, os.environ.get(rerun.PREVIOUS_RECORD_ENV), label=label)
    # lintとpytestで共有実行枠を待ち直さないよう枠を1回取る。子のpyfltrは祖先の枠を引き継ぐ。  pyfltr: allow-comment
    with _integration_slot(label):
        # 短いlintを先に実行し、失敗したら長いpytestを始めない。  pyfltr: allow-comment
        same_head = narrowed is not None and rerun.previous_head() == rerun.head(root)
        others = [name for name in config.commands if name != "pytest"]
        if same_head:
            print(f"{rerun.LINT_REUSED_LINE}前回と同じHEADのため、前回に成功した検査は実行しない", flush=True)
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
        marked_tests = [
            *changed_tests,
            *(path for path in selection.screen_browser_tests(root, paths) if path not in changed_tests),
        ]
        return _run_marked_tests(root, executable, others, marked_tests, label=label)


def _integration_slot(label: str) -> contextlib.AbstractContextManager[object]:
    if listing.active():
        return contextlib.nullcontext()
    return execution_slot.hold(
        label=label, on_wait=functools.partial(_notify_slot_wait, label), priority=delegated_session.slot_priority(os.environ)
    )


def _run_tests_outside_ci(root: pathlib.Path, executable: str, paths: list[str], *, label: str) -> int:
    """候補のCIに成功したHEADで、変わった試験のうちCIが実行しない印付きの試験だけを実行する。  pyfltr: allow-comment"""
    outside = [path for path in paths if not pathlib.Path(path).relative_to(root).as_posix().startswith(_CI_MARKED_TESTS)]
    # 印の名前を本文に含むだけの試験の変更で共有枠を待たないよう、該当する試験がある時だけ枠を取る。  pyfltr: allow-comment
    if not (targets := _marked_tests(root, outside, label=label)):
        return 1 if targets is None else 0
    others = [name for name in load_config(config_dir=root).commands if name != "pytest"]
    with _integration_slot(label):
        return _launch_marked_tests(root, executable, others, targets, label=label)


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
    # パスの判定はos.pathで行う。os.nameを差し替えた試験でpathlibがWindows用のパスになるため。  pyfltr: allow-comment
    if os.name == "nt" and os.path.isfile(executable):  # noqa: PTH113
        return _run_pyfltr(
            root,
            _FAST_ENTRY,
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
    if not (targets := _marked_tests(root, paths, label=label)):
        return 1 if targets is None else 0
    return _launch_marked_tests(root, executable, excluded, targets, label=label)


def _marked_tests(root: pathlib.Path, paths: list[str], *, label: str) -> list[str] | None:
    """`browser`・`perf_controls`の印の試験を持つファイルを返す。収集に失敗したらNoneを返す。  pyfltr: allow-comment"""
    # 印の名前を本文に含まないファイルは収集しない（収集の所要を、印を持ちうるファイルに限る）。  pyfltr: allow-comment
    tests = [path for path in paths if path.endswith("_test.py") and _mentions_marks(pathlib.Path(path))]
    if not tests:
        return []
    # 式は収集と実行の両方に使い、実backendの試験を実行しない。  pyfltr: allow-comment
    collected = _collected_files(root, tests, [f"-m={_MARKED_EXPRESSION}"])
    # 収集の失敗（時間切れ・異常終了）は該当なしと区別し、統合時検証の失敗とする。  pyfltr: allow-comment
    if collected is None:
        print(f"{label}: 既定で外れる印（{_MARKED_EXPRESSION}）の試験を収集できなかった: {', '.join(tests)}", file=sys.stderr)
        return None
    return sorted(collected)


def _launch_marked_tests(root: pathlib.Path, executable: str, excluded: list[str], targets: list[str], *, label: str) -> int:
    print(f"{label}: 既定で外れる印（{_MARKED_EXPRESSION}）の試験を実行する: {', '.join(targets)}")
    print(rerun.MARKED_STAGE_LINE, flush=True)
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
