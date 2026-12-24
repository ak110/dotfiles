def classify(status: str) -> str:
    return "不合格" if status == "failed" else "合格"
