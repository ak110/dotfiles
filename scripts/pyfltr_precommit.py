"""コミットの軽量な静的検査と、レビュー前チェックを扱う。"""

import argparse
import contextlib
import functools
import json
import os
import pathlib
import shlex
import shutil
import subprocess
import sys

from agent_toolkit._atk import outcome
from agent_toolkit._common.rejection import Check
lazy import _pyfltr_precommit_listing as listing
lazy import _pyfltr_precommit_rerun as rerun
lazy import _pyfltr_precommit_selection as selection
lazy import _pyfltr_precommit_static as static_record
lazy import _pyfltr_precommit_summary as summary
lazy import check_comments
lazy import interleaving_checks
lazy import verification_records
lazy from agent_toolkit._atk import verification_inputs
lazy from agent_toolkit._common import delegated_session, inherited_venv, process_tree, short_pytest
lazy from agent_toolkit._git import command as git_command
lazy from agent_toolkit._git import commit_format
lazy from agent_toolkit._testing import pytest_timeout_floor
lazy from pyfltr.command import execution_slot, targets
lazy from pyfltr.config.config import Config, load_config

_QUERY_TIMEOUT_SECONDS = 60
_COLLECT_TIMEOUT_SECONDS = 600
# pyfltrの結果キャッシュはtextlintの規則パッケージの更新をキーに含まないため、コミット時は使わない。
# pyfltr: allow-comment(外部制約)
FAST_ARGUMENTS = ("run", "--commands=fast", "--disable=pytest,prek,pre-commit", "--no-cache", "--")
_MARKED_EXPRESSION = "browser or perf_controls"
# 候補のCIが`browser`・`perf_controls`の印の試験を実行する場所。
# 手元の検査は、どのジョブも実行しないほかの場所の試験だけを動かす。
# pyfltr: allow-comment(判断の理由)
_CI_MARKED_TESTS = ("agent-toolkit/agent_toolkit/_atk/serve/", "agent-toolkit/agent_toolkit/perf_regression_controls_test.py")
_WHOLE_TREE_LINTERS = ("arid", "ty")
# ステージした差分だけを読むため、コミット済みの変更を調べる段では何も調べずに成功する検査。
# pyfltr: allow-comment(判断の理由)
_STAGED_LINTERS = ("gitleaks",)
WHOLE_TREE_ENV = "DOTFILES_PYFLTR_WHOLE_TREE"
_FAST_ENTRY = str(pathlib.Path(__file__).with_name("pyfltr_precommit_fast.py"))


def main(argv: list[str] | None = None) -> int:
    outcome.force_utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="*")
    parser.add_argument(
        "--static-record", type=pathlib.Path, help="指定したステージ済み対象の静的検証を実行し、成功記録を作る。"
    )
    parser.add_argument(
        "--review-static",
        metavar="BASE",
        help=(
            "着手時のコミットからHEADまでの未公開のコミットの本文の書式と、.pyで撤去・改名したPythonの定義名への残った参照の検査"
            "（元の定義を指すと静的に解決できた参照だけで止め、同名の候補は表示して続行する。"
            "実行時に組み立てる名前は解決できない）、変わったファイルのlint、"
            "リポジトリ全体の型検査、変わった試験と横断の不変条件の試験を初回実行レビューの前に実行する。"
            "同じブランチで成功した後か、試験だけが失敗した後は、その後に変えたファイルのlintと、変わった試験と失敗した試験だけを"
            "実行する（ファイルを足した・消した時と、統合先を取り込んだ時は全部を実行する）。"
        ),
    )
    parser.add_argument(
        "--whole",
        action="store_true",
        help="一時ブランチの手動プッシュ用。--review-staticで全件を実行し、プッシュに要る成功記録を作る。",
    )
    parser.add_argument(
        "--integration",
        metavar="BASE",
        help=(
            "統合先のコミットからHEADまでに変わったファイルと、変わったモジュールを使う試験（試験の補助モジュールを1段たどる）をlintし、"
            "変わった試験（browser・perf_controlsの印を含む）と常時対象の試験を実行する。"
            f"環境変数{rerun.PREVIOUS_RECORD_ENV}で前回の失敗した実行記録を受けた時は、条件を満たせば試験を"
            "前回の失敗とその後に変わった試験と常時対象に絞る。"
            "HEADそのものが候補のCIに成功し、統合先を含み、未コミットの変更が無い時は、"
            "CIが実行しない印付きの試験の変更だけを確かめる。"
        ),
    )
    parser.add_argument(
        "--verification-manages-slot",
        action="store_true",
        help="atk lane submitへ、共有実行枠をこのスクリプトが取ることを示す。--integrationと組で指定する。",
    )
    parser.add_argument(
        "--list-checks",
        action="store_true",
        help="--integrationと組で指定し、同じ選択で実行する検査の名前を、検査を起動せずにJSONの配列で出す。",
    )
    parser.add_argument("--comment-check", action="store_true", help="除外設定を適用してコメントだけを検査する。")
    parser.add_argument("--hook", action="store_true", help="prekの入口。変更ファイルの軽量な静的検査を実行する。")
    args = parser.parse_args(argv)
    if args.comment_check:
        if (
            not args.files
            or args.hook
            or args.static_record
            or args.review_static
            or args.integration
            or args.verification_manages_slot
            or args.list_checks
            or args.whole
        ):
            parser.error(Check.MISTAKE.explain("--comment-checkには対象パスだけを指定する"))
        config = load_config()
        files = [file for file in args.files if targets.excluded(pathlib.Path(file), config) is None]
        return check_comments.main(["--", *files]) if files else 0
    base = args.review_static or args.integration
    if sum(value is not None for value in (args.static_record, args.review_static, args.integration)) > 1:
        parser.error(Check.MISTAKE.explain("検証方法を同時に指定できない"))
    if args.verification_manages_slot and args.integration is None:
        parser.error(Check.MISTAKE.explain("--verification-manages-slotは--integrationと組で指定する"))
    if args.whole and args.review_static is None:
        parser.error(Check.MISTAKE.explain("--wholeは--review-staticと組で指定する"))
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
        label = "統合時の検証" if args.integration is not None else "レビュー前チェック"
        try:
            run = functools.partial(
                _run_changed,
                pathlib.Path.cwd(),
                pyfltr,
                base,
                label=label,
                tests=args.integration is not None,
                whole=args.whole,
            )
            if args.list_checks:
                return listing.run(run)
            code = run()
            if args.review_static is not None and (notice := interleaving_checks.skill_notice(base)):
                print(f"{label}: {notice}", flush=True)
            return code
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


def _run_fast(files: list[str], *, env: dict[str, str] | None = None) -> int:
    entry = pathlib.Path(__file__).with_name("pyfltr_precommit_fast.py")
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
    root = pathlib.Path.cwd()
    inputs, _ = verification_inputs.identify([pyfltr], root)
    if inputs is not None:
        inputs.read_contents()
    before = None if inputs is None else static_record.static_inputs(pyfltr, files, inputs.attributes)
    code = _run_fast(files, env=static_record.static_environment())
    written = None if inputs is None else verification_inputs.after_run(inputs, [pyfltr], root)[0]
    if code:
        return code
    after = None if written is None else static_record.static_inputs(pyfltr, files, written)
    if before is None or after is None or after != {**before, "inputs": written}:
        print("静的検証は成功したが再利用条件を確かめられない。コミットでは通常どおり検証する。", file=sys.stderr)
        return 0
    try:
        with path.open("x", encoding="utf-8") as stream:
            json.dump(after, stream, ensure_ascii=False)
    except OSError as error:
        print(f"静的検証の記録を保存できない: {error}", file=sys.stderr)
        return 1
    return 0


def _run_changed(root: pathlib.Path, executable: str, base: str, *, label: str, tests: bool, whole: bool) -> int:
    for comparison in ([], ["--cached", "HEAD"]):
        result = git_command.run(["diff", "--quiet", *comparison, "--"], root, timeout=_QUERY_TIMEOUT_SECONDS)
        if result.returncode == 1:
            raise ValueError(
                Check.MISTAKE.explain("追跡ファイルに未コミットの差分がある。検証する対象コミットを確定してから再実行する")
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
        ci_record = verification_records.exact_ci_record(root, commit)
        if listing.active():
            listing.add_preconditions(root, commit, ci_passed=ci_record is not None, timeout=_QUERY_TIMEOUT_SECONDS)
        elif impact_error := verification_records.check_integration_impact_record(root, commit):
            return impact_error
    else:
        verification_records.start_review_static(root)
    changes = git_command.run(
        ["diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", "--diff-filter=AMT", commit, "HEAD", "--"],
        root,
        capture_output=True,
        check=True,
        timeout=_QUERY_TIMEOUT_SECONDS,
    ).stdout
    paths = [str(path) for name in changes.split(b"\0") if name and (path := root / os.fsdecode(name)).is_file()]
    if ci_record is not None:
        print(f"{label}: HEADは候補のCIに成功済みのため、CIが実行した検査を省く（成功記録: {ci_record}）", flush=True)
        return _run_tests_outside_ci(root, executable, paths, label=label)
    deleted = False
    previous = None
    failure = None
    narrowed = None
    lint_paths = paths
    if tests:
        selected = selection.importing_tests(root, commit)
        lint_paths = [*paths, *(path for path in selected if path not in paths)]
    else:
        try:
            commit_format.require_candidate_format(
                root, "HEAD", f"着手時の{commit[:10]}", commit, *verification_records.integration_refs(root)
            )
        except ValueError as error:
            print(error)
            return summary.failed(root, label, "コミットの本文の書式の検査", str(error))
        import removed_names_check  # noqa: PLC0415

        removed = removed_names_check.check(root, commit)
        if text := removed_names_check.render(removed):
            print(text)
        if removed.blocking:
            return summary.failed(root, label, "removed_names_check", text)
        failure = verification_records.review_static_failure_path(root)
        if not whole:
            narrowed = _narrowed_after_failure(root, failure, commit, label=label)
            if narrowed is None:
                previous = verification_records.previous_review_static_head(root, commit)
        if previous is not None and (reason := verification_records.whole_review_static_reason(root, previous)):
            print(f"{label}: {previous}で全部に成功した後に{reason}ため、全部を調べ直す。", flush=True)
            previous = None
        deleted = bool(
            git_command.run(
                ["diff", "--no-ext-diff", "--no-renames", "--name-only", "--diff-filter=D", commit, "HEAD", "--"],
                root,
                capture_output=True,
                check=True,
                timeout=_QUERY_TIMEOUT_SECONDS,
            ).stdout
        )
        if (start := previous if narrowed is None else narrowed.head) is not None:
            since = verification_records.own_files_changed_since(root, start)
            paths = [path for path in paths if pathlib.Path(path).relative_to(root).as_posix() in since]
            scope = f"{start}で全部に成功しているため、その後に変えた{len(paths)}件だけ"
            enough = "再レビューにはこのチェックの成功で足りる。一時ブランチを自分でプッシュする時だけ`--whole`を足す"
            if narrowed is not None:
                scope = f"{start}で試験だけが失敗したため、その後に変えた{len(paths)}件と、失敗した試験だけ"
                enough = "成功すれば、全部の成功として記録する"
            print(
                f"{label}: {scope}を調べる。"
                "リポジトリ全体の型検査とほかの横断の試験は動かさない。直しが壊しうる時は、"
                "`.claude/skills/develop-dotfiles/SKILL.md`「検証で守ること」に従って自分で動かす"
                f"。{enough}",
                flush=True,
            )
            if not paths and narrowed is None:
                verification_records.finish_review_static(root)
                return 0
    if not paths and not deleted and narrowed is None:
        print(f"{label}: 検査対象の変更ファイルなし")
        if not tests:
            verification_records.record_review_static_for_head(root, commit, all_cross_file_tests=False)
        return 0
    config = load_config(config_dir=root)
    excluded = [
        name
        for name, tool in config.commands.items()
        if name in _STAGED_LINTERS or (tool.type != "linter" and not (tests and name == "pytest"))
    ]
    if not tests:
        whole = previous is None and narrowed is None
        if whole:
            tests_to_add = _always_tests(root, config.values.get("pytest-always-targets", []))
        else:
            tests_to_add = [] if narrowed is None else narrowed.targets

        def check() -> int:
            log = summary.log_path()
            log.write_text(f"{rerun.INPUTS_LINE}{rerun.inputs_identity()}\n", encoding="utf-8")
            code = _run_review_static(root, executable, excluded, paths, config, tests_to_add, label=label, whole=whole)
            if failure is None or previous is not None:
                return code
            if code and rerun.failed_only_in_tests(root, log):
                verification_records.record_review_static_failure(failure, rerun.head(root), commit, log)
            elif whole or not code:
                failure.unlink(missing_ok=True)
            return code

        code = summary.run(root, label, [*paths, *([] if narrowed is None else narrowed.targets)], check)
        if code == 0:
            if previous is None:
                verification_records.record_review_static_for_head(root, commit, all_cross_file_tests=whole)
            else:
                verification_records.finish_review_static(root)
        return code
    changed_tests = [path for path in paths if path.endswith("_test.py")]
    print(f"{rerun.INPUTS_LINE}{rerun.inputs_identity()}", flush=True)
    narrowed = rerun.narrowed_tests(root, os.environ.get(rerun.PREVIOUS_RECORD_ENV), label=label)
    with _integration_slot(label):
        same_head = narrowed is not None and rerun.previous_head() == rerun.head(root)
        others = [name for name in config.commands if name != "pytest"]
        if same_head:
            print(f"{rerun.LINT_REUSED_LINE}前回と同じHEADのため、前回に成功した検査は実行しない", flush=True)
        else:
            if lint := _run_pyfltr(root, executable, [*excluded, "pytest", *_WHOLE_TREE_LINTERS], lint_paths):
                return lint
            if failed := _run_whole_tree_linters(root, executable, config):
                return failed
        if same_head and narrowed is not None and narrowed.marked:
            return _run_marked_tests(root, executable, others, narrowed.targets, label=label)
        patterns = [] if same_head else config.values.get("pytest-always-targets", [])
        targets = changed_tests if narrowed is None else narrowed.targets
        if code := _run_tests(root, executable, others, targets, patterns, label=label):
            return code
        return _run_marked_tests(root, executable, others, changed_tests, label=label)


def _narrowed_after_failure(
    root: pathlib.Path, failure: pathlib.Path | None, base: str, *, label: str
) -> rerun.Narrowed | None:
    if failure is None or not failure.is_file():
        return None
    record = json.loads(failure.read_text(encoding="utf-8"))
    if record["base"] != base:
        return None
    if reason := verification_records.whole_review_static_reason(root, record["git_head"]):
        print(f"{label}: 前に試験だけが失敗した後に{reason}ため、全部を調べ直す。", flush=True)
        return None
    return rerun.narrowed_tests(root, str(failure), label=label, rewritten_head=True)


def _integration_slot(label: str) -> contextlib.AbstractContextManager[object]:
    if listing.active():
        return contextlib.nullcontext()
    return execution_slot.hold(
        label=label, on_wait=functools.partial(_notify_slot_wait, label), priority=delegated_session.slot_priority(os.environ)
    )


def _run_tests_outside_ci(root: pathlib.Path, executable: str, paths: list[str], *, label: str) -> int:
    if not (targets := _marked_tests(root, paths, label=label)):
        return 1 if targets is None else 0
    others = [name for name in load_config(config_dir=root).commands if name != "pytest"]
    with _integration_slot(label):
        return _launch_marked_tests(root, executable, others, targets, label=label)


def _run_review_static(
    root: pathlib.Path,
    executable: str,
    excluded: list[str],
    paths: list[str],
    config: Config,
    added_tests: list[str],
    *,
    label: str,
    whole: bool,
) -> int:
    """変更ファイルだけの型検査・重複検査は呼び出し側の不整合や変更していないファイルとの重複を拾えず、横断の試験は変更
    名から選ばれないため、プッシュ後のCIで初めて落ちていた。 pyfltr: allow-comment(判断の理由)
    """
    tests = list(dict.fromkeys([*(path for path in paths if path.endswith("_test.py")), *added_tests]))
    # 短くない静的検査は、pyfltrが自分で共有実行枠を取る。 pyfltr: allow-comment(外部制約)
    short = not whole and (not tests or short_pytest.targets_are_short(tests, root, root))
    slot = (
        contextlib.nullcontext()
        if short
        else execution_slot.hold(label=label, on_wait=functools.partial(_notify_slot_wait, label))
    )
    with slot:
        # 直したファイルの中で崩れた型は、対象を限っても見つかる。 pyfltr: allow-comment(判断の理由)
        skipped = _WHOLE_TREE_LINTERS if whole else ("arid",)
        if paths and (lint := _run_pyfltr(root, executable, [*excluded, *skipped], paths)):
            return lint
        if whole and (failed := _run_whole_tree_linters(root, executable, config)):
            return failed
        # 横断の試験と一緒なら、既定の印で変更分が全部外れてもpytestは終了5にならない。 pyfltr: allow-comment(外部制約)
        selected = _collected_files(root, tests, []) if tests and not (whole and added_tests) else None
        targets = tests if selected is None else [path for path in tests if path in selected]
        if not targets:
            return 0
        others = [name for name in config.commands if name != "pytest"]
        env = _integration_test_environment()
        if short:
            # pyfltrは試験にいつも共有実行枠を取る。直接動かすと、共通のプラグインが短い試験の枠を使う。
            # pyfltr: allow-comment(外部制約)
            code = _launch([sys.executable, "-m", "pytest", summary.junit_argument(), *targets], root, env, targets)
            if (current := summary.active()) is not None:
                rerun.note_direct_failures(root, current.log, code, current.failed_files)
            return code
        return _run_pyfltr(root, executable, others, targets, env=env)


def _run_whole_tree_linters(root: pathlib.Path, executable: str, config: Config) -> int:
    """aridは渡されたファイルの間でしか重複を比べず、tyは渡されたファイルだけを検査する。
    変更ファイルに絞ると、変更していないファイルとの重複や呼び出し元の型の不整合をプッシュ後のCIで初めて見つけるため、全
    体へかける。 pyfltr: allow-comment(判断の理由)
    """
    excluded = [name for name in config.commands if name not in _WHOLE_TREE_LINTERS]
    # パスの判定はos.pathで行う。os.nameを差し替えた試験でpathlibがWindows用のパスになるため。
    # pyfltr: allow-comment(判断の理由)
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
        # 対象が空ならpyfltrは全体を対象にするため、常時対象を明示する。 pyfltr: allow-comment(外部制約)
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
    if not (targets := _marked_tests(root, paths, label=label)):
        return 1 if targets is None else 0
    return _launch_marked_tests(root, executable, excluded, targets, label=label)


def _marked_tests(root: pathlib.Path, paths: list[str], *, label: str) -> list[str] | None:
    outside = [path for path in paths if not pathlib.Path(path).relative_to(root).as_posix().startswith(_CI_MARKED_TESTS)]
    tests = [path for path in outside if path.endswith("_test.py") and _mentions_marks(pathlib.Path(path))]
    if not tests:
        return []
    collected = _collected_files(root, tests, [f"-m={_MARKED_EXPRESSION}"])
    if collected is None:
        print(f"{label}: 既定で外れる印（{_MARKED_EXPRESSION}）の試験を収集できなかった: {', '.join(tests)}", file=sys.stderr)
        return None
    return sorted(collected)


def _launch_marked_tests(root: pathlib.Path, executable: str, excluded: list[str], targets: list[str], *, label: str) -> int:
    print(f"{label}: 既定で外れる印（{_MARKED_EXPRESSION}）の試験を実行する: {', '.join(targets)}")
    print(rerun.MARKED_STAGE_LINE, flush=True)
    env = _integration_test_environment()
    env["PYTEST_ADDOPTS"] = " ".join(filter(None, [env.get("PYTEST_ADDOPTS", ""), f'"-m={_MARKED_EXPRESSION}"']))
    return _run_pyfltr(root, executable, excluded, targets, env=env)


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
        *(prefix or []),
        executable,
        "ci",
        *(["--plan"] if listing.active() else []),
        "--disable",
        ",".join(excluded),
        *([] if always_targets else ["--no-always-targets"]),
        "--output-format=jsonl",
        "--no-quiet",
        *paths,
    ]
    if listing.active():
        return listing.add_pyfltr(root, argv, excluded, env=env, timeout=_QUERY_TIMEOUT_SECONDS)
    if summary.active() is not None and "pytest" not in excluded:
        argv.insert(argv.index("--no-quiet"), f"--pytest-args={shlex.quote(summary.junit_argument())}")
        return _launch(argv, root, env, paths)
    return _launch(argv, root, env, [])


def _launch(argv: list[str], root: pathlib.Path, env: dict[str, str] | None, targets: list[str]) -> int:
    if (current := summary.active()) is None:
        return subprocess.run(argv, cwd=root, env=env, check=False).returncode
    return current.launch(argv, env, targets)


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
