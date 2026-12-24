"""網羅検査ごとの対象ファイルと、CIが動かす範囲の一覧。  pyfltr: allow-comment

候補のCI（`.github/workflows/ci.yaml`の`interleaving`）は、変更に当たる検査の`candidate`を動かす。
毎日のAudit（`.github/workflows/audit.yaml`の`interleaving-full`）は、候補のCIに収まらない全範囲（`audit`）を動かす。
対象のファイルを足す・改名する・消す変更では、同じ変更でこの一覧を直す。
検査の内容と手元での実行は、`.claude/skills/<名前>-interleavings/SKILL.md`にある。
網羅検査の実行枠はホストに1つで、pytestの終了まで放されない。
そこで`run --full`は、全範囲（`audit`）の重いシナリオを、10分ほどを目安に区切って別のpytestで動かす。
合間に、待っている別の検査を通す。
細かく分けるほど枠に並び直す回数が増え、自分の終わりが遅れるため、短いシナリオは何件かずつまとめる。
シナリオを足すうちに長くなっても枠を持ち続けないよう、全範囲には区切らない指定を設けない。
この起動の外側で枠を取ると合間に譲れない。
そのため、`atk run-command`などで包んでも外側は枠を取らない（`agent_toolkit._common.short_pytest`）。
`select`と`audit-names`は依存を入れる前のjobで動くため、標準ライブラリだけを使う。
"""

import argparse
import dataclasses
import json
import os
import pathlib
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]


@dataclasses.dataclass(frozen=True)
class Run:
    """pytestの1回の起動。  pyfltr: allow-comment"""

    tests: tuple[str, ...]
    variable: tuple[str, str] | None = None
    """検査の範囲を選ぶ環境変数の名前と値。なければ通常の範囲で動く。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class SectionedRun(Run):
    """重いシナリオを区切って、別々のpytestで動かす起動。  pyfltr: allow-comment"""

    heavy_per_section: int = dataclasses.field(kw_only=True)
    """1回のpytestで動かす重いシナリオの数。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class Check:
    """1つの網羅検査。  pyfltr: allow-comment"""

    name: str
    """スキルの名前から末尾の`-interleavings`を除いた名前。  pyfltr: allow-comment"""
    targets: tuple[str, ...]
    """変えたらこの検査を動かすファイル（リポジトリ相対）。検査のファイルも含む。  pyfltr: allow-comment"""
    candidate: tuple[Run, ...]
    audit: tuple[SectionedRun, ...] = ()
    """候補のCIに収まらない全範囲。空なら`candidate`が全範囲である。  pyfltr: allow-comment"""


_SERVER = "agent-toolkit/agent_toolkit/_agents_server"
_ATK = "agent-toolkit/agent_toolkit/_atk"
_GIT_SYNC = f"{_ATK}/git_sync_interleaving_test.py::test_every_interleaving_keeps_sync_contract"
_SHORT_GIT_SYNC = ("shared-clone", "conflict-shared-clone", "attach-separate-clones", "merge", "worker-external")
_MESSAGE_BOX = f"{_ATK}/loop/message_box_interleaving_test.py::test_every_interleaving_delivers_each_message_to_its_places"
_SHORT_MESSAGE_BOX = ("tell-two-supervisors", "addressed-two-supervisors", "keep-two-supervisors")

CHECKS = (
    Check(
        "git-sync",
        targets=(
            f"{_ATK}/git_sync.py",
            f"{_ATK}/git_sync_lock.py",
            f"{_ATK}/config_shared_merge.py",
            f"{_ATK}/interrupted_save.py",
            f"{_ATK}/wi/entry_merge.py",
            f"{_ATK}/wi/attachments.py",
            f"{_ATK}/git_sync_diagnostics.py",
            f"{_ATK}/detached_commit.py",
            f"{_ATK}/wi/sync.py",
            f"{_ATK}/wi/background_sync.py",
            f"{_ATK}/wi/background_sync_test.py",
            f"{_ATK}/wi/background_sync_refused_test.py",
            f"{_ATK}/wi/archive.py",
            f"{_ATK}/wi/archive_merge.py",
            f"{_ATK}/wi/archive_merge_test.py",
            f"{_ATK}/wi/archive_writer.py",
            f"{_ATK}/wi/archive_writer_test.py",
            f"{_ATK}/wi/restore.py",
            f"{_ATK}/wi/restore_test.py",
            f"{_ATK}/wi/bulk_sync.py",
            f"{_ATK}/wi/bulk_sync_test.py",
            f"{_ATK}/wi/mutations/transitions.py",
            f"{_ATK}/wi/mutations/targets.py",
            f"{_ATK}/wi/legacy.py",
            f"{_ATK}/wi/filenames.py",
            f"{_ATK}/wi/mutations/transition_preflight.py",
            "agent-toolkit/agent_toolkit/_git/command.py",
            "agent-toolkit/agent_toolkit/_git/environment.py",
            f"{_ATK}/git_sync_interleaving_test.py",
            f"{_ATK}/git_sync_push_retry_bounded_test.py",
            f"{_ATK}/loop/message_box.py",
            f"{_ATK}/loop/message_box_interleaving_test.py",
        ),
        candidate=(
            Run(
                (
                    *(f"{_GIT_SYNC}[{key}]" for key in _SHORT_GIT_SYNC),
                    *(f"{_MESSAGE_BOX}[{key}]" for key in _SHORT_MESSAGE_BOX),
                ),
                ("AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS", "all"),
            ),
        ),
        audit=(
            SectionedRun(
                (f"{_ATK}/git_sync_interleaving_test.py", f"{_ATK}/loop/message_box_interleaving_test.py"),
                ("AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS", "all"),
                heavy_per_section=4,
            ),
        ),
    ),
    Check(
        "lane-allocation",
        targets=(
            f"{_ATK}/lane_create.py",
            f"{_ATK}/lane_claims.py",
            f"{_ATK}/lane_merge_groups.py",
            f"{_ATK}/publisher.py",
            f"{_ATK}/publisher_gate.py",
            f"{_ATK}/lane_records.py",
            f"{_ATK}/wi/assignments.py",
            f"{_ATK}/lane_cleanup.py",
            f"{_ATK}/loop/retired_lane_metrics.py",
            f"{_ATK}/lane_worktree_cleanup.py",
            f"{_ATK}/lane_retirement.py",
            f"{_ATK}/lane_submit.py",
            f"{_ATK}/lane_integration.py",
            f"{_ATK}/lane_publication.py",
            f"{_ATK}/lane_deferred.py",
            f"{_ATK}/wi/deferred_merge.py",
            f"{_ATK}/wi/partial_record.py",
            f"{_ATK}/lane_integration_steps.py",
            f"{_ATK}/lane_integration_input.py",
            f"{_ATK}/lane_treatments.py",
            f"{_ATK}/worktree_usage.py",
            f"{_ATK}/lane_allocation_interleaving_test.py",
            f"{_ATK}/lane_merge_queue.py",
            f"{_ATK}/lane_merge_queue_interleaving_test.py",
        ),
        candidate=(
            Run(
                (f"{_ATK}/lane_allocation_interleaving_test.py", f"{_ATK}/lane_merge_queue_interleaving_test.py"),
                ("AGENT_TOOLKIT_LANE_INTERLEAVINGS", "all"),
            ),
        ),
    ),
    Check(
        "operation-approval",
        targets=(
            f"{_ATK}/wi/operation_permissions.py",
            "agent-toolkit/agent_toolkit/_common/operation_approvals.py",
            "agent-toolkit/agent_toolkit/_common/session_state.py",
            f"{_ATK}/wi/operation_permissions_interleaving_test.py",
        ),
        candidate=(
            Run(
                (f"{_ATK}/wi/operation_permissions_interleaving_test.py",),
                ("AGENT_TOOLKIT_OPERATION_APPROVAL_INTERLEAVINGS", "all"),
            ),
        ),
    ),
    Check(
        "process-loop-supervisor",
        targets=(
            f"{_ATK}/loop/audit_requests.py",
            f"{_ATK}/loop_state/drain.py",
            f"{_ATK}/loop/glatasks_request.py",
            f"{_ATK}/loop/neglect.py",
            f"{_ATK}/loop/periodic.py",
            f"{_ATK}/loop/supervisor.py",
            f"{_ATK}/loop/supervisor_audit.py",
            f"{_ATK}/loop/supervisor_budget.py",
            f"{_ATK}/loop/supervisor_commands.py",
            f"{_ATK}/loop/supervisor_drain.py",
            f"{_ATK}/loop/supervisor_handoff.py",
            f"{_ATK}/loop/supervisor_inbox.py",
            f"{_ATK}/loop/supervisor_interleaving_test.py",
            f"{_ATK}/loop/supervisor_limits.py",
            f"{_ATK}/loop/supervisor_lines.py",
            f"{_ATK}/loop/supervisor_payg.py",
            f"{_ATK}/loop/supervisor_records.py",
            f"{_ATK}/loop/supervisor_streaks.py",
            f"{_ATK}/loop/supervisor_wakes.py",
            "agent-toolkit/agent_toolkit/_testing/supervisor_explorer_support.py",
            "agent-toolkit/agent_toolkit/_testing/supervisor_world_support.py",
        ),
        candidate=(Run((f"{_ATK}/loop/supervisor_interleaving_test.py",)),),
        audit=(
            SectionedRun(
                (f"{_ATK}/loop/supervisor_interleaving_test.py",),
                ("AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS", "all"),
                heavy_per_section=1,
            ),
        ),
    ),
    Check(
        "runner-agent",
        targets=(
            "agent-toolkit/agent_toolkit/_common/agents_db.py",
            "agent-toolkit/agent_toolkit/_common/agents_replies.py",
            f"{_SERVER}/runner.py",
            f"{_SERVER}/runner_answers.py",
            f"{_SERVER}/runner_manager.py",
            f"{_SERVER}/runner_requests.py",
            f"{_SERVER}/conversation_inputs.py",
            f"{_SERVER}/unread_sends.py",
            f"{_SERVER}/runner_wait.py",
            f"{_SERVER}/runner_interleaving_test.py",
        ),
        candidate=(Run((f"{_SERVER}/runner_interleaving_test.py",)),),
        audit=(
            SectionedRun(
                (f"{_SERVER}/runner_interleaving_test.py",),
                ("AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS", "all"),
                heavy_per_section=2,
            ),
        ),
    ),
)


def select(paths: set[str]) -> list[str]:
    return [check.name for check in CHECKS if not paths.isdisjoint(check.targets)]


def _changed(base: str) -> set[str]:
    output = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", "-z", f"{base}...HEAD", "--"],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
    ).stdout
    return {path for path in output.split("\0") if path}


def _select_since(base: str) -> list[str]:
    try:
        return select(_changed(base))
    except subprocess.CalledProcessError as error:
        print(f"{base}と比べられないため、全部の網羅検査を選ぶ: {error.stderr.strip()}", file=sys.stderr)
        return [check.name for check in CHECKS]


_NO_TESTS = 5
"""選んだ試験が1件もないときのpytestの終了コード。  pyfltr: allow-comment"""


def _pytest(arguments: list[str], environment: dict[str, str], *, collect: bool = False) -> subprocess.CompletedProcess[str]:
    base = ["--collect-only", "-q"] if collect else ["-s"]
    argv = [sys.executable, "-m", "pytest", *base, "-n0", "-p", "no:cacheprovider", *arguments]
    stdout = subprocess.PIPE if collect else None
    return subprocess.run(argv, cwd=ROOT, env=environment, check=False, stdout=stdout, text=True)


def _run_sections(tests: list[str], environment: dict[str, str], size: int) -> bool:
    """重いシナリオを`size`件ずつ、残りを1回で動かし、全部の成否を返す。  pyfltr: allow-comment"""
    collected = _pytest(["-m", "heavy_scenario", *tests], environment, collect=True)
    if collected.returncode not in (0, _NO_TESTS):
        print(collected.stdout)
        return False
    heavy = [line for line in collected.stdout.splitlines() if "::" in line]
    batches = [heavy[start : start + size] for start in range(0, len(heavy), size)]
    total = len(batches) + 1
    passed = True
    for number, arguments in enumerate([*batches, ["-m", "not heavy_scenario", *tests]], 1):
        print(f"区切り {number}/{total}: {' '.join(arguments)}", flush=True)
        started = time.monotonic()
        code = _pytest(arguments, environment).returncode
        # 残りが1件もないのは正常だが、集めた重いシナリオが動かないのは誤りである。  pyfltr: allow-comment
        passed &= code == 0 or (code == _NO_TESTS and number == total)
        print(f"区切り {number}/{total}: 終了{code}、枠の待ちを含めて{time.monotonic() - started:.0f}秒", flush=True)
    return passed


def _run(names: list[str], *, full: bool, file: str | None = None) -> int:
    failed = []
    for check in CHECKS:
        if check.name not in names:
            continue
        for run in (full and check.audit) or check.candidate:
            tests = [test for test in run.tests if file is None or test.partition("::")[0].endswith(file)]
            if not tests:
                continue
            print(f"網羅検査: {check.name} {' '.join(tests)}", flush=True)
            environment = {**os.environ, **dict([run.variable] if run.variable else [])}
            if isinstance(run, SectionedRun):
                passed = _run_sections(tests, environment, run.heavy_per_section)
            else:
                passed = _pytest(tests, environment).returncode == 0
            if not passed:
                failed.append(check.name)
    if failed:
        skills = "、".join(f".claude/skills/{name}-interleavings/SKILL.md" for name in dict.fromkeys(failed))
        print(f"失敗した網羅検査がある。次の操作: 上の反例を、{skills}の「欠陥と検証の誤りの区別」に従って調べる。")
    return int(bool(failed))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="変更に当たる網羅検査を選んで動かす。")
    commands = parser.add_subparsers(dest="command", required=True)
    selecting = commands.add_parser("select", help="比較元からHEADまでの変更に当たる検査の名前を、空白で区切って出す。")
    selecting.add_argument("base", help="比較元のcommit。HEADとの分岐点から後の変更だけを見る。")
    commands.add_parser("audit-names", help="毎日のAuditで全範囲を動かす検査の名前を、JSONの配列で出す。")
    running = commands.add_parser("run", help="検査を動かす。")
    running.add_argument("names", nargs="+", choices=[check.name for check in CHECKS])
    running.add_argument("--full", action="store_true", help="候補のCIの範囲でなく、全範囲を動かす。")
    running.add_argument("--file", help="一覧の試験のうち、この名前で終わるファイルだけを動かす。")
    args = parser.parse_args(argv)
    if args.command == "select":
        print(" ".join(_select_since(args.base)))
    elif args.command == "audit-names":
        print(json.dumps([check.name for check in CHECKS if check.audit]))
    else:
        files = {
            test.partition("::")[0]
            for check in CHECKS
            if check.name in args.names
            for run in (args.full and check.audit) or check.candidate
            for test in run.tests
        }
        if args.file is not None and not any(name.endswith(args.file) for name in files):
            parser.error(f"{args.file}で終わる試験のファイルがない。次のどれかを指定する: {' '.join(sorted(files))}")
        return _run(args.names, full=args.full, file=args.file)
    return 0


if __name__ == "__main__":
    sys.exit(main())
