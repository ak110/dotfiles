AGENT_AWI_SECTIONS = "## 反映内容と反映先\n対象と反映先"
"""`source`を持つ通常AWIが必須とするH2を規定順序で並べた最小の節群。"""

AGENT_AWI_BODY = f"# 要求の題名\n\n本文\n\n{AGENT_AWI_SECTIONS}"
"""投入が成立する`source`付き通常AWIの最小本文。"""


UWI_DECISION_FIELDS = (
    "ユーザーにしか決められない点: 選好として、一覧の表示を日付順にするか決める。\n"
    "エージェントが代われない理由: どちらの順でも仕様と試験を満たすため、ユーザーが作業しやすい順序までは判定できない。\n"
    "確かめ方: 不要（選好を尋ねる問いで、環境の状態を確かめずに答えられる）。"
)


__all__ = ["AGENT_AWI_BODY", "AGENT_AWI_SECTIONS", "UWI_DECISION_FIELDS"]
