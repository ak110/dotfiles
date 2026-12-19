"""遮断するhookの一覧を固定し、遮断の追加をレビューで確認できる変更にする。  pyfltr: allow-comment

遮断は`agent-basics:agent-hook-design/SKILL.md`「遮断と警告の選択」の条件
（認可・破壊・データの整合性・公開契約）と、特定の手段の可否に依存しない解消の操作を満たす時に限る。
資料の取得やスキルの起動だけで解消する遮断は、観測できないホストや起動できない状況で回復できなくなった（2026-11-24、Antigravity）。
各項目の値は、スキルや資料の可否に依存しない解消の操作を書く。
"""

import ast
import re

from scripts.verification_scan_rules import scan_files

ALLOWED_BLOCK_HOOKS = {
    "repository-protection": (
        "認可の境界。登録の編集可否を変えるのはユーザーの判断。巡回のオーケストレーターは書かずに担当へ渡す"
    ),
    "pretooluse": "統合フック。安全・認可・公開契約の判定だけを遮断し、資料の取得の観測に依存する判定は警告にする",
    "redacted-value-writes": (
        "伏せた秘匿値の印の書き戻し。ファイルにある本物の値が印で失われる書き込みだけを止める。"
        "印を含まない範囲の編集か、名前での参照に直して解消する"
    ),
    "completion_report_gate": "処置可能な残件を解消し、必要な完了報告だけを届ける。中止・待機・続行不能は根拠を記録する",
    "completion_exit_gate": "完了報告の後の自動終了の要求の漏れ。要求の実行で解消し、作業・待ちが不明なら止めない",
}

ALLOWED_PRETOOLUSE_BLOCK_FUNCTIONS = {
    ("agent_checks", "_check_task_stop"): "所有・停滞検知記録の無いTaskStopを遮断し他者のタスクを守る",
    ("agent_checks", "_check_agents_server_continuation_target"): "起動を回復した主体と異なる主体からの操作を遮断する",
    ("agent_checks", "check_generic_agent_launch"): (
        "汎用定義の起動を主体の初回に遮断する。同じ依頼をagents_serverのstartへ出すか、同一入力の再発行で解消する"
    ),
    ("decision_signal_checks", "question_fact_block"): (
        "担当が確定した事実として登録した対象を、認可と方針の認識合わせ以外の区分でユーザーへ尋ねる問いを表示の前に遮断する。"
        "問いを外すか、事実の登録を直すか外して解消する"
    ),
    ("decision_signal_checks", "pending_edit_block"): (
        "回答待ちとして登録した適用先の編集を回答の前に遮断する。他の箇所は編集でき、回答の記録か登録の取り下げで解消する"
    ),
    ("dispatch", "_decide"): "メイン専用MCPツールの委譲先呼出とsend_to_userの入力契約違反を遮断する",
    (
        "shell_checks",
        "_check_bash_unquoted_heredoc_substitution",
    ): "文書のバッククォートが本文の文字列ではなくコマンドとして実行される時だけ止める",
    ("shell_checks_process", "_check_bash_process_kill_by_pattern"): "所有確認不能なpkill・killallによる一括終了を遮断する",
    ("user_facing_checks", "_confirmation_block"): (
        "確認区分か確認の対象を欠く質問を表示前に遮断する。方針の事前確認には方針の認識合わせと要旨を、ほかの質問には区分と対象を書き足すか、調査で決まる問いを取り下げて解消する"
    ),
    ("shell_checks_git", "duplicate_autosquash_subject"): (
        "統合先を一意に決められないfixupを止め、未公開の履歴の誤った統合を防ぐ。`fixup! <完全OID>`の件名で作り直して解消する"
    ),
}


def test_block_hooks_are_listed() -> None:
    found: set[str] = set()
    for path in scan_files(__file__):
        text = path.read_text(encoding="utf-8")
        for literal, name in re.findall(r"(?:block_formatter|_block_notice_formatter)\(\s*(?:\"([^\"]+)\"|(\w+))\s*\)", text):
            constant = re.search(rf"^{name}\s*=\s*\"([^\"]+)\"", text, re.MULTILINE) if name else None
            found.add(literal or (constant.group(1) if constant else name))
    assert found == set(ALLOWED_BLOCK_HOOKS), "遮断するhookを増減する時は条件を確かめて一覧を更新する"


def test_pretooluse_block_functions_are_listed() -> None:
    found: set[tuple[str, str]] = set()
    for path in scan_files(__file__, "pretooluse"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                isinstance(child, ast.Call) and isinstance(child.func, ast.Name) and child.func.id == "_block_notice"
                for child in ast.walk(node)
            ):
                found.add((path.stem, node.name))
    assert found == set(ALLOWED_PRETOOLUSE_BLOCK_FUNCTIONS), (
        "pretooluse内の遮断分岐を増減する時は実害・フェイルオープン・解消操作を確かめて一覧を更新する"
    )
