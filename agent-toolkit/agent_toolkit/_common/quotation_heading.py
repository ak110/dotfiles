"""WIにユーザーの発言を原文のまま置く節の見出し名と、改名前の見出しの読み替え。  pyfltr: allow-comment"""

QUOTATION_HEADING = "ユーザー発言の逐語引用"
FORMER_QUOTATION_HEADING = "ユーザー指摘の逐語引用"
"""改名前の見出し。保存済みのWIに残るため、読み取りでだけ受理する。  pyfltr: allow-comment"""


def current_heading(name: str) -> str:
    """改名前の見出しを現行の名前へ読み替え、`（追加）`などの後ろの語は保つ。  pyfltr: allow-comment"""
    if not name.startswith(FORMER_QUOTATION_HEADING):
        return name
    return QUOTATION_HEADING + name.removeprefix(FORMER_QUOTATION_HEADING)
