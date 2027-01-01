"""マージキューの候補（HEAD）を、CI全体とCIが動かさない検査に通す。

`atk lane land`と`atk lane submit`が、`pyproject.toml`の`[tool.agent-toolkit.merge-queue]`に従って呼ぶ。
終了コードは、0が合格、1が不合格、75がまだ終わっていない、4が候補の作り直し（検証の間にリリースが入った）、
3が判定できない（CIの障害など、変更が原因と言えない）。
短い手元の検査を先に行い、落ちる候補でCIを動かさない。
`--lane`は、`atk lane submit`がブランチを渡す前に呼ぶ。変更がWindows・更新・導入に関わらず、マージキューがこのCIの結果を使えない見込みなら、
それらのジョブを省いたCIで確かめる。
`--precheck`は、`atk lane submit`が手元の検査の前に（`--check-only`でも）呼ぶ。
リリースを含むかと、前の候補のCIで後から落ちた試験だけを確かめ、検査もCIも動かさない。
`--carry`は、`atk lane land`が検証の前後に呼び、今の`develop`へ候補を入れられるかを返す。
"""

import argparse
import itertools
import json
import pathlib
import subprocess
import sys
import tempfile
import time

import check_function_hooks_types
import ci_candidate
import ci_owner
import pyfltr_precommit
import verification_records
from agent_toolkit import wait_ci
from agent_toolkit._atk import lane_merge_queue, lane_records, managed_temp
from agent_toolkit._common import short_pytest
from agent_toolkit._git import command as git
from pyfltr.command import targets
from pyfltr.config.config import load_config

PASSED, FAILED, UNKNOWN, REBUILD, PENDING = 0, 1, 3, 4, 75
_PREFIX = "ci-candidate/"
_CI_SECONDS = 2400.0
"""候補のCIの成功88件（2026年12月26日まで）は中央値11分・最長32分で、1回の起動で待ち切れる長さにする。
延ばす時は、常駐が止まりとみなす時間（`merge_queue_worker.py`）も合わせる。 pyfltr: allow-comment(判断の理由)
"""
_RELEASE_SECONDS = 600.0
"""`master`へのマージから`develop`への戻しまでは、直近8回のリリースで14〜98秒だった（コミット時刻）。
pyfltr: allow-comment(判断の理由)
"""
_RELEASE_POLL_SECONDS = 20.0
_CI_RESULTS = {
    wait_ci.EXIT_SUCCESS: PASSED,
    wait_ci.EXIT_CI_FAILED: FAILED,
    wait_ci.EXIT_NEW_FAILURE: FAILED,
    wait_ci.EXIT_TIMEOUT: PENDING,
}
_SYNC = "scripts/sync_generated_files.py"
_PLUGIN_CHECK = "scripts/validate-claude-plugins.sh"
_HOOK_TESTS = "scripts/run_hook_tests.py"
_CROSS_FILE_TESTS = (
    "skill_reference_form_invariant_test.py",
    "agent_toolkit_reference_invariant_test.py",
    "agent_toolkit_reference_headings_invariant_test.py",
    "agent-toolkit/file_time_comparison_invariant_test.py",
    "agent-toolkit/fixed_wait_limit_invariant_test.py",
    "retired_terms_invariant_test.py",
    "agent-toolkit/browser_measurement_invariant_test.py",
    "guide_size_invariant_test.py",
    "regex_word_boundary_invariant_test.py",
    "agent-toolkit/display_time_invariant_test.py",
    "agent-toolkit/agent_toolkit/_atk/serve/assets_style_tokens_test.py",
    "agent-toolkit/agent_toolkit/_atk/serve/assets_layout_guard_test.py",
    "decision_dates_invariant_test.py",
    "agent-toolkit/agent_toolkit/_hooks/message_language_invariant_test.py",
    "agent-toolkit/task_documents_invariant_test.py",
    "agent-toolkit/agent_toolkit/warning_actionability_invariant_test.py",
    "agent-toolkit/agent_toolkit/_plan/structure/cause_record_contract_invariant_test.py",
)
"""横断の試験は全部で約96秒かかるため（2027年1月1日）、候補を実際に不合格にしたものに絞る。
pyfltr: allow-comment(判断の理由)
"""


def _tests_before_integration(root: pathlib.Path, changed: list[str]) -> tuple[str, ...]:
    """`_CROSS_FILE_TESTS`は全部`pytest-always-targets`に入り、統合時の検証（`scripts/pyfltr_precommit.py`）が直後に動かす。
    ファイルを消しただけの候補では、統合時の検証は試験を動かさない。 pyfltr: allow-comment(連動先)
    """
    if not any((root / path).is_file() for path in changed):
        return _CROSS_FILE_TESTS
    return ()


def _python_files(root: pathlib.Path, changed: list[str]) -> list[str]:
    """直接起動したruffにはpyfltrの除外が効かず、CIが調べないファイルで候補を落とす。 pyfltr: allow-comment(外部制約)"""
    config = load_config(config_dir=root)
    return [
        path
        for path in changed
        if path.endswith(".py") and (root / path).is_file() and targets.excluded(pathlib.Path(path), config) is None
    ]


def _local_checks(root: pathlib.Path, base: str, tests: tuple[str, ...], python_files: list[str]) -> list[list[str]]:
    """共有の実行枠は優先しても実行中の検証の終わりを待つため、短い検査はpyfltrとxdistを使わずに枠の外で動かす。
    枠を待った検査で、マージキューの全員が最長20分止まった（2026年12月25日）。 pyfltr: allow-comment(判断の理由)
    """
    python = [sys.executable, "-E"]
    manifests = git.output(["ls-files", "*.claude-plugin/plugin.json", "*.claude-plugin/marketplace.json"], root).splitlines()
    return [
        [*python, "scripts/check_file_lines.py", "--integration-base", base],
        [*python, _SYNC, "--fail-on-change"],
        ["git", "diff", "--exit-code", "--stat"],
        [*python, "scripts/removed_paths_check.py", base],
        [*python, "scripts/removed_names_check.py", base],
        *([[sys.executable, "-m", "ruff", "check", "--", *python_files]] if python_files else []),
        *(
            [sys.executable, "-m", "pytest", "-q", "-rfE", *batch]
            for batch in itertools.batched(tests, short_pytest.MAX_TARGETS, strict=False)
        ),
        ["bash", _PLUGIN_CHECK, *manifests],
        [*python, _HOOK_TESTS],
    ]


def _run_check(argv: list[str], root: pathlib.Path) -> int:
    """`atk lane`はこの出力の末尾だけを失敗の理由として示すため、合格した検査の警告は出さない。
    pyfltr: allow-comment(判断の理由)
    """
    completed = subprocess.run(argv, cwd=root, check=False, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if completed.returncode:
        print(completed.stdout.decode("utf-8", errors="replace"), end="", flush=True)
    return completed.returncode


def _print_plugin_problems(root: pathlib.Path, manifests: list[str]) -> None:
    """`claude plugin validate`は理由の後に長い警告を出す。
    `atk lane`が示す末尾に理由が残るように、理由だけを最後に並べる。 pyfltr: allow-comment(外部制約)
    """
    for manifest in manifests:
        argv = ["claude", "plugin", "validate", "--strict", "--json", manifest]
        try:
            report = json.loads(subprocess.run(argv, cwd=root, check=False, capture_output=True).stdout)
            problems = [
                f"{part['file']}: {problem['path']}: {problem['message']}"
                for part in (report["manifest"], *report["contents"])
                for problem in (*part["errors"], *part["warnings"])
            ]
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"merge-queue: {manifest}の失敗の理由を取り出せない（{error!r}）。`{' '.join(argv)}`で確かめる。", flush=True)
            continue
        for problem in problems:
            print(problem, flush=True)


def _function_hooks_result(root: pathlib.Path, changed: list[str]) -> int:
    """型はClaude Codeの更新のたびに用意し直すため、Function hooksを変えた候補だけで求め、なければ変更のせいにしない。
    pyfltr: allow-comment(判断の理由)
    """
    # フックは`_common`の.tsも読み込むため、hooks/の外の変更も対象にする。 pyfltr: allow-comment(判断の理由)
    checked = [path for path in changed if path.startswith("agent-toolkit/") and path.endswith((".ts", ".tsx"))]
    if not checked and "scripts/check_function_hooks_types.py" not in changed:
        return PASSED
    if not check_function_hooks_types.worktree_definitions(root):
        found, version = check_function_hooks_types._bundled_types()
        if not found:
            print(f"merge-queue: {check_function_hooks_types._missing_bundled_guidance(version)}", flush=True)
            return UNKNOWN
    argv = [sys.executable, "-E", "scripts/check_function_hooks_types.py"]
    return FAILED if _run_check(argv, root) else PASSED


def _check_generated_files(argv: list[str], root: pathlib.Path) -> int:
    temp = managed_temp.temp_root_path()
    temp.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=temp, prefix="queue-sync-") as directory:
        copy = pathlib.Path(directory)
        git.run(["clone", "--quiet", "--shared", "--no-checkout", ".", directory], root, check=True)
        git.run(["checkout", "--quiet", "--detach", git.output(["rev-parse", "HEAD"], root)], copy, check=True)
        return _run_check(argv, copy)


def _failed_local_check(root: pathlib.Path, base: str, tests: tuple[str, ...], python_files: list[str]) -> bool:
    for argv in _local_checks(root, base, tests, python_files):
        code = _check_generated_files(argv, root) if _SYNC in argv else _run_check(argv, root)
        if code:
            if _PLUGIN_CHECK in argv:
                _print_plugin_problems(root, argv[argv.index(_PLUGIN_CHECK) + 1 :])
            print(f"merge-queue: 手元の検査に落ちた（終了{code}）: {' '.join(argv)}", flush=True)
            return True
    return False


def _lacks_release(candidate: str) -> bool:
    if (released := ci_candidate._missing_released(candidate)) is None:
        return False
    print(
        f"merge-queue: 候補{candidate}がorigin/master（{released}）を含まないため、CIで確かめられない。"
        f"{ci_candidate.queue_release_action(released)}"
    )
    return True


def _shows_previous_failures(candidate: str) -> bool:
    """手元の検査の後で断ると、出し直しで同じ検査をもう一度待つ。 pyfltr: allow-comment(判断の理由)"""
    if not ci_candidate.previous_failure_records():
        return False
    try:
        # 続きを待てるCIがあれば、新しいCIを始めない。 pyfltr: allow-comment(判断の理由)
        if _ci_usable(candidate) or _ci_usable(candidate, ci_candidate.LANE_PREFIX):
            return False
        return bool(ci_candidate._check_previous_failures(ci_candidate._repository(), candidate))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        detail = ci_candidate._error_detail(error)
        print(f"merge-queue: 前の候補のCIを照会できないため、確認を省いて続ける: {detail}", flush=True)
        return False


def _ci_usable(candidate: str, prefix: str = _PREFIX) -> bool:
    """一時ブランチは、CIの結果が出るまで候補を指す。落ちたrunの残りのジョブを、待てるCIと取り違えない。
    pyfltr: allow-comment(判断の理由)
    """
    if candidate in ci_candidate._remote_heads(f"{prefix}*").values():
        return True
    return ci_candidate._succeeded(ci_candidate._repository(), prefix, candidate) is not None


def _queue_can_reuse_lane_ci(root: pathlib.Path, base: str) -> bool:
    """マージキューは、最新の`develop`を含むレーン1本だけの候補で、レーンのCI全体の成功を使う（`_passed_as_lane`）。
    先に入るブランチがあるか、レーンが`develop`より遅れていれば、省けるジョブを動かしても使われない。
    pyfltr: allow-comment(連動先)
    """
    if base != git.output(["rev-parse", "origin/develop"], root):
        return False
    try:
        return not lane_merge_queue.unfinished_branches(f"github.com/{ci_candidate._repository()}", "develop")
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
        detail = ci_candidate._error_detail(error)
        print(f"merge-queue: マージキューの待ちを読めないため、省けるジョブを省いたCIで確かめる: {detail}", flush=True)
        return False


def _passed_as_lane(candidate: str, base: str) -> bool:
    try:
        run = ci_owner.reusable_lane_run(ci_candidate._repository(), candidate, base)
    except ci_owner.LOOKUP_ERRORS as error:
        detail = ci_candidate._error_detail(error)
        print(f"merge-queue: レーンのCIの合格を照会できないため、候補のCIで確かめる: {detail}", flush=True)
        return False
    if run is None:
        return False
    print(f"merge-queue: 候補{candidate}と同じ内容がレーンでCI全体に合格済み: {run['html_url']}", flush=True)
    return True


def _release_returned(root: pathlib.Path, candidate: str) -> bool:
    deadline = time.monotonic() + _RELEASE_SECONDS
    while True:
        released = ci_candidate._missing_released(candidate)
        git.run(["fetch", "--quiet", "origin", "develop"], root, check=True, timeout=60)
        if released is None or lane_records.is_ancestor(root, released, "origin/develop"):
            return True
        if (rest := deadline - time.monotonic()) <= 0:
            print("merge-queue: リリースの戻しのマージが、まだ`develop`に入っていない。同じ引数で再実行し、続きを待つ。")
            return False
        time.sleep(min(_RELEASE_POLL_SECONDS, rest))


def _missing_release_result(root: pathlib.Path, candidate: str, *, lane: bool) -> int | None:
    """マージキューの候補は、戻しが`develop`に入るまで作り直せない。待たずに返すと、担当が長い固定の時間を待つ。
    pyfltr: allow-comment(判断の理由)
    """
    if ci_candidate._missing_released(candidate) is None:
        return None
    if not lane and not _release_returned(root, candidate):
        return PENDING
    return REBUILD if _lacks_release(candidate) else None


def carry(root: pathlib.Path, base: str, candidate: str) -> int:
    """`master`だけに入ったリリースより先に候補を入れると、`develop`への戻しのプッシュが断られるため、戻しを待つ。
    pyfltr: allow-comment(判断の理由)
    """
    if not _release_returned(root, candidate):
        return PENDING
    tip = git.output(["rev-parse", "origin/develop"], root)
    # 差分がバージョンの値だけなら、候補の検証の結果は変わらない。 pyfltr: allow-comment(判断の理由)
    if tip != base and ci_owner._version_changes(base, tip) is None:
        print(f"merge-queue: `develop`の{base}から{tip}までに、リリースの採番以外の変更がある。")
        return REBUILD
    print(f"統合先: {tip}")
    return PASSED


def verify(root: pathlib.Path, candidate: str, *, precheck: bool = False, lane: bool = False) -> int:
    if git.output(["rev-parse", "HEAD"], root) != candidate:
        print(f"merge-queue: HEADが候補{candidate}でない。候補をチェックアウトした作業ツリーで実行する。")
        return UNKNOWN
    git.run(["fetch", "--quiet", "origin", "develop"], root, check=True, timeout=60)
    base = git.output(["merge-base", candidate, "origin/develop"], root)
    changed = git.output(["diff", "--name-only", "--no-renames", "-z", base, candidate], root).split("\0")[:-1]
    platform = ci_candidate.platform_reasons(root, changed)
    needs_ci = bool(platform or ci_candidate.required_reasons(changed))
    if precheck:
        lacks_release = _lacks_release(candidate)
        # 片方だけを示すと、直した後の提出がもう片方で断られる。 pyfltr: allow-comment(判断の理由)
        if needs_ci and _shows_previous_failures(candidate):
            return FAILED
        return UNKNOWN if lacks_release else PASSED
    if platform:
        print(f"merge-queue: 候補のCI全体を動かす変更がある: {'、'.join(platform)}", flush=True)
    reduced = (
        lane
        and needs_ci
        and not platform
        and not _ci_usable(candidate)
        # 時間切れの後の再実行では、始めたCIの続きを待つ。 pyfltr: allow-comment(判断の理由)
        and (_ci_usable(candidate, ci_candidate.LANE_PREFIX) or not _queue_can_reuse_lane_ci(root, base))
    )
    prefix = ci_candidate.LANE_PREFIX if reduced else _PREFIX
    lane_passed = needs_ci and not lane and _passed_as_lane(candidate, base)
    needs_new_ci = needs_ci and not lane_passed and not _ci_usable(candidate, prefix)
    if needs_new_ci and (missing := _missing_release_result(root, candidate, lane=lane)) is not None:
        return missing
    tests, python_files = (), []
    if lane and verification_records.passed_all_cross_file_tests(root, candidate):
        print("merge-queue: レビュー前チェックが横断の試験の全部に合格済みのため、手元では繰り返さない。", flush=True)
    elif needs_ci:
        tests, python_files = _CROSS_FILE_TESTS, _python_files(root, changed)
    else:
        tests = _tests_before_integration(root, changed)
    if _failed_local_check(root, base, tests, python_files):
        return FAILED
    if result := _function_hooks_result(root, changed):
        return result
    if lane_passed:
        # CIが実行した検査を、続く統合時の検証で繰り返さない。 pyfltr: allow-comment(判断の理由)
        ci_candidate._record_success(candidate, prefix)
    elif needs_ci:
        # ブランチをまとめた候補には成功記録がない。CIと同じ検査を手元でも待つと、マージキューの全員が遅れる。
        # pyfltr: allow-comment(判断の理由)
        code = ci_candidate.verify(None, prefix=prefix, timeout=_CI_SECONDS, local_check=False, check_previous_failures=lane)
        if (result := _CI_RESULTS.get(code, UNKNOWN)) != PASSED:
            # リリースを含まない候補は、更新の試験が変更と関係なく落ちる。 pyfltr: allow-comment(判断の理由)
            stale = result == FAILED or (result == PENDING and not _ci_usable(candidate, prefix))
            missing = _missing_release_result(root, candidate, lane=lane) if stale else None
            return result if missing is None else missing
    return PASSED if pyfltr_precommit.main(["--integration", base]) == 0 else FAILED


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("candidate", nargs="?", help="候補の完全OID。HEADと同じでなければならない。")
    parser.add_argument(
        "--lane",
        action="store_true",
        help="レーンのブランチを渡す前の検証。変更がWindows・更新・導入に関わらず、マージキューが結果を使えない見込みなら、それらのCIのジョブを省く。",
    )
    parser.add_argument(
        "--precheck", action="store_true", help="リリースを含むかと、前の候補のCIで後から落ちた試験だけを確かめる。"
    )
    parser.add_argument(
        "--carry",
        nargs=2,
        metavar=("BASE", "CANDIDATE"),
        help=(
            "BASEから作った候補を今のdevelopへ入れられれば、最後の行に`統合先: <developの完全OID>`を出して終了0を返す。"
            "作り直しが要れば終了4、リリースの戻しが10分待っても入らなければ終了75を返す。"
        ),
    )
    args = parser.parse_args(argv)
    if (args.candidate is None) == (args.carry is None):
        parser.error("候補の完全OIDか--carryのどちらか1つを指定する")
    try:
        if args.carry is not None:
            return carry(pathlib.Path.cwd(), *args.carry)
        return verify(pathlib.Path.cwd(), args.candidate, precheck=args.precheck, lane=args.lane)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"merge-queue: 候補を確かめられない: {ci_candidate._error_detail(error)}", file=sys.stderr)
        return UNKNOWN


if __name__ == "__main__":
    sys.exit(main())
