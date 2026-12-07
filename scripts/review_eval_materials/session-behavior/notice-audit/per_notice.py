"""`--hook-notices`と同じ収集・重複除去で、hook通知1件ごとの記録位置を書き出す。  pyfltr: allow-comment

使い方: `per_notice.py <session_evidenceのscriptsディレクトリ> <出力JSONL> <session-review-evidenceの引数>...`
集計の件数（`--hook-notices`の`summary`）と出力の行数が一致することで、同じ母集団であることを確かめる。
"""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from typing import Any


def main() -> int:
    scripts = Path(sys.argv[1])
    out = Path(sys.argv[2])
    sys.path.insert(0, str(scripts))
    sre: Any = importlib.import_module("session_review_evidence")
    hn: Any = importlib.import_module("session_evidence_hook_notices")
    captured: dict[str, Any] = {}
    original_collect = sre._collect_records  # noqa: SLF001
    original_events = sre._hook_notice_events  # noqa: SLF001

    def collect(*args: Any, **kwargs: Any) -> Any:
        result = original_collect(*args, **kwargs)
        captured["collected"] = result[0]
        return result

    def events(records: list[Any]) -> Any:
        owner = {id(record): item.record_id for item in captured["collected"] for record in item.records}
        names = {
            hook.get("toolUseID"): hook["hookName"]
            for record in records
            for hook in hn._hook_records(record.entry)  # noqa: SLF001
            if isinstance(hook.get("toolUseID"), str) and isinstance(hook.get("hookName"), str)
        }
        seen: set[tuple[str, Any]] = set()
        with out.open("w", encoding="utf-8") as handle:
            for record in records:
                for hook in hn._hook_records(record.entry):  # noqa: SLF001
                    name = hook.get("hookName") or names.get(hook.get("toolUseID"))
                    for body in hn._hook_notice_bodies(hook):  # noqa: SLF001
                        for key, text, _display in hn._hook_notice_parts(body, name if isinstance(name, str) else None):  # noqa: SLF001
                            occurrence = hn._hook_occurrence(hook, record.line)  # noqa: SLF001
                            if (occurrence, key) in seen:
                                continue
                            seen.add((occurrence, key))
                            row = {
                                "record": owner.get(id(record)),
                                "line": record.line,
                                "timestamp": record.entry.get("timestamp"),
                                "occurrence": occurrence,
                                "hook": key.hook,
                                "hook_name": key.hook_name,
                                "tag": key.tag,
                                "kind_text": key.kind_text,
                                "body": text,
                            }
                            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        return original_events(records)

    sre._collect_records = collect  # noqa: SLF001
    sre._hook_notice_events = events  # noqa: SLF001
    return int(sre.main(sys.argv[3:]))


if __name__ == "__main__":
    raise SystemExit(main())
