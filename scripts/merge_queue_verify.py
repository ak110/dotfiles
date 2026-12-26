"""マージキューの候補（HEAD）を、CI全体とCIが動かさない検査に通す。

`atk lane land`と`atk lane submit`が、`pyproject.toml`の`[tool.agent-toolkit.merge-queue]`に従って呼ぶ。
終了コードは、0が合格、1が不合格、75がまだ終わっていない、3が判定できない（CIの障害など、変更が原因と言えない）。
短い手元の検査を先に行い、落ちる候補でCIを動かさない。
`--precheck`は、`atk lane submit --check-only`が呼ぶ。短い時間で決まる前提だけを確かめ、検査もCIも動かさない。
"""

import argparse
import pathlib
import subprocess
import sys

import check_function_hooks_types
import ci_candidate
import pyfltr_precommit
from agent_toolkit import wait_ci
from agent_toolkit._git import command as git

PASSED, FAILED, UNKNOWN, PENDING = 0, 1, 3, 75
_PREFIX = "ci-candidate/"
_CI_SECONDS = 2400.0
"""候補のCIの成功88件（2026年12月26日まで）は中央値11分・最長32分で、1回の起動で待ち切れる長さにする。
延ばす時は、常駐が止まりとみなす時間（`merge_queue_worker.py`）も合わせる。 pyfltr: allow-comment(判断の理由)
"""
_CI_RESULTS = {
    wait_ci.EXIT_SUCCESS: PASSED,
    wait_ci.EXIT_CI_FAILED: FAILED,
    wait_ci.EXIT_NEW_FAILURE: FAILED,
    wait_ci.EXIT_TIMEOUT: PENDING,
}
_CROSS_FILE_TESTS = (
    "skill_reference_form_invariant_test.py",
    "agent_toolkit_reference_invariant_test.py",
    "agent_toolkit_reference_headings_invariant_test.py",
    "agent-toolkit/file_time_comparison_invariant_test.py",
    "agent-toolkit/fixed_wait_limit_invariant_test.py",
)
"""マージキューの候補を実際に不合格にした、横断の試験。
全部（91本、約50秒）を渡すと、少数の試験の上限（`short_pytest.MAX_TARGETS`）を超えて共有の実行枠を待つ。
pyfltr: allow-comment(判断の理由)
"""


def _local_checks(root: pathlib.Path, base: str) -> list[list[str]]:
    """共有の実行枠は優先しても実行中の検証の終わりを待つため、短い検査はpyfltrとxdistを使わずに枠の外で動かす。
    枠を待った検査で、マージキューの全員が最長20分止まった（2026年12月25日）。 pyfltr: allow-comment(判断の理由)
    """
    python = [sys.executable, "-E"]
    manifests = git.output(["ls-files", "*.claude-plugin/plugin.json", "*.claude-plugin/marketplace.json"], root).splitlines()
    return [
        [*python, "scripts/check_file_lines.py", "--integration-base", base],
        [*python, "scripts/sync_generated_files.py"],
        ["git", "diff", "--exit-code", "--stat"],
        [*python, "scripts/removed_paths_check.py", base],
        [*python, "scripts/removed_names_check.py", base],
        [sys.executable, "-m", "pytest", "-q", "-rfE", *_CROSS_FILE_TESTS],
        ["bash", "scripts/validate-claude-plugins.sh", *manifests],
    ]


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
    code = subprocess.run(argv, cwd=root, check=False).returncode
    return FAILED if code else PASSED


def _failed_local_check(root: pathlib.Path, base: str) -> bool:
    for argv in _local_checks(root, base):
        code = subprocess.run(argv, cwd=root, check=False).returncode
        if code:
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


def verify(root: pathlib.Path, candidate: str, *, precheck: bool = False) -> int:
    if git.output(["rev-parse", "HEAD"], root) != candidate:
        print(f"merge-queue: HEADが候補{candidate}でない。候補をチェックアウトした作業ツリーで実行する。")
        return UNKNOWN
    git.run(["fetch", "--quiet", "origin", "develop"], root, check=True, timeout=60)
    base = git.output(["merge-base", candidate, "origin/develop"], root)
    if _lacks_release(candidate):
        return UNKNOWN
    if precheck:
        return PASSED
    if _failed_local_check(root, base):
        return FAILED
    changed = git.output(["diff", "--name-only", "--no-renames", base, candidate], root).splitlines()
    if result := _function_hooks_result(root, changed):
        return result
    if ci_candidate.required_reasons(changed):
        # ブランチをまとめた候補には成功記録がない。CIと同じ検査を手元でも待つと、マージキューの全員が遅れる。
        # pyfltr: allow-comment(判断の理由)
        code = ci_candidate.verify(None, prefix=_PREFIX, timeout=_CI_SECONDS, local_check=False)
        if (result := _CI_RESULTS.get(code, UNKNOWN)) != PASSED:
            # 手元の検査の間にリリースが入った候補は、待っても終わらない。 pyfltr: allow-comment(判断の理由)
            return UNKNOWN if result == PENDING and _lacks_release(candidate) else result
    return PASSED if pyfltr_precommit.main(["--integration", base]) == 0 else FAILED


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("candidate", help="候補の完全OID。HEADと同じでなければならない。")
    parser.add_argument("--precheck", action="store_true", help="短い時間で決まる前提だけを確かめる。")
    args = parser.parse_args(argv)
    try:
        return verify(pathlib.Path.cwd(), args.candidate, precheck=args.precheck)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"merge-queue: 候補を確かめられない: {ci_candidate._error_detail(error)}", file=sys.stderr)
        return UNKNOWN


if __name__ == "__main__":
    sys.exit(main())
