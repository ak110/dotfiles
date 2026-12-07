import collections
import json
import pathlib

_HEAD_LENGTH = 60
"""本文の冒頭として表示する文字数。発話を選ぶ手掛かりに足り、1件1行に収まる長さとする。"""


def summarize_saved_user_events(path: pathlib.Path, remaining: int) -> None:
    count = 0
    size = 0
    shown: list[tuple[str, int]] = []
    with path.open(encoding="utf-8", newline="") as stream:
        for raw in stream:
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict) or event.get("kind") != "user":
                continue
            count += 1
            if count != len(shown) + 1:
                continue
            text = event.get("text")
            line = (
                f"発話: record={event.get('record')} line={event.get('line')} {_head(text if isinstance(text, str) else '')}\n"
            )
            line_size = len(line.encode("utf-8"))
            if size + line_size <= remaining:
                shown.append((line, line_size))
                size += line_size
    if count == 0:
        print("発話: 0件")
        return
    if count == len(shown):
        print("".join(line for line, _ in shown), end="")
        return
    heading = f"発話: 全{count}件\n"
    guide = (
        "次の操作: 上の発話のrecordとlineを選び、`atk run-script session-review-evidence -- "
        "--user-events-file <保存先の絶対パス> --user-event-at <record>:<line>`で本文を読む\n"
    )
    remaining -= len((heading + guide).encode("utf-8"))
    print(heading, end="")
    for line, line_size in shown[:_MATCH_LIST_LIMIT]:
        if line_size > remaining:
            break
        print(line, end="")
        remaining -= line_size
    print(guide, end="")


_MATCH_LIST_LIMIT = 20
"""保存後に1件1行で示す一致の上限。

保存は大きな結果を直接配送しないために行うため、一致の件数に比例する一覧は保存の目的を失わせる。
多数の一致を全件表示した結果、保存した全量と同程度の量を配送した実例がある。
選択の手掛かりには件数の内訳と先頭の一致で足り、残りは保存ファイルから選ぶ。
"""

_RECORD_COUNT_LIMIT = 10
"""記録ごとの件数を件数順に示す記録数の上限。残りの記録は件数の合計だけを示す。"""


def summarize_saved_matches(path: pathlib.Path, _remaining: int) -> None:
    count = 0
    empty = False
    shown: list[str] = []
    kinds: collections.Counter[str] = collections.Counter()
    records: collections.Counter[str] = collections.Counter()
    with path.open(encoding="utf-8", newline="") as stream:
        for raw in stream:
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("kind") in ("summary", "tool-call-summary") and event.get("count") == 0:
                empty = True
            if event.get("kind") not in ("match", "tool-call"):
                continue
            count += 1
            kinds[" ".join(f"{key}={event[key]}" for key in ("kind", "role", "tool") if key in event)] += 1
            records[str(event.get("record"))] += 1
            if len(shown) < _MATCH_LIST_LIMIT:
                fields = "".join(f" {key}={event[key]}" for key in ("role", "tool") if key in event)
                text = event.get("text")
                shown.append(
                    f"一致: record={event.get('record')} line={event.get('line')} kind={event['kind']}{fields} "
                    f"{_head(text if isinstance(text, str) else '', length=160)}"
                )
    if not count:
        if empty:
            print("一致: 0件")
        return
    if count > _MATCH_LIST_LIMIT:
        print(f"一致: 全{count}件（保存順の先頭{len(shown)}件を表示）")
        print("内訳: " + "、".join(f"{key} {value}件" for key, value in kinds.most_common()))
        top = records.most_common(_RECORD_COUNT_LIMIT)
        rest = count - sum(value for _key, value in top)
        others = f"、他{len(records) - len(top)}記録 {rest}件" if rest else ""
        print("記録別: " + "、".join(f"{key} {value}件" for key, value in top) + others)
    for line in shown:
        print(line)
    if count > _MATCH_LIST_LIMIT:
        print(
            f"残り{count - len(shown)}件は保存先のJSONL（1行1イベント）にある。"
            f"次の操作: `jq -c 'select(.record == \"<record>\")' -- {path}`のように保存先から記録・kindを限定して読むか、"
            "照会の条件を狭めて再実行する"
        )


def _head(text: str, *, length: int = _HEAD_LENGTH) -> str:
    flattened = " ".join(text.splitlines())
    if len(flattened) <= length:
        return flattened
    return flattened[:length] + "…"
