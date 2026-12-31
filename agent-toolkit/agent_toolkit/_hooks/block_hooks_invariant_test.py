import ast
import re

from scripts.verification_scan_rules import scan_files

ALLOWED_BLOCK_HOOKS = {
    "completion_reminder": (
        "完了報告も質問もないまま終わる対話を、同じ発話で1回だけ続行させる。"
        "報告を送るか、質問・UWIにするか、もう一度ターンを終えれば解消する"
    ),
    "repository-protection": (
        "認可の境界。登録の編集可否を変えるのはユーザーの判断。巡回のオーケストレーターは書かずに担当へ渡す"
    ),
    "pretooluse": "統合フック。安全・認可・公開契約の判定だけを遮断し、資料の取得の観測に依存する判定は警告にする",
    "redacted-value-writes": (
        "伏せた秘匿値の印の書き戻し。ファイルにある本物の値が印で失われる書き込みだけを止める。"
        "印を含まない範囲の編集か、名前での参照に直して解消する"
    ),
}

ALLOWED_PRETOOLUSE_BLOCK_FUNCTIONS = {
    ("agent_checks", "_check_generic_agent_launch"): (
        "同時に動かす人数の上限に数えられない汎用の担当を止める。警告では起動が変わらなかった。"
        "`agents_server`で頼むか、依頼本文に理由の行を足して解消する"
    ),
    ("agent_checks", "_check_native_launch"): (
        "Antigravityの委譲先が、人数の上限・利用枠・モデルの選択を通らない組み込みの委譲で担当を起動するのを止める。"
        "`agents_server`で頼むか、入力に理由の行を足して解消する"
    ),
    ("agent_checks", "_check_subagent_kill"): (
        "対話の会話だけに認めた担当の中断を、サブエージェントに使わせない。対象と理由をメインへ返して解消する"
    ),
    ("dispatch", "_decide"): "メイン専用MCPツールの委譲先呼出とsend_to_userの入力契約違反を遮断する",
    (
        "dispatch",
        "_decide_gh_commands",
    ): "GitHubの共有枠を守るため、高頻度の監視を止め、wait-ciか15秒以上の間隔へ案内する。"
    "公開投稿の転記を防ぐ。読めない本文は照合していないと知らせて通し、検出した語を直して解消する",
    (
        "shell_checks",
        "_check_bash_unquoted_heredoc_substitution",
    ): "文書のバッククォートが本文の文字列ではなくコマンドとして実行される時だけ止める",
    ("shell_checks_process", "_check_bash_process_kill_by_pattern"): "所有確認不能なpkill・killallによる一括終了を遮断する",
    ("shell_checks_process", "_check_bash_ignored_errexit"): (
        "効かない`set -e`を頼りに、失敗の後の操作が進むのを防ぐ。警告は実行の後に届く。"
        "会話で1回だけ止め、もう一度の実行で解消する"
    ),
    ("shell_checks_scan", "_check_bash_whole_scan"): (
        "ホーム・ディスク・会話の記録の全体の走査で、数分の待ちと時間切れのやり直しが起きるのを防ぐ。警告は実行の後に届く。"
        "会話で1回だけ止め、もう一度の実行で解消する"
    ),
    ("shell_checks_process", "_check_bash_waits_on_newest_output"): (
        "自分の出力を待ち続け、時間切れまで空回りするのを防ぐ（2026年12月31日に約19分）。警告は待機の後に届く。"
        "起動の結果のパスを指定して解消する"
    ),
    ("shell_checks_git", "duplicate_autosquash_subject"): (
        "統合先を一意に決められないfixupを止め、未公開の履歴の誤った統合を防ぐ。`fixup! <完全OID>`の件名で作り直して解消する"
    ),
    ("user_facing_checks", "_check_ask_user_review"): (
        "対話確認ツール（AskUserQuestion等）を送信前レビューなしで出すのを止める。"
        "session_idがない時はフェイルオープンとし、`uwi-question-review`の合格記録か`atk agents review-unavailable`の理由記録で解消する"
    ),
}


def test_block_hooks_are_listed() -> None:
    found: set[str] = set()
    for path in scan_files(__file__):
        text = path.read_text(encoding="utf-8")
        for literal, name in re.findall(r"(?:block_formatter|_block_notice_formatter)\(\s*(?:\"([^\"]+)\"|(\w+))\s*\)", text):
            constant = re.search(rf"^{name}\s*=\s*\"([^\"]+)\"", text, re.MULTILINE) if name else None
            found.add(literal or (constant.group(1) if constant else name))
    assert found == set(ALLOWED_BLOCK_HOOKS), "遮断するフックを増減する時は条件を確かめて一覧を更新する"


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
