"""同じ対象を求める判定規則ごとに、実行と判定した通知の標本と、実行とした操作の抜粋を出す。  pyfltr: allow-comment

使い方: `sample_executed.py <notices.tsv.gz> <conversation.jsonl> > executed-samples.tsv`
各規則（求める行動）から、期限内・遅れて実行の行を記録・行の順に最大3件取る。
"""

from __future__ import annotations

import argparse
import collections
import csv
import gzip
import json
import sys
from pathlib import Path

ACTIONS = (
    "次の通常commitへ帰属行を1行入れる",
    "commitメッセージを直して同じコマンドを再実行",
    "文書を全文取得する",
    "session-review-evidenceで照会する",
    "パイプ・リダイレクトを外してatkを単独で発行する",
    "標準エラーの破棄を外す",
    "単一リビジョンで検証し直す",
    "オプションを--の前へ移す",
    "自己一致しない形か起動時の識別子で待つ",
    "所有を確かめたPIDで終了する",
    "公開先を明示して再実行",
    "実在する絶対パスで再実行",
    "agents_serverで委譲する",
)
EXECUTED = {"期限内に実行", "遅れて実行"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("table", type=Path)
    parser.add_argument("conversation", type=Path)
    args = parser.parse_args()
    calls: dict[tuple[str, int], str] = {}
    with args.conversation.open(encoding="utf-8") as handle:
        for raw in handle:
            d = json.loads(raw)
            if d.get("kind") == "tool-call":
                calls[(d["record"], d["line"])] = d.get("text") or ""
    picked: dict[str, int] = collections.Counter()
    writer = csv.writer(sys.stdout, delimiter="\t", lineterminator="\n")
    writer.writerow(["action", "record", "line", "category", "action_line", "note", "action_excerpt"])
    with gzip.open(args.table, "rt", encoding="utf-8") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            if row["action"] not in ACTIONS or row["category"] not in EXECUTED or picked[row["action"]] >= 3:
                continue
            picked[row["action"]] += 1
            text = calls.get((row["record"], int(row["action_line"])), "")
            excerpt = " ".join(text.split())[:400]
            writer.writerow(
                [row["action"], row["record"], row["line"], row["category"], row["action_line"], row["note"], excerpt]
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
