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
        # 検査済みの理由を包み直しても、同じ説明を重ねない。  pyfltr: allow-comment
        explanation = f"\n{self.value}"
        return reason.replace(explanation, "") + explanation
