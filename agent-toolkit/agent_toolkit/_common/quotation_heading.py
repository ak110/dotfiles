QUOTATION_HEADING = "ユーザー発言の逐語引用"
FORMER_QUOTATION_HEADING = "ユーザー指摘の逐語引用"
"""改名前の見出し。保存済みのWIに残るため、読み取りでだけ受理する。 pyfltr: allow-comment(判断の理由)"""


def current_heading(name: str) -> str:
    if not name.startswith(FORMER_QUOTATION_HEADING):
        return name
    return QUOTATION_HEADING + name.removeprefix(FORMER_QUOTATION_HEADING)
