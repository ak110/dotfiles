"""日ごと・役割ごとの費用を長く残し、前の7日と前の4週の同じ曜日に並べる。

利用枠から求める続けられる額は、枠が増えると上がり、費用が増えても合格になる。
費用が良くなったかは、過去の実績との比較で判断する。
会話と担当の記録は7〜30日で消えるため、日ごとの合計だけを状態ディレクトリに残す。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import collections
import datetime
import json
import pathlib
import re
import statistics
from collections.abc import Callable, Iterable
from typing import Any

from agent_toolkit._atk.wi import frontmatter
from agent_toolkit._atk.wi.constants import SURPLUS_SOURCE
from agent_toolkit._common import atomic_file
from wi_stage_costs_records import _Usage
from wi_stage_costs_use import has_control_or_sentinel, sanitize_item_name

KINDS = {"normal": "通常のWI", "surplus": "余り枠のWI", "shared": "WIに付かない仕事", "unknown": "WIを特定できないレーン"}
"""費用を分ける種類と見出し。通常と余り枠は、それぞれの採用で割り、残りは全部の採用で割る。
pyfltr: allow-comment(判断の理由)
"""
_READ_FORMAT = "nested-startup-documents"
_KEPT_RECORDS = 6
"""保持期間（7日）で消える前に、さかのぼって集計する日数。 pyfltr: allow-comment(判断の理由)"""
_GROWTH = 1.5
_GROWTH_USD = 0.1
"""増えたと示す、比べる値からの倍率と1件あたりの差。小さい役割の揺れを除く。 pyfltr: allow-comment(判断の理由)"""
_READ_GROWTH = 2.0
_READ_GROWTH_USD = 1.0
_READ_TOP = 15
_READ_SAVED_LIMIT = 300
"""読んだものの名前ごとの比較で「増えた」と示す倍率・額の下限と、上位の表示件数・保存上限。
pyfltr: allow-comment(判断の理由)
"""

type Cell = tuple[str, str, str]
"""役割、モデル、費用の種類。 pyfltr: allow-comment(判断の理由)"""

_PURPOSES = (
    ("判定と試行", re.compile(r"trial|試行|試作|judge|judgment|判定|採点|scor|比較|probe|blind", re.IGNORECASE)),
    ("引き継ぎと実装", re.compile(r"引き継|引継|実装|handoff|exec|修正|fix", re.IGNORECASE)),
    (
        "調査と点検",
        re.compile(
            r"調査|点検|分析|反証|反例|原因|見直し|洗い出し|確認|survey|hunt|audit|inv|research|scan|refute|check|digest|explore",
            re.IGNORECASE,
        ),
    ),
    ("起草", re.compile(r"起草|起票|原稿|推敲|write|draft|awi|uwi", re.IGNORECASE)),
)


def purpose(launch_kind: str, label: str) -> str:
    """役割の文書を使わずに起動した担当の目的。日をまたいで比べられるよう、名前の語から決まった行へまとめる。
    pyfltr: allow-comment(判断の理由)
    """
    found = next((name for name, words in _PURPOSES if words.search(label)), None)
    return f"役割なし: {found or {'explore': '調査と点検', 'write': '起草'}.get(launch_kind, 'その他')}"


def header_of(wi_dir: pathlib.Path, name: str) -> dict[str, Any] | None:
    try:
        parsed = frontmatter.parse_frontmatter((wi_dir / name[:4] / name[4:6] / name).read_text(encoding="utf-8"))
    except OSError, UnicodeError:
        return None
    return parsed[0] if parsed else None


def _is_surplus(wi_dir: pathlib.Path, name: str) -> bool | None:
    header = header_of(wi_dir, name)
    return None if header is None else header.get("source") == SURPLUS_SOURCE


def surplus_shares(instances: list[dict[str, Any]], cache: dict[str, _Usage], wi_dir: pathlib.Path | None) -> dict[str, float]:
    """レーン担当ごとに、扱った作業項目のうち余り枠の割合を返す。まだ統合先に入っていない、渡した分も数える。
    pyfltr: allow-comment(判断の理由)
    """
    if wi_dir is None:
        return {}
    known: dict[str, bool | None] = {}
    shares = {}
    for instance in instances:
        names = set(instance["assigned_wis"])
        for sid in instance["sessions"]:
            names.update(name for event in cache[sid].handoffs for name in event["handed"])
        found = [known.setdefault(name, _is_surplus(wi_dir, name)) for name in names]
        values = [value for value in found if value is not None]
        if values:
            shares.update(dict.fromkeys(instance["sessions"], sum(values) / len(values)))
    return shares


def kind_shares(top: str | None, surplus: dict[str, float]) -> dict[str, float]:
    if top is None:
        return {"shared": 1.0}
    if top not in surplus:
        return {"unknown": 1.0}
    share = surplus[top]
    return {kind: part for kind, part in (("surplus", share), ("normal", 1.0 - share)) if part}


def start_of(day: datetime.date) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time()).astimezone()


def _path(state_dir: pathlib.Path) -> pathlib.Path:
    return state_dir / "session-review" / "daily-costs.json"


def _load(state_dir: pathlib.Path) -> dict[str, Any]:
    try:
        value = json.loads(_path(state_dir).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"日ごとの費用の記録がJSONのオブジェクトではない: {_path(state_dir)}")
    return value


def _reads_need_refresh(record: dict[str, Any]) -> bool:
    if record.get("read_format") != _READ_FORMAT or "reads" not in record:
        return True
    return any(has_control_or_sentinel(str(row[0])) for row in record.get("reads") or () if row)


def _sanitize_read_items(read_items: dict[str, Any]) -> list[list[Any]]:
    sanitized: dict[str, list[Any]] = {}
    for raw_name, (usd, cnt, total_c, max_c) in read_items.items():
        if usd <= 0 and cnt <= 0:
            continue
        name = sanitize_item_name(str(raw_name))
        entry = sanitized.get(name)
        if entry is None:
            sanitized[name] = [float(usd), int(cnt), int(total_c), int(max_c)]
        else:
            entry[0] += float(usd)
            entry[1] += int(cnt)
            entry[2] += int(total_c)
            if int(max_c) > entry[3]:
                entry[3] = int(max_c)
    return [
        [name, round(usd, 4), cnt, total_c, max_c]
        for name, (usd, cnt, total_c, max_c) in sorted(sanitized.items(), key=lambda item: -item[1][0])[:_READ_SAVED_LIMIT]
    ]


def saved_days(
    state_dir: pathlib.Path, until: datetime.datetime, price: Callable[[datetime.date], dict[str, Any]]
) -> dict[str, Any]:
    """終わった日のうち、残していない日を`price`で集計して足した全部の日。 pyfltr: allow-comment(判断の理由)"""
    days = _load(state_dir)
    last = until.astimezone().date() - datetime.timedelta(days=1)
    added = {}
    # 古い日から読むと、後の日は前の日のために残した読み取り結果を使える。 pyfltr: allow-comment(判断の理由)
    for back in reversed(range(_KEPT_RECORDS)):
        day = last - datetime.timedelta(days=back)
        key = day.isoformat()
        if key in days and not _reads_need_refresh(days[key]):
            continue
        value = price(day)
        if value["pruned"] or value.get("registration_gap"):
            continue
        cells = [[*row_key, round(usd, 4), round(count, 3)] for *row_key, usd, count in value["usd_by_role_model_kind"]]
        reads = _sanitize_read_items(value.get("read_items", {}))
        added[key] = {"cells": cells, "missing": len(value["missing_sessions"]), "reads": reads, "read_format": _READ_FORMAT}
    if added:
        # 集計の間に別の実行が足した日を消さず、古い区分の既存日には保存済みのcellsとmissingを保ったままreadsだけを足す。
        # pyfltr: allow-comment(判断の理由)
        current = _load(state_dir)
        merged = {**current}
        for key, record in added.items():
            if key not in merged:
                merged[key] = record
            elif _reads_need_refresh(merged[key]):
                merged[key] = {**merged[key], "reads": record["reads"], "read_format": _READ_FORMAT}
        days = dict(sorted(merged.items()))
        atomic_file.atomic_write(_path(state_dir), json.dumps(days, ensure_ascii=False))
    return days


def compared_days(last: datetime.date) -> tuple[list[datetime.date], list[datetime.date]]:
    """前の7日と、前の4週の同じ曜日。 pyfltr: allow-comment(判断の理由)"""
    return (
        [last - datetime.timedelta(days=back) for back in range(1, 8)],
        [last - datetime.timedelta(weeks=back) for back in range(1, 5)],
    )


def needed(days: dict[str, Any], last: datetime.date) -> dict[str, Any]:
    """`last`の比較に使う日だけ。別の場所へ引数で渡せる大きさに収める。 pyfltr: allow-comment(判断の理由)"""
    week, weekdays = compared_days(last)
    return {key: days[key] for day in (last, *week, *weekdays) if (key := day.isoformat()) in days}


def adoptions_by_day(processed: Iterable[dict[str, Any]], wi_dir: pathlib.Path) -> dict[str, collections.Counter[str]]:
    counts: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    for wi in processed:
        if wi["counted"]:
            count = counts[wi["at"].astimezone().date().isoformat()]
            header = header_of(wi_dir, wi["name"]) or {}
            count["surplus" if header.get("source") == SURPLUS_SOURCE else "normal"] += 1
    return counts


class Span:
    """いくつかの日を合わせた、役割ごとの1件の費用と、役割・モデルごとの1会話の費用。 pyfltr: allow-comment(判断の理由)"""

    def __init__(
        self, places: list[dict[str, Any]], adopted: dict[str, collections.Counter[str]], days: list[datetime.date]
    ) -> None:
        self.days = [key for day in days if all((key := day.isoformat()) in place for place in places)]
        self.counts = sum((adopted.get(day, collections.Counter()) for day in self.days), collections.Counter())
        self.adopted = self.counts["normal"] + self.counts["surplus"]
        self.usd: dict[tuple[str, str], float] = collections.defaultdict(float)
        self.models: dict[tuple[str, str], list[float]] = collections.defaultdict(lambda: [0.0, 0.0])
        for place in places:
            for day in self.days:
                for role, model, kind, usd, count in place[day]["cells"]:
                    for name in (role, "合計"):
                        self.usd[kind, name] += usd
                    self.usd["all", role] += usd
                    self.usd["all", "合計"] += usd
                    self.models[role, model][0] += usd
                    self.models[role, model][1] += count

    def per_adopted(self, kind: str, role: str) -> float | None:
        count = self.counts[kind] if kind in ("normal", "surplus") else self.adopted
        return self.usd.get((kind, role), 0.0) / count if count else None

    def per_session(self, role: str, model: str | None = None) -> str:
        """会話の数と1会話の額のセル。モデルを省くと、役割の全部のモデルを合わせる。 pyfltr: allow-comment(判断の理由)"""
        rows = [row for (name, used), row in self.models.items() if name == role and model in (None, used)]
        usd, count = (sum(column) for column in zip(*rows, strict=True)) if rows else (0.0, 0.0)
        return f"{count:.0f} | {money(usd / count if count else None)}"


def money(value: float | None) -> str:
    return "不明" if value is None else f"{value:.2f}"


def _grew(now: float | None, before: float | None) -> bool:
    return now is not None and before is not None and now >= before * _GROWTH and now - before >= _GROWTH_USD


def _ratio(now: float | None, before: float | None) -> str:
    return f"{now / before:.1f}倍" if now is not None and before else "不明" if now is None or before is None else "新規"


def _role_rows(now: Span, before: Span, same: Span) -> list[str]:
    lines = [
        "",
        f"| 種類 | 役割 | この日 | 前の7日（{len(before.days)}日分） | 同じ曜日（{len(same.days)}週分） "
        "| 前の7日との比 | 同じ曜日との比 | 増えた |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for kind, heading in {"all": "全部", **KINDS}.items():
        roles = sorted(
            {role for span in (now, before, same) for found, role in span.usd if found == kind},
            key=lambda role: (role != "合計", -now.usd.get((kind, role), 0.0)),
        )
        for role in roles:
            values = [span.per_adopted(kind, role) for span in (now, before, same)]
            if max(value or 0.0 for value in values) < _GROWTH_USD and role != "合計":
                continue
            grew = "増えた" if any(_grew(values[0], value) for value in values[1:]) else ""
            cells = [*map(money, values), *(_ratio(values[0], value) for value in values[1:]), grew]
            lines.append(f"| {heading} | {role} | {' | '.join(cells)} |")
    return lines


def _aggregate_reads(places: list[dict[str, Any]], day_key: str) -> dict[str, list[Any]]:
    merged: dict[str, list[Any]] = {}
    for place in places:
        for row in place.get(day_key, {}).get("reads") or ():
            raw_name, usd, cnt, total_c, max_c = row
            name = sanitize_item_name(str(raw_name))
            entry = merged.get(name)
            if entry is None:
                merged[name] = [float(usd), int(cnt), int(total_c), int(max_c)]
            else:
                entry[0] += float(usd)
                entry[1] += int(cnt)
                entry[2] += int(total_c)
                if int(max_c) > entry[3]:
                    entry[3] = int(max_c)
    return merged


def _read_rows(places: list[dict[str, Any]], last: datetime.date, week: list[datetime.date]) -> list[str]:
    last_key = last.isoformat()
    if not any("reads" in place.get(last_key, {}) for place in places):
        return []
    now_items = _aggregate_reads(places, last_key)
    if not now_items:
        return []
    past_keys = [
        key
        for key in (day.isoformat() for day in week)
        if all(
            "reads" in place[last_key]
            and "reads" in place.get(key, {})
            and place[key].get("read_format") == place[last_key].get("read_format")
            for place in places
        )
    ]
    past_days = [_aggregate_reads(places, key) for key in past_keys]
    past_top_names = {name for day in past_days for name, _ in sorted(day.items(), key=lambda item: -item[1][0])[:_READ_TOP]}
    evaluated: list[tuple[bool, float, str, float | None, int, int, int]] = []
    for name, (usd, cnt, total_c, max_c) in now_items.items():
        median = statistics.median(day.get(name, (0.0,))[0] for day in past_days) if past_days else None
        grew = median is not None and usd >= _READ_GROWTH_USD and (median == 0.0 or usd >= median * _READ_GROWTH)
        evaluated.append((grew, usd, name, median, cnt, total_c, max_c))
    top_names = {row[2] for row in sorted(evaluated, key=lambda row: -row[1])[:_READ_TOP]}
    shown = [row for row in evaluated if row[0] or row[2] in top_names]
    shown.sort(
        key=lambda row: (
            not row[0],
            not (bool(past_days) and row[2] in top_names and row[2] not in past_top_names),
            -row[1],
            row[2],
        )
    )
    lines = [
        "",
        f"読んだものの名前ごと（増えた行: 前の日々の中央値の{_READ_GROWTH:.0f}倍以上かつ{_READ_GROWTH_USD:.0f}ドル以上、"
        f"および額の上位{_READ_TOP}件）。",
        f"| 読んだもの | ドル | 前の日々の中央値（{len(past_keys)}日分） | 過去との比 | 1回の平均文字数 | 最大文字数 | 判定 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for grew, usd, name, median, cnt, total_c, max_c in shown:
        avg_text = f"{total_c / cnt:,.0f}" if cnt > 0 else "-"
        max_text = f"{max_c:,}" if cnt > 0 else "-"
        first_top = bool(past_days) and name in top_names and name not in past_top_names
        tags = [*((["増えた"]) if grew else ()), *((["初めて上位"]) if first_top else ())]
        lines.append(
            f"| {name} | {money(usd)} | {money(median)} | {_ratio(usd, median)} | {avg_text} | {max_text} | {'・'.join(tags)} |"
        )
    return lines


def comparison(
    places: dict[str, dict[str, Any]],
    adopted: dict[str, collections.Counter[str]],
    last: datetime.date,
    excluded: dict[str, str],
) -> list[str]:
    """`last`の費用を、過去と並べた表。`places`は場所の名前ごとの日別の費用。
    採用は全部の場所の件数なので、費用の欠けた場所があれば、1件あたりの表を出さない。 pyfltr: allow-comment(判断の理由)
    """
    hosts = [host for host, days in places.items() if last.isoformat() in days]
    title = f"## {last:%Y-%m-%d}の費用と過去の比較"
    if not hosts:
        return [title, "", "この日の費用の記録がないため、比べられない"]
    chosen = [places[host] for host in hosts]
    week, weekdays = compared_days(last)
    now, before, same = (Span(chosen, adopted, days) for days in ([last], week, weekdays))
    lines = [
        title,
        "",
        f"場所: {'、'.join(hosts)}。採用1件あたりのドル（通常と余り枠は、それぞれの採用で割る。ほかは全部の採用で割る）。",
        f"採用（全部の場所の分）: 通常{now.counts['normal']}件、余り枠{now.counts['surplus']}件。"
        "見逃した不具合を直した件数も採用に入るため、1件の費用だけでは、良くなったとも無駄とも言えない。",
        f"「増えた」は、どちらかの値の{_GROWTH}倍以上で、差が{_GROWTH_USD:.2f}ドル以上の行。",
    ]
    if missing := sum(place[last.isoformat()]["missing"] for place in chosen):
        lines.append(f"費用を読めない会話が{missing}件あり、その分は含まない")
    absent = {**dict.fromkeys(places.keys() - set(hosts), "この日の記録がない"), **excluded}
    if absent:
        reasons = "、".join(f"{host}（{reason}）" for host, reason in sorted(absent.items()))
        lines += ["", f"1件あたりの費用と過去との比は不明。費用を含めていない場所がある: {reasons}"]
    else:
        lines += _role_rows(now, before, same)
    lines += [
        "",
        "| 担当の役割 | モデル | この日の会話 | 1会話のドル | 前の7日の会話（全モデル） | 1会話のドル（全モデル） |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]
    total = now.usd["all", "合計"]
    lines += [
        f"| {role} | {model} | {now.per_session(role, model)} | {before.per_session(role)} |"
        for (role, model), (usd, _count) in sorted(now.models.items(), key=lambda item: -item[1][0])
        if usd >= total * 0.01
    ]
    lines += _read_rows(chosen, last, week)
    return lines
