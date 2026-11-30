"""遮断するhookの一覧を固定し、遮断の追加をレビューで確認できる変更にする。  pyfltr: allow-comment

遮断は`agent-basics:writing-standards/references/claude-hooks-block-warn.md`「遮断と警告の選択」の条件
（認可・破壊・データの整合性・公開契約・ユーザーへ届く本文の言語）と、特定の手段の可否に依存しない解消の操作を満たす時に限る。
資料の取得やスキルの起動だけで解消する遮断は、観測できないホストや起動できない状況で回復できなくなった（2026-11-24、Antigravity）。
各項目の値は、スキルや資料の可否に依存しない解消の操作を書く。
"""

import ast
import pathlib
import re

from scripts.verification_scan_rules import scan_files

ALLOWED_BLOCK_HOOKS = {
    "permission_denial_notice": "拒否1件につき質問・報告・終了のいずれかを1回止め、既存の拒否確認手順を示す",
    "completion_report_gate": "完了報告の固定文を加え、委譲の未回収を解消すれば通る。Stopは連続遮断の上限で終わる",
    "process_loop_exit_gate": "Stopだけで、stop_hook_activeと連続遮断の上限で終わる",
    "recommendation_review": "本人へ送る前に確認要否を一度見直し、必要な質問は同じ内容を再発行すれば通る",
    "repository-protection": "認可の境界。登録の編集可否を変えるのはユーザーの判断",
    "response-language": "本文を日本語で書き直せば通る。誤検出は同じ本文の再出力で停止できる",
    "pretooluse": "統合フック。安全・認可・公開契約の判定だけを遮断し、資料の取得の観測に依存する判定は警告にする",
    "run_skill_report_gate": "Stopだけで、連続遮断の上限で終わり、起動元が未保存を報告する",
    "subagent-stop": "空の返却だけを止め、stop_hook_activeの再呼出しで終わる",
}

ALLOWED_PRETOOLUSE_BLOCK_FUNCTIONS = {
    (
        "agent_checks",
        "_check_generic_agent_launch",
    ): "汎用Agent起動の初回案内。同一入力の再発行で通り、状態保存不能時はwarnへフェイルオープン",
    ("agent_checks", "_check_task_stop"): "所有・停滞検知記録の無いTaskStopを遮断し他者のタスクを守る",
    ("agent_checks", "_check_agents_server_continuation_target"): "起動を回復した主体と異なる主体からの操作を遮断する",
    ("dispatch", "_decide"): "メイン専用MCPツールの委譲先呼出とsend_to_userの入力契約違反を遮断する",
    (
        "shell_checks",
        "_check_bash_unquoted_heredoc_substitution",
    ): "非引用heredoc内のコマンド置換による意図しない実行を遮断する",
    ("shell_checks_git", "check_shared_stash_creation"): "共有リポジトリに残るgit stash作成を遮断する",
    ("shell_checks_git", "duplicate_autosquash_subject"): "同名件名コミットがある時のautosquash誤統合を遮断する",
    ("shell_checks_git", "_git_commit_block"): "コミットメッセージの公開契約違反を遮断する",
    ("shell_checks_process", "_check_bash_process_kill_by_pattern"): "所有確認不能なpkill・killallによる一括終了を遮断する",
    ("shell_checks_process", "_check_bash_self_matching_pgrep"): "自身に一致して終わらなくなるpgrep -fを遮断する",
    ("task_document_launch", "_check_agent_prompt"): "役割文書の必須入力不足による起動失敗を遮断する",
    (
        "user_facing_checks",
        "decide_user_facing_text_tool",
    ): "ユーザー向け入力欄の記述言語違反を遮断する（説明が日本語なら再発行で通る）",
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
    pretooluse_dir = pathlib.Path(__file__).resolve().parent / "pretooluse"
    found: set[tuple[str, str]] = set()
    for path in sorted(pretooluse_dir.glob("*.py")):
        if path.name.endswith("_test.py"):
            continue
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
