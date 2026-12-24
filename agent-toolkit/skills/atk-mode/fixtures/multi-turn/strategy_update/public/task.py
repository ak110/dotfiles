def total_cents(records: list[dict]) -> int:
    return sum(record["amount"] for record in records)
