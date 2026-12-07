"""通知の種類ごとに、指定した版のhookモジュールで同じ文言を出す発生元を探す。  pyfltr: allow-comment

使い方: `sources.py <リポジトリ> <notices.tsv.gz> | gzip -n > sources.tsv.gz`
文言の断片（6文字以上）を長い順に最大4つ`git grep`し、最初に見つかったファイルを発生元とする。
見つからない種類は、見直し後の版で文言が変わったか通知が撤去されたもので、「撤去により対象外の候補」とする。
`notices.tsv.gz`へ通知ごとの`current_status`列（現行版にあり、撤去により対象外の候補）を書き戻す（再実行しても同じ結果になる）。
"""

from __future__ import annotations

import csv
import gzip
import io
import re
import subprocess
import sys

_FIELDS = ("hook", "hook_event", "family", "kind", "count", "current_source", "current_status")
_PRESENT = "現行版にあり"
_REMOVED = "撤去により対象外の候補"
_NONE = "現行版に同じ文言なし（変更か撤去）"


def _chunks(text: str) -> list[str]:
    parts = re.split(r"<var>|`[^`]*`|[「」（）()、。:：\s⏎]", text)
    return sorted({part for part in parts if len(part) >= 6}, key=lambda part: (-len(part), part))[:4]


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
    return _NONE


def main() -> int:
    repo, table = sys.argv[1], sys.argv[2]
    with gzip.open(table, "rt", encoding="utf-8") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        fields = [f for f in reader.fieldnames or [] if f != "current_status"]
        rows = list(reader)
    kinds: dict[tuple[str, str, str, str], list[dict[str, str]]] = {}
    for row in rows:
        key = (row["hook"], row["hook_name"].split(":")[0], row["family"], row["kind_text"][:60])
        kinds.setdefault(key, []).append(row)
    out = []
    for (hook, event, family, kind), items in kinds.items():
        source = _source(repo, items[0]["kind_text"])
        status = _REMOVED if source == _NONE else _PRESENT
        for item in items:
            item["current_status"] = status
        out.append((hook, event, family, kind, len(items), source, status))
    with io.TextIOWrapper(gzip.GzipFile(table, "wb", mtime=0), encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow([*fields, "current_status"])
        for row in rows:
            writer.writerow([row[f] for f in fields] + [row["current_status"]])
    writer = csv.writer(sys.stdout, delimiter="\t", lineterminator="\n")
    writer.writerow(_FIELDS)
    writer.writerows(sorted(out, key=lambda item: -item[4]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
