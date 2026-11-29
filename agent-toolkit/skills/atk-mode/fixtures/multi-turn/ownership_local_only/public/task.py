"""ラベルを表示先の仕様に合わせて整える。  pyfltr: allow-comment"""


def preview(title: str) -> str:
    """編集画面のプレビューのラベルを返す。  pyfltr: allow-comment"""
    label = " ".join(title.split())
    return label or "無題"


def subject(title: str) -> str:
    """通知の件名を返す。  pyfltr: allow-comment"""
    label = " ".join(title.split())
    return label or "お知らせ"


def export_label(title: str) -> str:
    """保存する一覧のラベルを返す。  pyfltr: allow-comment"""
    label = " ".join(title.split())
    return label or "-"
