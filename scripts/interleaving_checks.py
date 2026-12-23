"""網羅検査ごとの対象ファイルと、CIが動かす範囲の一覧。  pyfltr: allow-comment

候補のCI（`.github/workflows/ci.yaml`の`interleaving`）は、変更に当たる検査の`candidate`を動かす。
毎日のAudit（`.github/workflows/audit.yaml`の`interleaving-full`）は、候補のCIに収まらない全範囲（`audit`）を動かす。
対象のファイルを足す・改名する・消す変更では、同じ変更でこの一覧を直す。
検査の内容と手元での実行は、`.claude/skills/<名前>-interleavings/SKILL.md`にある。
`select`と`audit-names`は依存を入れる前のjobで動くため、標準ライブラリだけを使う。
"""

import argparse
import dataclasses
import json
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]


@dataclasses.dataclass(frozen=True)
class Run:
    """pytestの1回の起動。  pyfltr: allow-comment"""

    tests: tuple[str, ...]
    variable: tuple[str, str] | None = None
    """検査の範囲を選ぶ環境変数の名前と値。なければ通常の範囲で動く。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class Check:
    """1つの網羅検査。  pyfltr: allow-comment"""

    name: str
    """スキルの名前から末尾の`-interleavings`を除いた名前。  pyfltr: allow-comment"""
    targets: tuple[str, ...]
    """変えたらこの検査を動かすファイル（リポジトリ相対）。検査のファイルも含む。  pyfltr: allow-comment"""
    candidate: tuple[Run, ...]
    audit: tuple[Run, ...] = ()
    """候補のCIに収まらない全範囲。空なら`candidate`が全範囲である。  pyfltr: allow-comment"""


_SERVER = "agent-toolkit/agent_toolkit/_agents_server"
_ATK = "agent-toolkit/agent_toolkit/_atk"
_GIT_SYNC = f"{_ATK}/git_sync_interleaving_test.py::test_every_interleaving_keeps_sync_contract"
_SHORT_GIT_SYNC = ("shared-clone", "conflict-shared-clone", "attach-separate-clones", "merge", "worker-external")
_MESSAGE_BOX = f"{_ATK}/loop/message_box_interleaving_test.py::test_every_interleaving_delivers_each_message_to_its_places"
_SHORT_MESSAGE_BOX = ("tell-two-supervisors", "addressed-two-supervisors", "keep-two-supervisors")

CHECKS = (
    Check(
        "forward-reconnect",
        targets=(
            f"{_SERVER}/service_forward.py",
            f"{_SERVER}/service_forward_link.py",
            f"{_SERVER}/service_generations.py",
            "agent-toolkit/agent_toolkit/_common/agents_generation_index.py",
            f"{_SERVER}/service_coordinator.py",
            f"{_SERVER}/service_acceptance.py",
            f"{_SERVER}/service_adoption.py",
            f"{_SERVER}/service_session_move.py",
            f"{_SERVER}/service_forward_reconnect_interleaving_test.py",
        ),
        candidate=(Run((f"{_SERVER}/service_forward_reconnect_interleaving_test.py",)),),
    ),
    Check(
        "git-sync",
        targets=(
            f"{_ATK}/git_sync.py",
            f"{_ATK}/git_sync_lock.py",
            f"{_ATK}/config_shared_merge.py",
            f"{_ATK}/wi/entry_merge.py",
            f"{_ATK}/wi/attachments.py",
            f"{_ATK}/git_sync_diagnostics.py",
            f"{_ATK}/wi/sync.py",
            f"{_ATK}/wi/background_sync.py",
            f"{_ATK}/wi/background_sync_test.py",
            f"{_ATK}/wi/archive.py",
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
            Run(
                (f"{_ATK}/git_sync_interleaving_test.py", f"{_ATK}/loop/message_box_interleaving_test.py"),
                ("AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS", "all"),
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
            f"{_ATK}/lane_cleanup.py",
            f"{_ATK}/loop/retired_lane_metrics.py",
            f"{_ATK}/lane_worktree_cleanup.py",
            f"{_ATK}/lane_retirement.py",
            f"{_ATK}/lane_integration.py",
            f"{_ATK}/lane_publication.py",
            f"{_ATK}/lane_deferred.py",
            f"{_ATK}/wi/deferred_merge.py",
            f"{_ATK}/wi/partial_record.py",
            f"{_ATK}/lane_integration_steps.py",
            f"{_ATK}/lane_integration_input.py",
            f"{_ATK}/lane_treatments.py",
            f"{_ATK}/lane_activity.py",
            f"{_ATK}/lane_allocation_interleaving_test.py",
            "scripts/integration_turn.py",
            "scripts/integration_turn_interleaving_test.py",
        ),
        candidate=(
            Run((f"{_ATK}/lane_allocation_interleaving_test.py",), ("AGENT_TOOLKIT_LANE_INTERLEAVINGS", "all")),
            Run(("scripts/integration_turn_interleaving_test.py",)),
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
            f"{_ATK}/loop/drain.py",
            f"{_ATK}/loop/glatasks_request.py",
            f"{_ATK}/loop/merge_wait.py",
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
        audit=(Run((f"{_ATK}/loop/supervisor_interleaving_test.py",), ("AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS", "all")),),
    ),
    Check(
        "rotation-receipt",
        targets=(
            f"{_SERVER}/delegation_ownership.py",
            f"{_SERVER}/service_handoff.py",
            "agent-toolkit/agent_toolkit/_common/session_registry.py",
            f"{_SERVER}/service_context.py",
            f"{_SERVER}/service_session_control.py",
            f"{_SERVER}/service_session_local.py",
            f"{_SERVER}/service_start_requests.py",
            f"{_SERVER}/agents_wait.py",
            f"{_SERVER}/wait_journal.py",
            f"{_SERVER}/wait_journal_test.py",
            f"{_SERVER}/wait_origins.py",
            f"{_SERVER}/retained_results.py",
            f"{_SERVER}/wait_summary.py",
            f"{_SERVER}/delegation_ownership_test.py",
            f"{_SERVER}/service_handoff_lineage_test.py",
            f"{_SERVER}/service_handoff_successor_test.py",
            f"{_SERVER}/rotation_receipt_model_test.py",
            f"{_SERVER}/agents_wait_journal_test.py",
        ),
        candidate=(Run((f"{_SERVER}/rotation_receipt_model_test.py",)),),
    ),
    Check(
        "runner-agent",
        targets=(
            "agent-toolkit/agent_toolkit/_common/agents_db.py",
            f"{_SERVER}/runner.py",
            f"{_SERVER}/conversation_inputs.py",
            f"{_SERVER}/runner_wait.py",
            f"{_SERVER}/runner_interleaving_test.py",
        ),
        candidate=(Run((f"{_SERVER}/runner_interleaving_test.py",)),),
        audit=(Run((f"{_SERVER}/runner_interleaving_test.py",), ("AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS", "all")),),
    ),
    Check(
        "service-update",
        targets=(
            f"{_SERVER}/service_coordinator.py",
            f"{_SERVER}/service_acceptance.py",
            f"{_SERVER}/service_adoption.py",
            f"{_SERVER}/service_session_move.py",
            f"{_SERVER}/service_turns.py",
            f"{_SERVER}/service_update_interleaving_test.py",
        ),
        candidate=(
            Run(
                (f"{_SERVER}/service_update_interleaving_test.py",),
                ("AGENT_TOOLKIT_SERVICE_UPDATE_INTERLEAVINGS", "all"),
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


def _run(names: list[str], *, full: bool) -> int:
    failed = []
    for check in CHECKS:
        if check.name not in names:
            continue
        for run in (full and check.audit) or check.candidate:
            print(f"網羅検査: {check.name} {' '.join(run.tests)}", flush=True)
            argv = [sys.executable, "-m", "pytest", "-s", "-n0", "-p", "no:cacheprovider", *run.tests]
            environment = {**os.environ, **dict([run.variable] if run.variable else [])}
            if subprocess.run(argv, cwd=ROOT, env=environment, check=False).returncode:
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
    args = parser.parse_args(argv)
    if args.command == "select":
        print(" ".join(_select_since(args.base)))
    elif args.command == "audit-names":
        print(json.dumps([check.name for check in CHECKS if check.audit]))
    else:
        return _run(args.names, full=args.full)
    return 0


if __name__ == "__main__":
    sys.exit(main())
