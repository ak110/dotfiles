"""private-notesの共有設定（`atk-config.json`）を、キー単位で合成する。

共有先へ届かない間にcommitした共有設定は、復帰後の同期で共有先の上へ載せ直す。
JSONの行単位の比較では、別々のキーの変更でも隣り合う行なら競合するため、
手元が変えたキーだけを共有先の内容へ適用する。
同じキーを双方が別の値へ変えていた場合は、先に共有先へ届いた値を採用する。
他の環境が既に読んだ値を、後から届いた変更で覆さないためである。
採用しなかったキーは名前だけを警告で示し、資格情報を含み得る値は出力しない。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import json
from typing import Any

from agent_toolkit._atk import outcome
from agent_toolkit._atk.config_settings import SHARED_SETTINGS_FILENAME as FILENAME

_MISSING = object()
_TABLE_DEPTHS = {"repositories": 1, "account_settings": 2}


def merge(base: dict[str, Any], ours: dict[str, Any], theirs: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    merged = dict(ours)
    kept: list[str] = []
    for key in sorted(base.keys() | theirs.keys()):
        old, new, current = base.get(key, _MISSING), theirs.get(key, _MISSING), ours.get(key, _MISSING)
        if new in (old, current):
            continue
        if current == old:
            _assign(merged, key, new)
            continue
        depth = _TABLE_DEPTHS.get(key)
        table = _merge_table(old, current, new, depth) if depth is not None else None
        if table is None:
            kept.append(key)
            continue
        merged[key], kept_paths = table
        kept.extend(f"{key}.{path}" for path in kept_paths)
    return merged, kept


def _assign(target: dict[str, Any], key: str, value: object) -> None:
    if value is _MISSING:
        target.pop(key, None)
    else:
        target[key] = value


def _merge_table(base: object, ours: object, theirs: object, depth: int) -> tuple[str, list[str]] | None:
    """JSON文字列の表を`depth`段の入れ子まで合成する。表として読めなければ`None`を返す。

    基点に表がないときは、両方の端末が表を初めて作った場合として空の表から合成する。
    pyfltr: allow-comment(判断の理由)
    """
    if base is _MISSING:
        base = "{}"
    if not all(isinstance(value, str) for value in (base, ours, theirs)):
        return None
    try:
        parsed = [json.loads(str(value or "{}")) for value in (base, ours, theirs)]
    except json.JSONDecodeError:
        return None
    if not all(isinstance(value, dict) for value in parsed):
        return None
    merged, kept = _merge_rows(*parsed, depth)
    return json.dumps(merged, ensure_ascii=False, sort_keys=True), kept


def _merge_rows(
    base: dict[str, Any], ours: dict[str, Any], theirs: dict[str, Any], depth: int
) -> tuple[dict[str, Any], list[str]]:
    merged = dict(ours)
    kept: list[str] = []
    for key in sorted(base.keys() | theirs.keys()):
        old, new, current = base.get(key, _MISSING), theirs.get(key, _MISSING), ours.get(key, _MISSING)
        if new in (old, current):
            continue
        if current == old:
            _assign(merged, key, new)
            continue
        rows = [{} if value is _MISSING else value for value in (old, current, new)]
        if depth > 1 and all(isinstance(row, dict) for row in rows):
            row, kept_keys = _merge_rows(*rows, depth - 1)
            _assign(merged, key, row if row else _MISSING)
            kept.extend(f"{key}.{inner}" for inner in kept_keys)
        else:
            kept.append(key)
    return merged, kept


def merge_file(base: bytes, ours: bytes, theirs: bytes) -> tuple[bytes, list[str]] | None:
    try:
        values = [json.loads(data) for data in (base, ours, theirs)]
    except ValueError:
        return None
    if not all(isinstance(value, dict) for value in values):
        return None
    merged, kept = merge(*values)
    if merged == values[1]:
        return ours, kept
    return (json.dumps(merged, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(), kept


def report_kept(kept: list[str]) -> None:
    outcome.report_warning(
        f"共有設定{FILENAME}で、この環境が送信前に変えた次のキーは、共有先で先に変わっていた値を採用した: " + "、".join(kept),
        next_action="この環境で変えた値を使う場合は、`atk config set <キー> <値>`で設定し直す",
    )
