"""網羅検査へ既知の誤り（変異）を1つずつ適用し、各検査が今もその誤りを検出できるかを確かめる。  pyfltr: allow-comment

変異は各網羅検査のファイルが定義し、専用の環境変数で選ぶ（部品は`agent_toolkit/_testing/interleaving_mutants.py`）。
本スクリプトは`MUTANTS`の各変異について検査を別プロセスのpytestで実行し、次をすべて満たすときだけ検出とする。

- 検査が変異の適用を出力した（変異が黙って当たらなかった実行を検出と数えない）。
- 差し替え先が見つからない失敗（`MissingTarget`）が出ていない。
- pytestが試験の失敗（終了コード1）で終わり、期待する性質の違反（`Mutant.violation`）が出力にある。

適用した変異を検出しなかった場合と、検査が終わらず判定できなかった場合を、別々の注釈と件数で示す。どちらも終了1とする。
毎日の定期workflow（`.github/workflows/audit.yaml`の`interleaving-mutants`）と手元から実行する。
変異の内容と期待する失敗は、各検査のスキル（`.claude/skills/*-interleavings/SKILL.md`）の「検査が働く証拠」にある。
"""

import argparse
import dataclasses
import enum
import os
import pathlib
import subprocess
import sys
import time

from agent_toolkit._common import process_tree, short_pytest
from agent_toolkit._common.rejection import Check
from agent_toolkit._testing.interleaving_mutants import APPLIED, MissingTarget
from pyfltr.command import execution_slot

ROOT = pathlib.Path(__file__).resolve().parents[1]
TIMEOUT_SECONDS = 600
"""枠を取得してから適用する変異1つの検査の上限。正常時の最長（実Gitを使う検査）は約10秒である。  pyfltr: allow-comment"""


@dataclasses.dataclass(frozen=True)
class Mutant:
    """1つの変異と、それを当てる検査。  pyfltr: allow-comment"""

    path: str
    """検査のファイル（リポジトリ相対）。  pyfltr: allow-comment"""
    variable: str
    name: str
    violation: str
    """検査が出力する、期待する性質の違反の文字列。例外で落ちた失敗を検出と数えないために照合する。  pyfltr: allow-comment"""
    tests: tuple[str, ...] = ()
    """実行する試験のnode IDの`::`以降。空ならファイル全体を実行する。  pyfltr: allow-comment"""
    extended: tuple[tuple[str, str], ...] = ()
    """通常の範囲では検出できない検査に付ける、拡張の範囲の環境変数。

    理由はスキルの「検査が働く証拠」にある。  pyfltr: allow-comment
    """

    def argv(self) -> list[str]:
        targets = [f"{self.path}::{test}" for test in self.tests] or [self.path]
        # 変異で探索が広がった試験を通常の1件ごとの上限で打ち切らず、検査全体の上限に合わせる。  # pyfltr: allow-comment
        # 検出には違反が1件あればよいので、最初に落ちた試験で終える。  # pyfltr: allow-comment
        options = ["-s", "-n0", "-x", "-p", "no:cacheprovider", f"--timeout={TIMEOUT_SECONDS}"]
        return [sys.executable, "-m", "pytest", *options, *targets]

    def environment(self) -> dict[str, str]:
        return {**os.environ, **dict(self.extended), self.variable: self.name}


_SERVER = "agent-toolkit/agent_toolkit/_agents_server"
_ATK = "agent-toolkit/agent_toolkit/_atk"
MUTANTS = (
    Mutant(
        f"{_SERVER}/runner_interleaving_test.py",
        "AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS_MUTANT",
        "resend-taken",
        "性質1: 同じ依頼を2回実行した",
        ("test_every_kill_and_arrival_keeps_requests_and_results[send]",),
    ),
    Mutant(
        f"{_SERVER}/runner_interleaving_test.py",
        "AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS_MUTANT",
        "drop-late-send",
        "性質4: runnerを起動し直しても仕事がなくならない",
        ("test_every_kill_and_arrival_keeps_requests_and_results[send]",),
    ),
    Mutant(
        f"{_SERVER}/runner_interleaving_test.py",
        "AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS_MUTANT",
        "leave-open-on-close",
        "性質2: 返答のない依頼が残った",
        ("test_every_kill_and_arrival_keeps_requests_and_results[close]",),
    ),
    Mutant(
        f"{_SERVER}/runner_interleaving_test.py",
        "AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS_MUTANT",
        "consume-before-print",
        "結果を待機が0回出力した",
        ("test_every_kill_and_arrival_keeps_requests_and_results[wait-killed-before-print]",),
    ),
    Mutant(
        f"{_SERVER}/runner_interleaving_test.py",
        "AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS_MUTANT",
        "drop-previous-result",
        "性質3: 次のturnの前に終わったturnの結果が届かない",
        ("test_every_kill_and_arrival_keeps_requests_and_results[send-held]",),
    ),
    Mutant(
        f"{_SERVER}/runner_interleaving_test.py",
        "AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS_MUTANT",
        "forget-conversation",
        "性質3: 実行した依頼の結果が届かない",
        ("test_every_kill_and_arrival_keeps_requests_and_results[replace]",),
    ),
    Mutant(
        f"{_SERVER}/runner_interleaving_test.py",
        "AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS_MUTANT",
        "settle-steered",
        "性質2: 受け付けた依頼を実行していない",
        ("test_every_kill_and_arrival_keeps_requests_and_results[send-unread]",),
    ),
    Mutant(
        f"{_SERVER}/runner_interleaving_test.py",
        "AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS_MUTANT",
        "hide-waiting-replacement",
        "性質6: 始まる前の交代を持つ担当が、終わった担当に見えた",
        ("test_every_kill_and_arrival_keeps_requests_and_results[replace]",),
    ),
    Mutant(
        f"{_SERVER}/runner_interleaving_test.py",
        "AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS_MUTANT",
        "silent-failed-opening",
        "を、頼んだ側へ0件知らせた",
        ("test_every_kill_and_arrival_keeps_requests_and_results[none]",),
    ),
    Mutant(
        f"{_SERVER}/runner_interleaving_test.py",
        "AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS_MUTANT",
        "drop-last-turn",
        "性質7: 前の会話の追送の、後任への載せ方が違う",
        ("test_every_kill_and_arrival_keeps_requests_and_results[renew-received]",),
    ),
    *(
        Mutant(
            f"{_SERVER}/runner_interleaving_test.py",
            "AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS_MUTANT",
            name,
            expected,
            (f"test_every_kill_and_arrival_keeps_requests_and_results[{scene}]",),
        )
        for name, expected, scene in (
            ("carry-earlier-generations", "性質7: 前の会話の追送の、後任への載せ方が違う", "renew-ended"),
            ("refuse-unread-on-replacement", "性質2: ", "renew-unread"),
            ("fail-on-close", "性質5: runnerが例外で終わった", "send-unclosed"),
            ("serve-late-replacement", "性質8: ", "renew"),
        )
    ),
    Mutant(
        f"{_ATK}/git_sync_interleaving_test.py",
        "AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS_MUTANT",
        "rebase-prefers-local",
        "性質2（内容の衝突で止まる）",
        ("test_every_interleaving_keeps_sync_contract[conflict]",),
        (("AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS", "first"),),
    ),
    Mutant(
        f"{_ATK}/git_sync_interleaving_test.py",
        "AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS_MUTANT",
        "unlocked-worker-tracking",
        "共有cloneの操作はロックの内側",
        ("test_every_interleaving_keeps_sync_contract[worker-external]",),
        (("AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS", "first"),),
    ),
    Mutant(
        f"{_ATK}/git_sync_interleaving_test.py",
        "AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS_MUTANT",
        "merge-takes-local",
        "性質2（合成した時は両方の更新が残る）",
        ("test_every_interleaving_keeps_sync_contract[merge]",),
        (("AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS", "first"),),
    ),
    Mutant(
        f"{_ATK}/git_sync_interleaving_test.py",
        "AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS_MUTANT",
        "shared-attachment-total",
        "性質1（操作の終了時）",
        ("test_every_interleaving_keeps_sync_contract[attach-separate-clones]",),
        (("AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS", "first"),),
    ),
    Mutant(
        f"{_ATK}/git_sync_interleaving_test.py",
        "AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS_MUTANT",
        "first-seq-always-one",
        "追加したWIは示した名前で残る",
        ("test_every_interleaving_keeps_sync_contract[same-second-add]",),
        (("AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS", "first"),),
    ),
    Mutant(
        f"{_ATK}/git_sync_interleaving_test.py",
        "AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS_MUTANT",
        "archive-conflict-stops",
        "性質1（操作の終了時）",
        ("test_every_interleaving_keeps_sync_contract[archive-reopen]",),
        (("AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS", "first"),),
    ),
    Mutant(
        f"{_ATK}/git_sync_interleaving_test.py",
        "AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS_MUTANT",
        "reopened-stays-archived",
        "再開した項目は元のパスだけにある",
        ("test_every_interleaving_keeps_sync_contract[archive-reopen]",),
        (("AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS", "first"),),
    ),
    Mutant(
        f"{_ATK}/loop/message_box_interleaving_test.py",
        "AGENT_TOOLKIT_MESSAGE_BOX_INTERLEAVINGS_MUTANT",
        "last-mark-wins",
        "回届いた（1回だけ届くべき）",
        ("test_every_interleaving_delivers_each_message_to_its_places[tell-two-supervisors]",),
        (("AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS", "first"),),
    ),
    Mutant(
        f"{_ATK}/loop/message_box_interleaving_test.py",
        "AGENT_TOOLKIT_MESSAGE_BOX_INTERLEAVINGS_MUTANT",
        "kept-to-one-place",
        "の契約に残る指示が[]",
        ("test_every_interleaving_delivers_each_message_to_its_places[keep-two-supervisors]",),
        (("AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS", "first"),),
    ),
    Mutant(
        f"{_ATK}/loop/message_box_interleaving_test.py",
        "AGENT_TOOLKIT_MESSAGE_BOX_INTERLEAVINGS_MUTANT",
        "follower-by-own-mark",
        "取り消しの知らせが、伝言を受け取った場所だけへ1回届いていない",
        ("test_every_interleaving_delivers_each_message_to_its_places[release-two-supervisors]",),
        (("AGENT_TOOLKIT_GIT_SYNC_INTERLEAVINGS", "first"),),
    ),
    Mutant(
        f"{_ATK}/lane_allocation_interleaving_test.py",
        "AGENT_TOOLKIT_LANE_INTERLEAVINGS_MUTANT",
        "conversation-owner",
        "性質5: 作った会話の外から使い終えた割当を回収できない",
        ("test_every_interleaving_keeps_lane_allocation_contract[handover]",),
        (("AGENT_TOOLKIT_LANE_INTERLEAVINGS", "all"),),
    ),
    Mutant(
        f"{_ATK}/lane_allocation_interleaving_test.py",
        "AGENT_TOOLKIT_LANE_INTERLEAVINGS_MUTANT",
        "result-reads-worktree",
        "性質4: 統合先が成果を含むのに、取り込みが失敗したと返した",
        ("test_every_interleaving_keeps_lane_allocation_contract[integrate-vs-delete]",),
        (("AGENT_TOOLKIT_LANE_INTERLEAVINGS", "all"),),
    ),
    Mutant(
        f"{_ATK}/lane_allocation_interleaving_test.py",
        "AGENT_TOOLKIT_LANE_INTERLEAVINGS_MUTANT",
        "report-after-release",
        "性質4: 回収したレーンの仕上がりの記録が、登録の場所に残った",
        ("test_every_interleaving_keeps_lane_allocation_contract[resume-vs-delete]",),
        (("AGENT_TOOLKIT_LANE_INTERLEAVINGS", "all"),),
    ),
    Mutant(
        f"{_ATK}/lane_allocation_interleaving_test.py",
        "AGENT_TOOLKIT_LANE_INTERLEAVINGS_MUTANT",
        "publication-ignores-state",
        "性質6: 処置を終えていないWIのcommitが公開前の照合を通った",
        ("test_every_interleaving_keeps_lane_allocation_contract[integrate-vs-publish]",),
        (("AGENT_TOOLKIT_LANE_INTERLEAVINGS", "all"),),
    ),
    Mutant(
        f"{_ATK}/lane_allocation_interleaving_test.py",
        "AGENT_TOOLKIT_LANE_INTERLEAVINGS_MUTANT",
        "claim-ignores-holder",
        "性質7: 割り当てたWIを、割り当てた会話が処理中にしていない",
        ("test_every_interleaving_keeps_lane_allocation_contract[start-vs-elsewhere]",),
        (("AGENT_TOOLKIT_LANE_INTERLEAVINGS", "all"),),
    ),
    Mutant(
        f"{_ATK}/lane_allocation_interleaving_test.py",
        "AGENT_TOOLKIT_LANE_INTERLEAVINGS_MUTANT",
        "discard-keeps-started",
        "性質7: どの割り当てにも無いWIが処理中のまま残った",
        ("test_every_interleaving_keeps_lane_allocation_contract[discard-vs-create]",),
        (("AGENT_TOOLKIT_LANE_INTERLEAVINGS", "all"),),
    ),
    Mutant(
        f"{_ATK}/lane_allocation_interleaving_test.py",
        "AGENT_TOOLKIT_LANE_INTERLEAVINGS_MUTANT",
        "claim-local",
        "性質8: 公開担当が一致しない",
        ("test_publisher_order[claim]",),
        (("AGENT_TOOLKIT_LANE_INTERLEAVINGS", "all"),),
    ),
    Mutant(
        f"{_ATK}/lane_allocation_interleaving_test.py",
        "AGENT_TOOLKIT_LANE_INTERLEAVINGS_MUTANT",
        "stale-publisher",
        "性質9: 移転と統合判定が一致しない",
        ("test_publisher_order[move]",),
        (("AGENT_TOOLKIT_LANE_INTERLEAVINGS", "all"),),
    ),
    Mutant(
        f"{_ATK}/lane_allocation_interleaving_test.py",
        "AGENT_TOOLKIT_LANE_INTERLEAVINGS_MUTANT",
        "partial-group",
        "性質10: 組の不足を見逃した",
        ("test_publisher_order[group]",),
        (("AGENT_TOOLKIT_LANE_INTERLEAVINGS", "all"),),
    ),
    Mutant(
        f"{_ATK}/lane_merge_queue_interleaving_test.py",
        "AGENT_TOOLKIT_MERGE_QUEUE_INTERLEAVINGS_MUTANT",
        "push-without-lease",
        "性質12: 入っていた変更が統合先から消えた",
        ("test_two_workers_never_lose_or_repeat_a_change[other-change]",),
    ),
    Mutant(
        f"{_ATK}/lane_merge_queue_interleaving_test.py",
        "AGENT_TOOLKIT_MERGE_QUEUE_INTERLEAVINGS_MUTANT",
        "skip-reread",
        "性質13: 検証の間に取り消した変更が入った",
        ("test_two_workers_never_lose_or_repeat_a_change[canceled]",),
    ),
    Mutant(
        f"{_ATK}/lane_merge_queue_interleaving_test.py",
        "AGENT_TOOLKIT_MERGE_QUEUE_INTERLEAVINGS_MUTANT",
        "adopt-before-check",
        "性質14: 入っていないX.mdを採用した",
        ("test_two_workers_never_lose_or_repeat_a_change[same-changes]",),
    ),
    Mutant(
        f"{_ATK}/loop/supervisor_interleaving_test.py",
        "AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS_MUTANT",
        "remote-audit-ignored",
        "別の場所の監査を見落とした",
        ("test_remote_audit_retry",),
    ),
    Mutant(
        f"{_ATK}/loop/supervisor_interleaving_test.py",
        "AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS_MUTANT",
        "launch-query-uncaught",
        "性質1: 点検が想定外の例外を出した",
    ),
    Mutant(
        f"{_ATK}/loop/supervisor_interleaving_test.py",
        "AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS_MUTANT",
        "stop-ignored",
        "性質6: 停止要求に従わなかった",
    ),
    Mutant(
        f"{_ATK}/loop/supervisor_interleaving_test.py",
        "AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS_MUTANT",
        "launch-left-behind",
        "性質2: 誰も持たないorchestratorの会話が残った",
    ),
    Mutant(
        f"{_ATK}/loop/supervisor_interleaving_test.py",
        "AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS_MUTANT",
        "handoff-starts-agent",
        "性質10: 前任を破棄する前に、別の担当を後任として起動した",
    ),
    Mutant(
        f"{_ATK}/loop/supervisor_interleaving_test.py",
        "AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS_MUTANT",
        "resumed-predecessor-replaced",
        "性質19: 利用上限の解除で再開した前任を、交代で止めた",
        ("test_a_predecessor_that_resumed_is_not_replaced",),
    ),
    Mutant(
        f"{_ATK}/loop/supervisor_interleaving_test.py",
        "AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS_MUTANT",
        "stage-candidate-return-ignored",
        "性質12: 他エンジンの候補が復帰しても起動を試さなかった",
        ("test_sequences_from_caller_only_wait_check_candidate_recovery",),
    ),
    Mutant(
        f"{_ATK}/loop/supervisor_interleaving_test.py",
        "AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS_MUTANT",
        "claude-recovery-ignored",
        "性質18: Claudeの枠が回復しても、除外と起動の待ちを終えなかった",
        ("test_early_recovery_ends_the_claude_wait",),
    ),
    Mutant(
        f"{_ATK}/loop/supervisor_interleaving_test.py",
        "AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS_MUTANT",
        "usage-wait-renewed",
        "性質18: Claudeの枠が回復しても、除外と起動の待ちを終えなかった",
        ("test_early_recovery_ends_the_claude_wait",),
    ),
    Mutant(
        f"{_ATK}/loop/supervisor_interleaving_test.py",
        "AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS_MUTANT",
        "wake-timeout-ignored",
        "性質14: 渡らない伝言が期限で交代に至らない",
        ("test_wake_deadline",),
    ),
    Mutant(
        f"{_ATK}/loop/supervisor_interleaving_test.py",
        "AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS_MUTANT",
        "drain-starts-audit",
        "性質15: 終了待ちの間に新しい仕事を始めた",
        ("test_draining_place_stops_exactly_when_the_work_is_done",),
    ),
    Mutant(
        f"{_ATK}/loop/supervisor_interleaving_test.py",
        "AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS_MUTANT",
        "drain-remains-ignored",
        "性質16: 担当が残る間に止まった",
        ("test_draining_place_stops_exactly_when_the_work_is_done",),
    ),
    Mutant(
        f"{_ATK}/loop/supervisor_interleaving_test.py",
        "AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS_MUTANT",
        "drain-never-stops",
        "性質17: 残る仕事がなくなっても、サービスを無効にして止まらなかった",
        ("test_draining_place_stops_exactly_when_the_work_is_done",),
    ),
    Mutant(
        f"{_ATK}/loop/supervisor_interleaving_test.py",
        "AGENT_TOOLKIT_SUPERVISOR_INTERLEAVINGS_MUTANT",
        "command-result-dropped",
        "性質13: コマンドを重ねて動かした、渡すと決まった結果を失った、又は不要な結果を渡した",
    ),
    Mutant(
        f"{_ATK}/wi/operation_permissions_interleaving_test.py",
        "AGENT_TOOLKIT_OPERATION_APPROVAL_INTERLEAVINGS_MUTANT",
        "approval-state-ignored",
        "性質1: 承認の回数を超えて許可した",
    ),
)


class Verdict(enum.StrEnum):
    DETECTED = "検出"
    MISSED = "未検出"
    INCONCLUSIVE = "判定不能"


def judge(mutant: Mutant, returncode: int | None, output: str) -> tuple[Verdict, str]:
    if returncode is None:
        return Verdict.INCONCLUSIVE, f"{TIMEOUT_SECONDS}秒以内に検査が終わらなかった"
    if MissingTarget.__name__ in output:
        return Verdict.INCONCLUSIVE, "差し替え先が見つからない（改名・削除に検査の変異が追従していない）"
    if f"{APPLIED}: {mutant.name}" not in output:
        return Verdict.INCONCLUSIVE, f"変異が適用されなかった（終了コード{returncode}）"
    if returncode == 0:
        return Verdict.MISSED, "変異を当てても検査が通った"
    if returncode != 1:
        return Verdict.INCONCLUSIVE, f"試験の失敗でなく終了コード{returncode}で終わった"
    if mutant.violation not in output:
        return Verdict.INCONCLUSIVE, f"期待する性質の違反（{mutant.violation}）が出力にない（別の理由で失敗した）"
    return Verdict.DETECTED, ""


def _run(mutant: Mutant) -> tuple[int | None, str]:
    try:
        completed = process_tree.run_with_timeout(
            mutant.argv(),
            cwd=ROOT,
            env=mutant.environment(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as error:
        return None, (error.output or b"").decode("utf-8", "replace")
    return completed.returncode, completed.stdout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="網羅検査へ既知の誤りを適用し、検出できるかを確かめる。")
    parser.add_argument("names", nargs="*", help="当てる変異の名前（省略時はすべて）")
    names = parser.parse_args(argv).names
    unknown = sorted(set(names) - {mutant.name for mutant in MUTANTS})
    if unknown:
        parser.error(Check.MISTAKE.explain(f"定義されていない変異: {', '.join(unknown)}"))
    selected = [mutant for mutant in MUTANTS if not names or mutant.name in names]
    if short_pytest.ancestor_slot_directory() is not None:
        # 祖先の枠を持ったまま別の枠を待つと、その枠を使わずに塞ぐ。  # pyfltr: allow-comment
        return _check_mutants(selected)
    with short_pytest.hold(
        label="interleaving-mutants", on_wait=_notify_slot_wait, directory=short_pytest.exhaustive_lock_dir()
    ):
        return _check_mutants(selected)


def _notify_slot_wait(_owner: execution_slot.SlotOwner | None) -> None:
    print("網羅検査の実行枠が空くまで待ちます。時間上限は変異の検査開始から数えます。", file=sys.stderr, flush=True)


def _check_mutants(selected: list[Mutant]) -> int:
    missed = inconclusive = 0
    started = time.monotonic()
    for mutant in selected:
        begun = time.monotonic()
        try:
            returncode, output = _run(mutant)
        except OSError as error:
            verdict, reason, output = Verdict.INCONCLUSIVE, f"検査を起動できなかった: {error}", ""
        else:
            verdict, reason = judge(mutant, returncode, output)
        seconds = time.monotonic() - begun
        if verdict is Verdict.DETECTED:
            print(f"検出: {mutant.path} {mutant.name}（{seconds:.1f}秒）", flush=True)
            continue
        if verdict is Verdict.MISSED:
            missed += 1
            title = "網羅検査が変異を検出できない"
        else:
            inconclusive += 1
            title = "網羅検査の結果を判定できない"
        if output:
            print(output, flush=True)
        print(f"::error file={mutant.path},title={title}::{mutant.path}の変異{mutant.name}: {reason}", flush=True)
    print(
        f"変異{len(selected)}件、未検出{missed}件、判定不能{inconclusive}件、実行時間{time.monotonic() - started:.1f}秒",
        flush=True,
    )
    if missed:
        print("次の操作: 未検出の検査と変異を、対応するスキルの「検査が働く証拠」と「追従」に従って直す。", flush=True)
    if inconclusive:
        print("次の操作: 判定不能の理由と検査の出力を確認し、実行を妨げた原因を直して該当の変異を再検査する。", flush=True)
    if missed or inconclusive:
        print(Check.MISTAKE, file=sys.stderr)
    return int(bool(missed or inconclusive))


if __name__ == "__main__":
    sys.exit(main())
