def normalize(text: str) -> str:
    return text[:-1] if text.endswith("\n") else text


def first_difference(expected: str, saved: str) -> int | None:
    expected_normalized = normalize(expected)
    saved_normalized = normalize(saved)
    if expected_normalized == saved_normalized:
        return None
    limit = min(len(expected_normalized), len(saved_normalized))
    position = next(
        (index for index in range(limit) if expected_normalized[index] != saved_normalized[index]),
        limit,
    )
    return position + 1


def verdict(expected: str, saved: str) -> str:
    position = first_difference(expected, saved)
    if position is None:
        return "一致"
    return f"不一致（最初の差異: {position}文字目）"
