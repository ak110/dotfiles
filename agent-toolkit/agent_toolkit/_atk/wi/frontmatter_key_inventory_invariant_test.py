import ast
import dataclasses
import functools
import pathlib
from collections.abc import Iterable

import pytest

import agent_toolkit
from agent_toolkit._atk.wi import add_drafts, add_validation, branches, lease
from agent_toolkit._atk.wi.add_question_review import REVIEW_KEY
from scripts.verification_scan_rules import scan_files

_FIELD_REASONS = {
    "alert_keys": "同じ警告を重ねて起票せず、修正済みのバージョンを待つアラートを知らせ続けないために記録する",
    "choices": "問いで選べる答えを依頼ごとに指定する",
    "priority": "急ぐAWIを先に、軽微なAWIを後に割り当てる",
    "cooldown_until": "その項目の着手を待つ期限を指定する",
    "cooldown_reason": "期限が解ける契機を残し、作業で解ける条件や根拠の無い期限を一覧で見つけて外せるようにする",
    "depends_on": "処理を前提項目の終了まで待たせる",
    "confirm_plan": "詳細化と実装の前にUWIスレッドで方針案の合意を求めるAWIを示す",
    "detailed": "計画を作る時点の詳細化を終えたAWIを示す。手入力しない",
    "github_source": "外部報告の再登録を防ぎ、承認したAWIの出所を記録する",
    "cooldown_count": "着手したAWIの期限付きの見送りを2回までにする。手入力しない",
    "cooldown_recheck": "時刻の分からない出来事を待ち直した回数を数え、待ち直しの続く項目をユーザーへ示す。手入力しない",
    "upstream_releases": "待つパッケージと確かめ終えたバージョンを残し、新しいバージョンが取り込めるようになった時だけ着手の候補へ戻す。手入力しない",
    "lease": "旧バージョンが書いた期限付きの所有を読み、期限で戻すか所有へ移す。手入力しない",
    "merge_branch": "取り込むブランチを識別する",
    "merge_ci_workflow": "マージ前に成功を求めるCIを識別する",
    "merge_local_verification": "作業ブランチと取り込み先のCIが使えない時の同等検証を記録する",
    "owner": "processingの所有者を記録し、所有者が終わった項目を戻し、長い処理中を示す。手入力しない",
    "next_step": "戻したWIを引き受ける担当へ、次にすることを`--next-step`で残す",
    "next_step_missing": "続きを書かずに戻したWIを、候補を出す時に知らせる。手入力しない",
    "observed_by": "元のAWIの採用に、未確認の条件が残ることと分けた先を示す。手入力しない",
    "origin_awi": "派生元の依頼をスレッドにまとめる。別の依頼を加える時だけ追記で増やす",
    "observes": "公開後の確認だけのAWIを、レーンの未割当と採用の件数から外し、元のAWIへつなぐ。手入力しない",
    "observes_branch": "元のAWIと違うブランチへの公開を待つ確認で、そのブランチを指定する",
    "operation_approval": "対象操作への回答と承認状態を結び付ける。手入力しない",
    "permission_request": "承認対象の操作を限定する。手入力しない",
    "draft_retry_fingerprint": "作業契約ごとに同じAWIの再投入を照合する。手入力しない",
    "proposal_fingerprint": "登録済み原稿との内容の一致を照合する。手入力しない",
    "proposal_id": "同じ提案の再投入を防ぐ識別子を指定する",
    "question_type": "問いの回答方式を決める",
    "queue_schedule": "旧形式の再開期限を維持する。手入力しない",
    "rework": "マージキューから戻された変更を、渡した担当が先に直せる期限まで残す。手入力しない",
    "notice": "1日1件の通知へまとめる種類を分ける。手入力しない",
    "at": "通知を保存した日時で届ける便を決める。手入力しない",
    "run_skill_report": "報告用UWIと判断を求めるUWIを区別する",
    "batch_run_ids": "朝のまとめと振り返りを結ぶ実行識別子はatkが記録する。手入力しない",
    "run_skill_run_id": "報告を起動した実行に関連付ける。手入力しない",
    "scope": "問いと結果を対象作業へ対応付ける",
    "session_review_failure_key": "同じ会話の点検失敗を重ねて起票しないために照合する",
    "source": "項目の由来を区別する",
    "kind": "起草時の要望と不具合の区別は由来から復元できない",
    "adopted_at": "本文や更新日時を使わず期間内の採用を選ぶ",
    "state": "キューの現在状態を状態遷移で更新する",
    "submitter_session": "回答を届ける起票元を識別する。手入力しない",
    "target_branch": "リポジトリの初期値とは別のブランチを指定する",
    "target_commit": "起票時の実装のバージョンを保存する。手入力しない",
    "target_repo": "処理対象のリポジトリを指定する",
    "type": "依頼を実装候補とユーザーへの問いに分ける",
    "unconfirmed_reply": "ユーザーがエージェントの返事を確認するまで一覧に残す。手入力しない",
    "user_rating": "ユーザーが画面で付けたgoodかbadと日時を、週次の振り返りが読む。手入力しない",
    "weekly_slot": "同じ週次枠の結果に対応付ける。手入力しない",
}

# 保存済みの値を扱う関数に限る。投入時の検査も同じ辞書名とキーを使うため。 pyfltr: allow-comment(判断の理由)
_SAVED_READERS = {
    "../_common/operation_approvals.py": {"matches"},
    "config_approvals.py": {"_approvals"},
    "run_skill_batch_failures.py": {"failure_entry"},
    "run_skill_batch_observation.py": {"_has_report_identity"},
    "wi/add_drafts.py": {"_registered", "registered_retries"},
    "wi/add_reports.py": {"check_run_report_sync"},
    "wi/alerts.py": {"existing_github_sources"},
    "wi/branches.py": {"target_branch"},
    "wi/constants.py": {"batch_ids", "priority_of", "is_detailed", "is_confirm_plan"},
    "wi/filters.py": {"adopted_timestamp"},
    "wi/formatters.py": {"parse_alert_keys"},
    "wi/frontmatter.py": {"is_observation"},
    "wi/lease_owner.py": {"holder_of"},
    "wi/origins.py": {"names"},
    "wi/listing_candidates.py": {"staleness"},
    "wi/merge_verification.py": {"merge_input"},
    "wi/mutations/transition_cli.py": {"_report_next_step"},
    "wi/mutations/transitions.py": {"_unchecked"},
    "wi/notices.py": {"_read"},
    "wi/prevention.py": {"missing"},
    "wi/rating.py": {"rating_of"},
    "wi/readiness.py": {"_queue_entry", "_dependency_names", "awaits_release"},
    "wi/rework.py": {"returned"},
    "wi/uwi.py": {"_is_affirmative_post_approval"},
    "wi/uwi_scan.py": {"scan_active_uwis", "is_report"},
    "wi/uwi_thread.py": {"has_unconfirmed_reply"},
    "wi/waits.py": {"recheck_count", "release_wait", "deferral_count"},
}
_GUIDE = ".claude/skills/agent-toolkit-edit/references/implementation.md「設定キーとWIのfrontmatterを増やす判断」"
_METADATA_NAMES = {"frontmatter_data", "data", "metadata", "updated_data", "updates", "stored_data", "frontmatter"}
_PACKAGE_ROOT = pathlib.Path(agent_toolkit.__file__).parent.parent
_WI_ROOT = pathlib.Path(__file__).parent
_SERIALIZER = "serialize_frontmatter"


@dataclasses.dataclass(frozen=True)
class _Module:
    nodes: tuple[ast.AST, ...]
    values: dict[str, ast.expr]
    imports: dict[str, tuple[str, str]]


@functools.cache
def _module(path: pathlib.Path) -> _Module:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    nodes = tuple(ast.walk(tree))
    values: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            values.update({target.id: node.value for target in node.targets if isinstance(target, ast.Name)})
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            values[node.target.id] = node.value
    imports = {
        alias.asname or alias.name: (node.module, alias.name)
        for node in nodes
        if isinstance(node, ast.ImportFrom) and node.module is not None
        for alias in node.names
    }
    return _Module(nodes, values, imports)


def _module_path(name: str) -> pathlib.Path | None:
    base = _PACKAGE_ROOT.joinpath(*name.split("."))
    return next((path for path in (base.with_suffix(".py"), base / "__init__.py") if path.is_file()), None)


def _constant(module: _Module, node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.Name):
        if node.id in module.values:
            return _constant(module, module.values[node.id])
        if node.id in module.imports:
            source, name = module.imports[node.id]
            if (path := _module_path(source)) is not None:
                return _constant(_module(path), ast.Name(name))
    elif (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id in module.imports
        and (path := _module_path(".".join(module.imports[node.value.id]))) is not None
    ):
        return _constant(_module(path), ast.Name(node.attr))
    return None


def _key(module: _Module, node: ast.expr | None) -> set[str]:
    value = _constant(module, node)
    name = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""
    assert value is not None or not name.isupper(), f"WI frontmatterのキーの定数を解決できない: {name}。{_GUIDE}"
    return set() if value is None else {value}


def _expression_keys(module: _Module, node: ast.expr | None) -> set[str]:
    if isinstance(node, ast.Dict):
        return set().union(
            *(
                _expression_keys(module, value) if key is None else _key(module, key)
                for key, value in zip(node.keys, node.values, strict=True)
            )
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _expression_keys(module, node.left) | _expression_keys(module, node.right)
    if isinstance(node, ast.IfExp):
        return _expression_keys(module, node.body) | _expression_keys(module, node.orelse)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict":
        return {item.arg for item in node.keywords if item.arg is not None}.union(
            *(_expression_keys(module, argument) for argument in node.args)
        )
    return set()


def _variable_keys(module: _Module, nodes: Iterable[ast.AST], names: set[str]) -> set[str]:
    keys: set[str] = set()
    for node in nodes:
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else (node.target,):
                if isinstance(target, ast.Name) and target.id in names:
                    keys |= _expression_keys(module, node.value)
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store):
            if isinstance(node.value, ast.Name) and node.value.id in names:
                keys |= _key(module, node.slice)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if not isinstance(node.func.value, ast.Name) or node.func.value.id not in names:
                continue
            if node.func.attr == "setdefault":
                keys |= _key(module, node.args[0])
            elif node.func.attr == "update":
                keys.update(item.arg for item in node.keywords if item.arg is not None)
                keys = keys.union(*(_expression_keys(module, argument) for argument in node.args))
    return keys


def _stored_keys(path: pathlib.Path) -> set[str]:
    """保存前の検査だけへ渡す辞書は、`serialize_frontmatter`へ渡らないため数えない。 pyfltr: allow-comment(判断の理由)"""
    module = _module(path)
    keys = _variable_keys(module, module.nodes, _METADATA_NAMES) if path.is_relative_to(_WI_ROOT) else set()
    calls = [
        node
        for node in module.nodes
        if isinstance(node, ast.Call)
        and node.args
        and (node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)) == _SERIALIZER
    ]
    for scope in module.nodes if calls else ():
        if not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        assert scope.end_lineno is not None
        inner = [call for call in calls if scope.lineno <= call.lineno <= scope.end_lineno]
        if inner:
            names = {item.id for call in inner for item in ast.walk(call.args[0]) if isinstance(item, ast.Name)}
            keys |= _variable_keys(module, ast.walk(scope), names)
    return keys.union(*(_expression_keys(module, call.args[0]) for call in calls))


def _read_keys(module: _Module, nodes: Iterable[ast.AST], *, inputs: bool = False) -> set[str]:
    keys: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
            owner, key = node.value, node.slice
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args:
            owner, key = node.func.value, node.args[0]
        else:
            continue
        if inputs:
            if isinstance(owner, ast.Name) and owner.id in _METADATA_NAMES:
                keys |= _key(module, key)
        elif (isinstance(owner, ast.Name) and owner.id in {"data", "metadata", "frontmatter", "fields"}) or (
            isinstance(owner, ast.Subscript)
            and isinstance(owner.value, ast.Name)
            and owner.value.id == "parsed"
            and isinstance(owner.slice, ast.Constant)
            and owner.slice.value == 0
        ):
            keys |= _key(module, key)
    return keys


# test-copy-contract: 実装から抽出したWIキーに消費箇所と変更理由を求める。
@pytest.mark.cpu_limit(
    0.6,
    reason="全WI実装のASTを調べる。判定CPU秒はWI編集の保護を戻した後のCIで0.76〜0.78。係数1.4適用後の上限0.84秒を保つ",
)
def test_each_wi_frontmatter_key_has_a_consumer_and_a_reason_to_change_it() -> None:
    stored = {
        branches.KEY,
        lease.KEY,
        "alert_keys",
        add_drafts.PROPOSAL_ID_KEY,
        add_drafts.FINGERPRINT,
        add_drafts.RETRY_FINGERPRINT,
    }
    read: set[str] = set()
    for path in [*scan_files(__file__), *scan_files(__file__, "approvals")]:
        in_wi = path.is_relative_to(_WI_ROOT)
        if in_wi or f"{_SERIALIZER}(" in path.read_text(encoding="utf-8"):
            stored |= _stored_keys(path)
        if in_wi:
            module = _module(path)
            stored |= (
                _read_keys(module, module.nodes, inputs=True)
                - add_validation._UNSAVED_ADD_KEYS
                - {add_drafts.KEY, add_drafts.NEEDS}
            )
        readers = _SAVED_READERS.get(path.relative_to(_WI_ROOT.parent, walk_up=True).as_posix())
        if readers:
            module = _module(path)
            for node in module.nodes:
                if isinstance(node, ast.FunctionDef) and node.name in readers:
                    read |= _read_keys(module, ast.walk(node))
    unread = (stored | _FIELD_REASONS.keys()) - (read - {REVIEW_KEY})
    assert not unread, f"保存後に読むコードを確認できないWI frontmatterキー: {sorted(unread)}。{_GUIDE}"
    missing = {key for key in stored | read if not _FIELD_REASONS.get(key, "").strip()}
    assert not missing, f"変更理由を確認できないWI frontmatterキー: {sorted(missing)}。{_GUIDE}"


@pytest.mark.parametrize(
    ("statement", "stored"),
    [
        ("serialize_frontmatter({**metadata, REVIEW_KEY: review}, body)", True),
        ("serialize_frontmatter({REVIEW_KEY: review}, body)", True),
        ("serialize_frontmatter(kept.metadata | {review_module.REVIEW_KEY: review}, body)", True),
        ("saved = dict(metadata); saved[REVIEW_KEY] = review; serialize_frontmatter(saved, body)", True),
        ("review_question({**metadata, REVIEW_KEY: review}, body)", False),
        ("metadata.pop(REVIEW_KEY, None); serialize_frontmatter(metadata, body)", False),
    ],
)
def test_only_keys_reaching_the_serializer_count_as_stored(tmp_path: pathlib.Path, statement: str, stored: bool) -> None:
    source = tmp_path / "writer.py"
    source.write_text(
        "from agent_toolkit._atk.wi import add_question_review as review_module\n"
        "from agent_toolkit._atk.wi.add_question_review import REVIEW_KEY\n"
        f"def write(metadata, kept, review, body):\n    {statement}\n",
        encoding="utf-8",
    )
    assert (REVIEW_KEY in _stored_keys(source)) is stored
