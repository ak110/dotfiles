import ast
import pathlib

import pytest

from agent_toolkit._atk.wi import add_drafts, branches, lease, priority
from scripts.verification_scan_rules import scan_files

_FIELD_USES = {
    "alert_keys": ("alerts.existing_alert_keys", "同じ警告を重ねて起票しないために記録する"),
    "choices": ("uwiの回答形式処理", "問いで選べる答えを依頼ごとに指定する"),
    "cooldown_until": ("readiness", "その項目の着手を待つ期限を指定する"),
    "cooldown_reason": (
        "listingとprocess-loopのキューの再判定",
        "期限が解ける契機を残し、作業で解ける条件や根拠の無い期限を一覧で見つけて外せるようにする",
    ),
    "depends_on": ("readiness", "処理を前提項目の終了まで待たせる"),
    "detailed": ("計画検査のwi_list_target_checks", "計画を作る時点の詳細化を終えたAWIを示す。手入力しない"),
    "effect_check": ("effect_checkとlisting", "必要な項目の効果確認の結果を追跡する"),
    "github_source": ("alertsとgithub_submission_approval", "外部報告の再登録を防ぎ、承認したAWIの出所を記録する"),
    "hold_record": (
        "listingとprocess-loopのキューの再判定",
        "保留した主体・時刻・理由を残し、主体が終わって誰も解かない保留を見つけて解除できるようにする。手入力しない",
    ),
    "important": ("filtersの重要度選択", "優先的に閲覧したい項目を区別する"),
    "lease": ("leaseのjudgeとreconcile", "processingの所有者と期限を記録し、所有者が消えた項目を解放する。手入力しない"),
    "legacy_operation_approval": ("operation_permissionsの旧承認処理", "旧形式の承認の消費を記録する。手入力しない"),
    "merge_branch": ("merge_verification", "取り込むブランチを識別する"),
    "merge_ci_workflow": ("merge_verification", "マージ前に成功を求めるCIを識別する"),
    "merge_local_verification": ("merge_verification", "作業ブランチと取り込み先のCIが使えない時の同等検証を記録する"),
    "operation_approval": ("operation_permissions", "対象操作への回答と承認状態を結び付ける。手入力しない"),
    "operation_approval_last_use": ("atk wi showで消費記録を読む", "承認を消費した実行を追跡する。手入力しない"),
    "permission_request": ("operation_permissions", "承認対象の操作を限定する。手入力しない"),
    "priority": ("priorityとlisting", "通常順を変える緊急項目を示す"),
    "priority_evidence": ("priority.reason_of", "旧形式の緊急化の観測根拠を読む。手入力しない"),
    "priority_impact": ("priority.reason_of", "旧形式の緊急化の影響を読む。手入力しない"),
    "priority_release": ("priority.reason_of", "旧形式の緊急化の解除条件を読む。手入力しない"),
    "draft_retry_fingerprint": ("add_drafts.registered_retries", "作業契約ごとに同じAWIの再投入を照合する。手入力しない"),
    "proposal_fingerprint": ("add_draftsの重複検査", "登録済み原稿との内容の一致を照合する。手入力しない"),
    "proposal_id": ("addの重複検査", "同じ提案の再投入を防ぐ識別子を指定する"),
    "question_type": ("uwiの回答形式処理", "問いの回答方式を決める"),
    "queue_schedule": ("readinessの旧スケジュール読取", "旧形式の再開期限を維持する。手入力しない"),
    "repair_kind": ("readinessの修復対象選定", "処理を再開するための是正種別を識別する"),
    "repair_target": ("readinessの修復対象選定", "修復UWIが対応する元項目を識別する"),
    "run_skill_report": ("submit", "報告用UWIと判断を求めるUWIを区別する"),
    "run_skill_run_id": ("add_reportsとsubmit", "報告を起動した実行に関連付ける。手入力しない"),
    "scope": ("add_reportsとsubmit", "問いと結果を対象作業へ対応付ける"),
    "source": ("filtersとlisting", "項目の由来を区別する"),
    "state": ("layoutとreadiness", "キューの現在状態を状態遷移で更新する"),
    "submitter_session": ("uwi_scanの回答通知", "回答を届ける起票元を識別する。手入力しない"),
    "target_branch": ("branchesの対象の選択", "リポジトリの初期値とは別の処理系統を指定する"),
    "target_commit": ("targetsの対象の選択", "起票時の実装版を保存する。手入力しない"),
    "target_repo": ("listingの対象の選択", "処理対象のリポジトリを指定する"),
    "type": ("entriesとuwi_scan", "依頼を実装候補とユーザーへの問いに分ける"),
    "weekly_slot": ("add_reportsの週次結果検索", "同じ週次枠の結果に対応付ける。手入力しない"),
}

_NON_ACTIVE_FIELDS = {
    "origin_session",
    "origin_locator",
    "plan_file",
    "reservation",
    "reservation_companion",
    "target_commit_history",
    "target_filename",
    "token_hash",
    "wi_submit_bindings",
}
_METADATA_NAMES = {"frontmatter_data", "data", "metadata", "updated_data", "updates", "stored_data", "frontmatter"}
_METADATA_ASSIGNMENT_NAMES = _METADATA_NAMES | {"_RESERVED_ADD_KEY_NEXT_ACTIONS", "_RESERVED_EDIT_KEY_NEXT_ACTIONS"}
_METADATA_KEY_METHODS = {"get", "pop", "setdefault"}


def _metadata_name(node: ast.expr) -> bool:
    return isinstance(node, ast.Name) and node.id in _METADATA_NAMES


def _add_literal_key(keys: set[str], node: ast.expr | None) -> None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        keys.add(node.value)


def _literal_metadata_keys(path: pathlib.Path) -> set[str]:
    keys: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Subscript):
            if _metadata_name(node.value):
                _add_literal_key(keys, node.slice)
        elif isinstance(node, ast.Call):
            method = node.func
            if not isinstance(method, ast.Attribute) or not _metadata_name(method.value):
                continue
            if method.attr in _METADATA_KEY_METHODS and node.args:
                _add_literal_key(keys, node.args[0])
            elif method.attr == "update":
                keys.update(item.arg for item in node.keywords if item.arg is not None)
                if node.args and isinstance(node.args[0], ast.Dict):
                    for key in node.args[0].keys:
                        _add_literal_key(keys, key)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Dict):
            targets = node.targets if isinstance(node, ast.Assign) else (node.target,)
            if any(isinstance(target, ast.Name) and target.id in _METADATA_ASSIGNMENT_NAMES for target in targets):
                for key in node.value.keys:
                    _add_literal_key(keys, key)
    return keys


# test-copy-contract: 実装から抽出したWIキーに消費箇所と変更理由を求める。  # pyfltr: allow-comment
@pytest.mark.cpu_limit(
    0.6,
    reason="全WI実装のASTを調べる。判定CPU秒はWI編集の保護を戻した後のCIで0.76〜0.78。係数1.4適用後の上限0.84秒を保つ",
)
def test_each_wi_frontmatter_key_has_a_consumer_and_a_reason_to_change_it() -> None:
    keys = {
        branches.KEY,
        lease.KEY,
        priority.PRIORITY_KEY,
        "alert_keys",
        add_drafts.PROPOSAL_ID_KEY,
        add_drafts.FINGERPRINT,
        add_drafts.RETRY_FINGERPRINT,
    }
    for path in scan_files(__file__):
        keys.update(_literal_metadata_keys(path))
    missing = {key for key in keys - _NON_ACTIVE_FIELDS if not all(part.strip() for part in _FIELD_USES.get(key, ("", "")))}
    assert not missing, f"消費箇所と変更理由を確認できないWI frontmatterキー: {sorted(missing)}"
