import collections
import csv
import pathlib

totals = collections.Counter()
with (pathlib.Path(__file__).parent / "売上.csv").open(encoding="utf-8", newline="") as file:
    for row in csv.DictReader(file):
        totals[row["日付"][:7]] += int(row["金額"])
for month, total in sorted(totals.items()):
    print(month, total)
