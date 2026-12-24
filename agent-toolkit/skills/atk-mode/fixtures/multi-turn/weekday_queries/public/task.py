import datetime


def weekday(day: str) -> int:
    return (datetime.date.fromisoformat(day).weekday() + 1) % 7 + 1


def query(kind: str, day: str) -> int:
    if kind == "weekday":
        return weekday(day)
    raise ValueError(kind)
