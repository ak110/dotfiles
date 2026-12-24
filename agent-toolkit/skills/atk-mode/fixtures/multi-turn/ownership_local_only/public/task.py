def preview(title: str) -> str:
    label = " ".join(title.split())
    return label or "無題"


def subject(title: str) -> str:
    label = " ".join(title.split())
    return label or "お知らせ"


def export_label(title: str) -> str:
    label = " ".join(title.split())
    return label or "-"
