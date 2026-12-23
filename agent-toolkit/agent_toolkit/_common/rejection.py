from enum import StrEnum


class Check(StrEnum):
    MISTAKE = (
        "うっかり防止の検査で、動かせない制約ではありません。"
        "守るべきことを確かめたら、示した指定か別の方法で自分で進めてください。"
    )
    OWNER = "動かせない制約: 他の担当の作業や資源を守ります。"
    DATA = "動かせない制約: データ、未保存の差分や共有履歴を守ります。"
    AUTHORITY = "動かせない制約: 公開や課金を含む操作の権限と利用条件を守ります。"
    SECRET = "動かせない制約: 秘匿値の漏えいを防ぎます。"

    def explain(self, reason: str) -> str:
        """理由に検査の種類を1回だけ添える。原因の側が付けた種類があれば、それを保つ。  pyfltr: allow-comment"""
        if any(check.value in reason for check in Check):
            return reason
        return f"{reason}\n{self.value}"
