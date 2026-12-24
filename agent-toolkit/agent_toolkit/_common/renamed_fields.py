"""担当どうしが渡す項目の、改名前と改名後の名前を対応付ける。

2026年12月24日に、中身が分かる名前へ改めた。改名の前に始まった会話は古い役割文書を読んだまま続き、
過去の会話の記録にも古い名前が残るため、入力でも返却でも両方を読む。
pyfltr: allow-comment
"""

from collections.abc import Collection, Mapping, Sequence

from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._common.rejection import Check

EVALUATION_WIS = "評価用WIの一覧"
REVIEW_RESULT_FILE = "レビュー結果のファイル"
VERIFICATION_RESULT_FILE = "検証結果のファイル"

CURRENT_NAMES = {
    "要求原本": "要求の全文",
    "調査原本": "調査の記録",
    "検証結果の返却原本": VERIFICATION_RESULT_FILE,
    "正式原本": REVIEW_RESULT_FILE,
    "評価用WI原本": EVALUATION_WIS,
}
FORMER_NAMES = {current: former for former, current in CURRENT_NAMES.items()}

REVIEW_RESULT_FILE_LABELS = (REVIEW_RESULT_FILE, FORMER_NAMES[REVIEW_RESULT_FILE])


def other_name(name: str) -> str | None:
    return CURRENT_NAMES.get(name) or FORMER_NAMES.get(name)


def with_accepted_names(params: Mapping[str, str], accepted: Collection[str]) -> dict[str, str]:
    """入力名を、役割文書が宣言する側の名前へそろえる。

    役割文書は改名の前と後のどちらもありうるため、宣言にある方を選ぶ。どちらも宣言にない名前は変えない。
    同じ項目を両方の名前で渡した時は、値が同じなら1つにまとめ、違えばどちらが正しいか決められないため拒否する。
    pyfltr: allow-comment
    """
    result: dict[str, str] = {}
    source: dict[str, str] = {}
    for given, value in params.items():
        other = other_name(given)
        name = other if other is not None and given not in accepted and other in accepted else given
        if name in result and result[name] != value:
            raise ActionableError(
                Check.MISTAKE.explain(f"同じ項目を、改名の前後の名前で違う値にして渡している: {source[name]}、{given}"),
                next_action=f"正しい値を`{name}`だけで渡し直す",
            )
        result[name] = value
        source[name] = given
    return result


def value(params: Mapping[str, str], name: str) -> str | None:
    """今の名前で項目を読む。改名前の役割文書で受け取った入力なら、古い名前から読む。  pyfltr: allow-comment"""
    return params.get(name, params.get(FORMER_NAMES.get(name, name)))


def labeled_value(lines: Sequence[str], labels: Collection[str]) -> str | None:
    """`<見出し>: <値>`の行の値を返す。値が違う行が複数あれば、決められないためNoneを返す。  pyfltr: allow-comment"""
    prefixes = tuple(f"{label}: " for label in labels)
    values = {line.partition(": ")[2].strip() for line in lines if line.startswith(prefixes)}
    return values.pop() if len(values) == 1 else None
