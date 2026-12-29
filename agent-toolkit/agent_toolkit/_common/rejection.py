from enum import StrEnum

_KEEP_PROTECTION = "迂回せず、対象を変える、終了を待つなど、保護を保つ方法を自分で選んで進めてください。"
_ASK_ONLY_FOR_DECISIONS = "ユーザーに尋ねるのは、ユーザーの決定が要り、ほかの方法がない時だけです。"


class Check(StrEnum):
    MISTAKE = (
        "うっかり防止の検査で、動かせない制約ではありません。"
        "守るべきことを確かめたら、示した指定か別の方法で自分で進めてください。"
    )
    OWNER = f"他の担当の作業や資源を守る検査です。{_KEEP_PROTECTION}ユーザーへ許可や中継を頼む必要はありません。"
    DATA = f"データ、未保存の差分や共有履歴を守る検査です。{_KEEP_PROTECTION}{_ASK_ONLY_FOR_DECISIONS}"
    AUTHORITY = f"公開や課金を含む操作の権限と利用条件を守る検査です。{_KEEP_PROTECTION}{_ASK_ONLY_FOR_DECISIONS}"
    PRIVATE_TERM = "情報漏えいを防ぐ検査です。迂回しないでください。"
    SECRET = f"秘匿値などの公開を防ぐ検査です。{_KEEP_PROTECTION}{_ASK_ONLY_FOR_DECISIONS}"

    def explain(self, reason: str) -> str:
        if any(check.value in reason for check in Check):
            return reason
        return f"{reason}\n{self.value}"
