def slugify(text: str) -> str:
    return "-".join(part for part in "".join(c.lower() if c.isalnum() else " " for c in text).split())
