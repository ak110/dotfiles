"""毎日のAudit（`.github/workflows/audit.yaml`の`interleaving-full`）は、候補のCIに収まらない全範囲（`audit`）を動かす。
対象のファイルを足す・改名する・消す変更では、同じ変更でこの一覧を直す。
そこで`run --full`は、全範囲の重いシナリオを何件かずつ区切って別のpytestで動かし、合間に、待っている別の試験を通す。
シナリオを足すうちに長くなっても枠を持ち続けないよう、全範囲には区切らない指定を設けない。
`select`と`audit-names`は依存を入れる前のジョブで動くため、標準ライブラリだけを使う。 pyfltr: allow-comment(連動先)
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
    tests: tuple[str, ...]
    variable: tuple[str, str] | None = None


@dataclasses.dataclass(frozen=True)
class SectionedRun(Run):
    heavy_per_section: int = dataclasses.field(kw_only=True)


@dataclasses.dataclass(frozen=True)
class Check:
    name: str
    targets: tuple[str, ...]
    candidate: tuple[Run, ...]
    audit: tuple[SectionedRun, ...] = ()


_SERVER = "agent-toolkit/agent_toolkit/_agents_server"
_ATK = "agent-toolkit/agent_toolkit/_atk"
_GIT_SYNC = f"{_ATK}/git_sync_interleaving_test.py::test_every_interleaving_keeps_sync_contract"
_SHORT_GIT_SYNC = (
    "shared-clone",
    "conflict-shared-clone",
    "attach-separate-clones",
    "merge",
    "worker-external",
    "adopt-attach",
    "attach-reopen",
)
_MESSAGE_BOX = f"{_ATK}/loop/message_box_interleaving_test.py::test_every_interleaving_delivers_each_message_to_its_places"
_SHORT_MESSAGE_BOX = ("tell-two-supervisors", "addressed-two-supervisors")
_SUPERVISOR = (
    f"{_ATK}/loop/supervisor_interleaving_test.py",
    f"{_ATK}/loop/supervisor_audit_interleaving_test.py",
    f"{_ATK}/loop/scheduled_release_interleaving_test.py",
)

CHECKS = (
    Check(
        "git-sync",
        targets=(
            f"{_ATK}/git_sync.py",
            f"{_ATK}/git_sync_lock.py",
            f"{_ATK}/sync_record.py",
            f"{_ATK}/sync_record_test.py",
            f"{_ATK}/notes_merge.py",
            f"{_ATK}/notes_merge_test.py",
            f"{_ATK}/config_shared_merge.py",
            f"{_ATK}/interrupted_save.py",
            f"{_ATK}/wi_save.py",
            f"{_ATK}/wi/frontmatter.py",
            f"{_ATK}/wi/entry_merge.py",
            f"{_ATK}/wi/conflict_copy.py",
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
            f"{_ATK}/wi/cli.py",
            f"{_ATK}/wi/mutations/transition_cli.py",
            f"{_ATK}/wi/mutations/transitions.py",
            f"{_ATK}/wi/mutations/targets.py",
            f"{_ATK}/wi/legacy.py",
            f"{_ATK}/wi/filenames.py",
            f"{_ATK}/wi/mutations/transition_preflight.py",
            "agent-toolkit/agent_toolkit/_git/command.py",
            "agent-toolkit/agent_toolkit/_git/environment.py",
            f"{_ATK}/git_sync_interleaving_test.py",
            f"{_ATK}/git_sync_push_retry_bounded_test.py",
            "agent-toolkit/agent_toolkit/_testing/git_sync_judgment_support.py",
            "agent-toolkit/agent_toolkit/_testing/git_sync_world_support.py",
            f"{_ATK}/loop/message_box.py",
            f"{_ATK}/message_records.py",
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
            f"{_ATK}/lane_judgment.py",
            f"{_ATK}/lane_publication.py",
            f"{_ATK}/lane_settlement.py",
            f"{_ATK}/wi/partial_record.py",
            f"{_ATK}/lane_integration_steps.py",
            f"{_ATK}/lane_integration_input.py",
            f"{_ATK}/lane_treatments.py",
            f"{_ATK}/worktree_usage.py",
            f"{_ATK}/lane_allocation_interleaving_test.py",
            f"{_ATK}/lane_merge_queue.py",
            f"{_ATK}/lane_merge_queue_interleaving_test.py",
            "agent-toolkit/agent_toolkit/_testing/lane_allocation_judgment_support.py",
            "agent-toolkit/agent_toolkit/_testing/lane_allocation_world_support.py",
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
            f"{_ATK}/loop/failure_kinds.py",
            f"{_ATK}/loop/glatasks_request.py",
            f"{_ATK}/loop/neglect.py",
            f"{_ATK}/loop/periodic.py",
            f"{_ATK}/loop/publication_workers.py",
            f"{_ATK}/publication_mark.py",
            f"{_ATK}/loop/scheduled_release.py",
            f"{_ATK}/wi/process_loop_release.py",
            "agent-toolkit/agent_toolkit/_testing/scheduled_release_support.py",
            f"{_ATK}/loop/scheduled_release_interleaving_test.py",
            f"{_ATK}/loop/supervisor.py",
            f"{_ATK}/loop/supervisor_audit.py",
            f"{_ATK}/loop/supervisor_audit_interleaving_test.py",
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
            "agent-toolkit/agent_toolkit/_common/stop_reasons.py",
            "agent-toolkit/agent_toolkit/_testing/launch_stops_support.py",
            "agent-toolkit/agent_toolkit/_testing/supervisor_explorer_support.py",
            "agent-toolkit/agent_toolkit/_testing/supervisor_world_support.py",
        ),
        candidate=(Run(_SUPERVISOR),),
        audit=(
            SectionedRun(
                _SUPERVISOR,
                ("AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS", "all"),
                heavy_per_section=1,
            ),
        ),
    ),
    Check(
        "runner-agent",
        targets=(
            "agent-toolkit/agent_toolkit/_common/agents_db.py",
            "agent-toolkit/agent_toolkit/_common/agents_db_reads.py",
            "agent-toolkit/agent_toolkit/_common/agents_db_storage.py",
            "agent-toolkit/agent_toolkit/_common/agents_replacement.py",
            "agent-toolkit/agent_toolkit/_common/agents_replies.py",
            f"{_SERVER}/manager.py",
            f"{_SERVER}/manager_resume.py",
            f"{_SERVER}/opening_guard.py",
            f"{_SERVER}/resume_waits.py",
            f"{_SERVER}/session_state.py",
            f"{_SERVER}/turn_state.py",
            f"{_SERVER}/runner.py",
            f"{_SERVER}/runner_answers.py",
            f"{_SERVER}/runner_manager.py",
            f"{_SERVER}/runner_requests.py",
            f"{_SERVER}/conversation_inputs.py",
            f"{_SERVER}/unread_sends.py",
            f"{_SERVER}/runner_wait.py",
            f"{_SERVER}/state.py",
            f"{_SERVER}/wait_output.py",
            "agent-toolkit/agent_toolkit/_common/session_registry.py",
            f"{_SERVER}/runner_interleaving_test.py",
            "agent-toolkit/agent_toolkit/_testing/runner_world_support.py",
        ),
        candidate=(
            Run(
                (f"{_SERVER}/runner_interleaving_test.py",),
                ("AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS", "short"),
            ),
        ),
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
        print(f"{base}と比べられないため、全部の総当たり試験を選ぶ: {error.stderr.strip()}", file=sys.stderr)
        return [check.name for check in CHECKS]


def skill_notice(base: str) -> str | None:
    names = _select_since(base)
    if not names:
        return None
    skills = "、".join(f"{name}（.claude/skills/{name}-interleavings/SKILL.md）" for name in names)
    return (
        f"変更に当たる総当たり試験: {skills}\n"
        "次の操作: 順序・ロック・保存の仕方を変えたなら、実行レビューの前に、示したスキルを読んで試験を動かす"
        "（文面や型だけの変更なら要らない）"
    )


_NO_TESTS = 5


def _argv(arguments: list[str], *, collect: bool = False) -> list[str]:
    base = ["--collect-only", "-q"] if collect else ["-s"]
    return [sys.executable, "-m", "pytest", *base, "-n0", "-p", "no:cacheprovider", *arguments]


def _pytest(arguments: list[str], environment: dict[str, str], *, collect: bool = False) -> subprocess.CompletedProcess[str]:
    stdout = subprocess.PIPE if collect else None
    return subprocess.run(_argv(arguments, collect=collect), cwd=ROOT, env=environment, check=False, stdout=stdout, text=True)


def _run_sections(tests: list[str], environment: dict[str, str], size: int) -> bool:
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
        passed &= code == 0 or (code == _NO_TESTS and number == total)
        print(f"区切り {number}/{total}: 終了{code}、枠の待ちを含めて{time.monotonic() - started:.0f}秒", flush=True)
    return passed


def _run_parallel(selected: list[tuple[str, list[str]]], environment: dict[str, str], jobs: int) -> list[str]:
    from agent_toolkit._common import short_pytest  # noqa: PLC0415

    tests = [test for _, targets in selected for test in targets]
    print(f"総当たり試験: {' '.join(name for name, _ in selected)}（同時に{jobs}件）", flush=True)
    # 失敗の打ち切りを残すと、1つの検査の失敗だけで、ほかの検査の失敗が分からないまま終わる。 pyfltr: allow-comment(判断の理由)
    options = ["-v", "-n", str(jobs), "--dist=worksteal", "--maxfail=0", "-p", "no:cacheprovider"]
    failures = []
    # 総当たり試験の枠は1つしかない。親が持つと、子のpytestは枠を待たずに動く。 pyfltr: allow-comment(外部制約)
    with (
        short_pytest.hold(label="interleaving-checks", directory=short_pytest.exhaustive_lock_dir()),
        subprocess.Popen(
            [sys.executable, "-m", "pytest", *options, *tests],
            cwd=ROOT,
            env={**environment, short_pytest.EXHAUSTIVE_PARALLEL_ENV: "1", "PYTHONIOENCODING": "utf-8"},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        ) as process,
    ):
        assert process.stdout is not None
        for line in process.stdout:
            print(line, end="", flush=True)
            if line.startswith(("FAILED ", "ERROR ")):
                failures.append(line)
    if process.returncode == 0:
        return []
    failed = [
        name for name, targets in selected if any(target.partition("::")[0] in line for target in targets for line in failures)
    ]
    return failed or [name for name, _ in selected]


def _run(names: list[str], *, full: bool, file: str | None = None, jobs: int = 1) -> int:
    failed = []
    parallel: list[tuple[str, list[str]]] = []
    merged = dict(os.environ)
    for check in CHECKS:
        if check.name not in names:
            continue
        for run in (full and check.audit) or check.candidate:
            tests = [test for test in run.tests if file is None or test.partition("::")[0].endswith(file)]
            if not tests:
                continue
            variable = dict([run.variable] if run.variable else [])
            if jobs > 1:
                parallel.append((check.name, tests))
                merged.update(variable)
                continue
            environment = {**os.environ, **variable}
            print(f"総当たり試験: {check.name} {' '.join(tests)}", flush=True)
            if isinstance(run, SectionedRun):
                passed = _run_sections(tests, environment, run.heavy_per_section)
            else:
                passed = _pytest(tests, environment).returncode == 0
            if not passed:
                failed.append(check.name)
    if parallel:
        failed = _run_parallel(parallel, merged, jobs)
    if failed:
        skills = "、".join(f".claude/skills/{name}-interleavings/SKILL.md" for name in dict.fromkeys(failed))
        print(
            f"失敗した総当たり試験がある。次の操作: 上の反例を、{skills}と、"
            ".claude/skills/develop-dotfiles/references/verification-execution.mdの"
            "「総当たり試験の変異と記録」に従って調べる。"
        )
    return int(bool(failed))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="変更に当たる総当たり試験を選んで動かす。")
    commands = parser.add_subparsers(dest="command", required=True)
    selecting = commands.add_parser("select", help="比較元からHEADまでの変更に当たる試験の名前を、空白で区切って出す。")
    selecting.add_argument("base", help="比較元のコミット。HEADとの分岐点から後の変更だけを見る。")
    commands.add_parser("audit-names", help="毎日のAuditで全範囲を動かす試験の名前を、JSONの配列で出す。")
    running = commands.add_parser("run", help="試験を動かす。")
    running.add_argument("names", nargs="+", choices=[check.name for check in CHECKS])
    running.add_argument("--full", action="store_true", help="候補のCIの範囲でなく、全範囲を動かす。")
    running.add_argument("--file", help="一覧の試験のうち、この名前で終わるファイルだけを動かす。")
    running.add_argument("--jobs", type=int, default=1, help="同時に動かす試験の場面の数。候補のCIが使う（既定は1）。")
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
        if args.jobs < 1 or (args.full and args.jobs > 1):
            parser.error("--jobsには1以上を指定する。--fullは枠を区切りごとに放すため、1つずつ動かす")
        return _run(args.names, full=args.full, file=args.file, jobs=args.jobs)
    return 0


if __name__ == "__main__":
    sys.exit(main())
