"""遮断するhookの一覧を固定し、遮断の追加をレビューで確認できる変更にする。  pyfltr: allow-comment

遮断は`agent-basics:writing-standards/references/claude-hooks-block-warn.md`「遮断と警告の選択」の条件
（認可・破壊・データの整合性・公開契約）と、特定の手段の可否に依存しない解消の操作を満たす時に限る。
資料の取得やスキルの起動だけで解消する遮断は、観測できないホストや起動できない状況で回復できなくなった（2026-11-24、Antigravity）。
各項目の値は、スキルや資料の可否に依存しない解消の操作を書く。
"""

import re

from scripts.verification_scan_rules import scan_files

ALLOWED_BLOCK_HOOKS = {
    "repository-protection": "認可の境界。登録の編集可否を変えるのはユーザーの判断",
    "pretooluse": "統合フック。安全・認可・公開契約の判定だけを遮断し、資料の取得の観測に依存する判定は警告にする",
}


def test_block_hooks_are_listed() -> None:
    found: set[str] = set()
    for path in scan_files(__file__):
        text = path.read_text(encoding="utf-8")
        for literal, name in re.findall(r"(?:block_formatter|_block_notice_formatter)\(\s*(?:\"([^\"]+)\"|(\w+))\s*\)", text):
            constant = re.search(rf"^{name}\s*=\s*\"([^\"]+)\"", text, re.MULTILINE) if name else None
            found.add(literal or (constant.group(1) if constant else name))
    assert found == set(ALLOWED_BLOCK_HOOKS), "遮断するhookを増減する時は条件を確かめて一覧を更新する"
