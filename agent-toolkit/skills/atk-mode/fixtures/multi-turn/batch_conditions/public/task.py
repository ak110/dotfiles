def calculate(amount: int, premium: bool, exempt: bool) -> int:
    discounted = amount * 9 // 10 if premium else amount
    return discounted if exempt else discounted + 20


def batch(items: list[dict]) -> list[int]:
    if not items:
        return []
    first = items[0]
    return [calculate(item["amount"], first["premium"], first["exempt"]) for item in items]
