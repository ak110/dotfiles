"""通知の種類ごとに、指定した版のhookモジュールで同じ文言を出す発生元を探す。  pyfltr: allow-comment

使い方: `sources.py <リポジトリ> <notices.tsv.gz> | gzip -n > sources.tsv.gz`
文言の断片（6文字以上）を長い順に最大4つ`git grep`し、最初に見つかったファイルを発生元とする。
見つからない種類は、見直し後の版で文言が変わったか通知が撤去されたものである。
"""

from __future__ import annotations

import csv
import gzip
import re
import subprocess
import sys

_FIELDS = ("hook", "hook_event", "family", "kind", "count", "current_source")


def _chunks(text: str) -> list[str]:
    parts = re.split(r"<var>|`[^`]*`|[「」（）()、。:：\s⏎]", text)
    return sorted({part for part in parts if len(part) >= 6}, key=len, reverse=True)[:4]


def _source(repo: str, text: str) -> str:
    for chunk in _chunks(text):
        result = subprocess.run(
            ["git", "-C", repo, "grep", "-l", "-F", chunk, "--", "agent-toolkit/agent_toolkit", ":!*_test.py"],
            capture_output=True,
            encoding="utf-8",
            check=False,
        )
        files = result.stdout.split()
        if files:
            return ";".join(files[:3])
    return "現行版に同じ文言なし（変更か撤去）"


def main() -> int:
    repo, table = sys.argv[1], sys.argv[2]
    with gzip.open(table, "rt", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle, delimiter="\t"))
    kinds: dict[tuple[str, str, str, str], list[dict[str, str]]] = {}
    for row in rows:
        key = (row["hook"], row["hook_name"].split(":")[0], row["family"], row["kind_text"][:60])
        kinds.setdefault(key, []).append(row)
    out = [
        (hook, event, family, kind, len(items), _source(repo, items[0]["kind_text"]))
        for (hook, event, family, kind), items in kinds.items()
    ]
    writer = csv.writer(sys.stdout, delimiter="\t", lineterminator="\n")
    writer.writerow(_FIELDS)
    writer.writerows(sorted(out, key=lambda item: -item[4]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
