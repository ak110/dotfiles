import sys


def parse(line: str) -> list[str]:
    return [cell.strip() for cell in line.split(",")]


if __name__ == "__main__":
    for raw in sys.stdin:
        print("|".join(parse(raw)))
