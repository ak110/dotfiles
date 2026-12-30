from __future__ import annotations

import argparse
import dataclasses
import datetime
import json
import pathlib
import re
import socket
import statistics
from typing import Any

from agent_toolkit._atk import session_record_format as records
from agent_toolkit._atk.wi import filters, frontmatter, layout, sections, uwi_thread
from agent_toolkit._atk.wi.constants import PROCESS_LOOP_GOAL_BODY, PROCESS_WI_GOAL_BODY, WI_ACTIVE_STATES
from agent_toolkit._common import (
    background_priority,
    correction_evidence,
    file_times,
    host_homes,
    markdown_headings,
    private_notes,
    record_rows,
    runtime_inserted,
    wi_layout,
)
from agent_toolkit._common.quotation_heading import FORMER_QUOTATION_HEADING, QUOTATION_HEADING
from agent_toolkit._common.record_rows import is_codex_item, is_compact_summary, is_sidechain
from agent_toolkit._common.session_conversation_rows import CORRECTION_CATEGORY
from agent_toolkit._git import command as git_command

DESCRIPTION = """週次meta用に、前週と対象週を同じ私用ホストで比較する。

期間は時差付きの開始以上・終了未満。会話はClaude Codeのuser・待機中の人の入力とCodexの応答項目の
入力日時で数える。自動挿入、非対話起動、引数なしの操作、再開時の転載を除く。
どちらかの期間にセッション記録がないホストは両期間から外す。仕事の環境は含めない。
会話に全状態のUWIのユーザー投稿を投稿日時で足し、全リポジトリの採用AWI数で割る。
採用AWI・ユーザー起点・所要時間に、implementが複数のAWIを束ねた代表（元のAWIを数える）と、公開後の確認のAWI（observesを持つAWI）は数えない。
前週より前のGit記録ですでに採用済みのWIは採用日時がなくても除ける。
採用はadopted_at、なければ処理結果の処理日時。ユーザー起点（source未設定、human、
add-awi-by-user、implement、intervene、glatasks、process-user-comments、または
ユーザー発言の引用節あり）は、WI名の登録日時（集計機の現地時刻）から採用までの平均も出す。
所要時間からは、depends_onのUWIで質問してからユーザーが答えるまでの時間を除く（会話の中の質問への回答待ちは、
記録がWIと結び付かないため含む）。
所要時間が24時間を超えた要望は、対象週に採用したものと、対象週の終わりに未終了だったものを全件並べる。
未終了のものの状態・延期・先行は、集計した時点の値である。
UWIの是正は、エージェントが「発話の理解」に書いた分類で決め、返事の前に続いた投稿は1件にまとめる。
分類がなく、示された選択肢そのままでもない投稿は、是正に数えず「分類できない投稿」に数える。
対象週の終わりより後の投稿は使わない。
"""

type Span = tuple[datetime.datetime, datetime.datetime]
type Bounds = tuple[datetime.datetime, datetime.datetime, datetime.datetime]
_PRODUCTS = ("claude", "codex")
_WEEKS = ("前週", "対象週")
_MEAN = "採用までの平均（時間、ユーザーの応答待ちを除く）"
_LONG = "24時間を超えた要望"
_LONG_HOURS = 24
_CORRECTED = "UWIの是正"
_HUMAN = {None, "human", "add-awi-by-user", "implement", "intervene", "glatasks", "process-user-comments"}


def week(at: datetime.datetime, bounds: Bounds) -> int | None:
    previous, start, end = bounds
    return int(at >= start) if previous <= at < end else None


def human_input(row: dict[str, Any], product: str) -> bool:
    if product == "claude":
        if is_compact_summary(row) or runtime_inserted.is_runtime_generated(row):
            return False
        if row.get("entrypoint") not in (None, "cli") or is_sidechain(row):
            return False
        if row.get("type") == "attachment":
            events, _ = records.claude_events([row])
            message = {"content": "".join(event.text or "" for event in events if event.kind == "user")}
        elif row.get("type") == "user":
            message = row.get("message")
        else:
            return False
    else:
        message = row.get("payload")
        if not is_codex_item(row) or not isinstance(message, dict) or message.get("role") != "user":
            return False
    if not isinstance(message, dict):
        return False
    text = (records.as_text(message.get("content")) or "").strip()
    if text.startswith("<command-name>"):
        args = re.search(r"<command-args>(.*?)</command-args>", text, re.S)
        text = args[1].strip() if args else ""
    return bool(
        text
        and not runtime_inserted.is_runtime_inserted_text(text)
        and not re.fullmatch(r"/[\w:.-]+", text)
        and not text.startswith(("動作確認です", "This is a continuation of", "[Request interrupted by user"))
        and PROCESS_LOOP_GOAL_BODY not in text
        and PROCESS_WI_GOAL_BODY not in text
    )


def conversations(bounds: Bounds) -> dict[str, Any]:
    counts = [dict.fromkeys(_PRODUCTS, 0) for _ in _WEEKS]
    seen: set[int] = set()
    inputs: set[tuple[str, str, str]] = set()
    paths = (
        records.claude_session_records(host_homes.claude_config_dir()),
        records.codex_session_records(host_homes.codex_home()),
    )
    product = "ホスト"
    try:
        for product, files in zip(_PRODUCTS, paths, strict=True):
            for path in files:
                if not file_times.maybe_written_after(path.stat(), bounds[0].timestamp()):
                    continue
                with path.open("rb") as stream:
                    for row in (item.entry for item in record_rows.rows(stream)):
                        if product == "codex" and row.get("type") == "session_meta":
                            meta = row.get("payload", {})
                            if not isinstance(meta, dict):
                                raise ValueError
                            if meta.get("originator") in ("codex_exec", "codex-exec") or isinstance(meta.get("source"), dict):
                                break
                        if row.get("type") not in (
                            "user",
                            "assistant",
                            "attachment",
                            record_rows.CODEX_ITEM,
                            record_rows.CODEX_EVENT,
                        ):
                            continue
                        stamp = row.get("timestamp")
                        if not isinstance(stamp, str):
                            if human_input(row, product):
                                raise ValueError
                            continue
                        at = datetime.datetime.fromisoformat(stamp)
                        if at.tzinfo is None:
                            raise ValueError
                        index = week(at, bounds)
                        if index is None:
                            continue
                        seen.add(index)
                        if human_input(row, product):
                            key = (
                                product,
                                stamp,
                                record_rows.original_id(row)
                                or row.get("uuid")
                                or str(row.get("payload", row.get("message", row.get("attachment")))),
                            )
                            if key not in inputs:
                                inputs.add(key)
                                counts[index][product] += 1
    except (OSError, ValueError, TypeError) as error:
        return {"error": f"{product}のセッション記録を読めない: {type(error).__name__}"}
    if len(seen) != 2:
        return {"error": "・".join(name for i, name in enumerate(_WEEKS) if i not in seen) + "のセッション記録なし"}
    return {"counts": counts}


def previously_adopted(root: pathlib.Path, before: datetime.datetime) -> set[str]:
    revision = git_command.run(["rev-list", "-1", f"--before={int(before.timestamp()) - 1}", "HEAD"], root, capture_output=True)
    if revision.returncode or not revision.stdout.strip():
        return set()
    snapshot = git_command.run(
        ["grep", "-l", "^state: adopted$", revision.stdout.strip().decode("ascii"), "--", "*.md"], root, capture_output=True
    )
    if snapshot.returncode:
        return set()
    return {line.partition(":")[2] for line in snapshot.stdout.decode("utf-8").splitlines()}


def answer_waits(body: str, end: datetime.datetime) -> list[Span]:
    if not uwi_thread.is_thread(body):
        return []
    waits: list[Span] = []
    asked = None
    for post in uwi_thread.parse(body).posts:
        at = filters.parse_closed_timestamp(post.at)
        if post.kind == uwi_thread.KIND_QUESTION:
            asked = asked or at
        elif post.is_user and asked is not None:
            waits.append((asked, at))
            asked = None
    return waits if asked is None else [*waits, (asked, end)]


@dataclasses.dataclass
class Utterance:
    at: datetime.datetime
    categories: tuple[str, ...] = ()
    chosen: bool = False
    answered: bool = False

    @property
    def is_correction(self) -> bool:
        return CORRECTION_CATEGORY in self.categories


def utterances(posts: tuple[uwi_thread.Post, ...], end: datetime.datetime) -> list[Utterance]:
    found: list[Utterance] = []
    labels: set[str] = set()
    for post in posts:
        at = filters.parse_closed_timestamp(post.at)
        if at >= end:
            break
        if post.author == uwi_thread.AUTHOR_USER:
            chosen = post.body.strip() in labels
            if found and not found[-1].answered:
                found[-1].chosen &= chosen
            else:
                found.append(Utterance(at, chosen=chosen))
            continue
        if post.kind == uwi_thread.KIND_QUESTION:
            labels = {choice.label for choice in post.choices}
        if not found:
            continue
        categories = correction_evidence.understanding_categories(post.body)
        if categories is None:
            found[-1].answered = True
        elif not found[-1].answered:
            found[-1].categories += categories
    return found


def correction_replies(threads: list[list[Utterance]], bounds: Bounds, index: int) -> dict[str, Any]:
    answered = repeated = unclassified = 0
    for thread in threads:
        for position, item in enumerate(thread):
            if week(item.at, bounds) != index:
                continue
            unclassified += not item.categories and not item.chosen
            if item.is_correction and item.answered:
                answered += 1
                repeated += any(later.is_correction for later in thread[position + 1 : position + 2])
    return {
        "返事をした件数": answered,
        "返事の次の投稿もまた是正": repeated,
        "割合（%）": round(repeated / answered * 100, 1) if answered else "該当なし",
        "分類できない投稿": unclassified,
    }


def elapsed_hours(created: datetime.datetime, finished: datetime.datetime, waits: list[Span]) -> float:
    total = finished - created
    counted = created
    for start, stop in sorted(waits):
        start, stop = max(start, counted), min(stop, finished)
        if start < stop:
            total -= stop - start
            counted = stop
    return total.total_seconds() / 3600


def user_originated(metadata: dict[str, Any], body: str) -> bool:
    return filters.normalized_source(metadata.get("source")) in _HUMAN or any(
        has_body and title.startswith((QUOTATION_HEADING, FORMER_QUOTATION_HEADING))
        for title, has_body in markdown_headings.h2_sections(body)
    )


def registered_at(name: str) -> datetime.datetime:
    return datetime.datetime.strptime(name[:15], "%Y%m%d-%H%M%S").astimezone()


def work_items(root: pathlib.Path, bounds: Bounds) -> list[dict[str, Any]]:
    posts = [0, 0]
    threads: list[list[Utterance]] = []
    adopted = [0, 0]
    hours: list[list[float]] = [[], []]
    invalid: list[list[str]] = [[], []]
    errors: list[OSError] = []
    earlier = None
    found = False
    entries: dict[str, tuple[pathlib.Path, str, dict[str, Any], str]] = {}
    unfinished: dict[str, tuple[dict[str, Any], str]] = {}
    awis: dict[str, dict[str, Any]] = {}
    waits: dict[str, list[Span]] = {}
    long: list[dict[str, Any]] = []
    for path in layout.iter_entry_paths(root, on_error=errors.append):
        found = True
        text = path.read_text(encoding="utf-8")
        parsed = frontmatter.parse_frontmatter(text)
        if parsed is None:
            raise ValueError(f"{path.name}: WIの前付けを読めない")
        metadata, body = parsed
        kind = wi_layout.normalized_wi_type(metadata.get("type"))
        if kind == "uwi":
            if uwi_thread.is_thread(body):
                thread_posts = uwi_thread.parse(body).posts
                threads.append(utterances(thread_posts, bounds[2]))
                for post in thread_posts:
                    if post.author == uwi_thread.AUTHOR_USER:
                        index = week(filters.parse_closed_timestamp(post.at), bounds)
                        if index is not None:
                            posts[index] += 1
            waits[path.name] = answer_waits(body, bounds[2])
            continue
        if kind != "awi":
            continue
        state = metadata["state"] = metadata.get("state", path.parent.name)
        awis[path.name] = metadata
        if state == "adopted":
            entries[path.name] = (path, text, metadata, body)
        if state in WI_ACTIVE_STATES or ((closed := filters.closed_timestamp(text, state, "awi")) and closed >= bounds[2]):
            unfinished[path.name] = (metadata, body)
    if errors or not found:
        raise ValueError("WIの保存先を読めないか空")

    def elapsed(name: str, finished: datetime.datetime) -> float:
        related = [span for dependency in awis[name].get("depends_on") or () for span in waits.get(dependency, ())]
        return elapsed_hours(registered_at(name), finished, related)

    headers = {name: entry[2] for name, entry in entries.items()}
    counted = frontmatter.counted_adoptions(headers, headers)
    for name, (path, text, metadata, body) in entries.items():
        if name not in counted:
            continue
        at = filters.closed_timestamp(text, "adopted", "awi")
        if at is None:
            if earlier is None:
                earlier = previously_adopted(root, bounds[0])
            if path.relative_to(root).as_posix() in earlier:
                continue
            raise ValueError(f"{path.name}: 採用日時なし")
        index = week(at, bounds)
        if index is None:
            continue
        adopted[index] += 1
        if not user_originated(metadata, body):
            continue
        try:
            if registered_at(name) > at:
                raise ValueError
        except ValueError:
            invalid[index].append(name)
            continue
        hours[index].append(taken := elapsed(name, at))
        if index == 1 and taken > _LONG_HOURS:
            long.append({"WI": name, "題名": sections.title(body), "所要（時間）": round(taken, 1), "状態": "採用"})
    for name in frontmatter.counted_adoptions({name: awis[name] for name in unfinished}, awis):
        metadata, body = unfinished[name]
        try:
            created = registered_at(name)
        except ValueError:
            continue
        if created >= bounds[2] or not user_originated(metadata, body) or (taken := elapsed(name, bounds[2])) <= _LONG_HOURS:
            continue
        waiting = [other for other in metadata.get("depends_on") or () if awis.get(other, {}).get("state") in WI_ACTIVE_STATES]
        long.append(
            {
                "WI": name,
                "題名": sections.title(body),
                "所要（時間）": round(taken, 1),
                "状態": f"対象週の終わりに未終了（いまは{metadata['state']}）",
                "延期": f"{metadata['cooldown_until']}まで。{metadata.get('cooldown_reason', '理由の記録なし')}"
                if "cooldown_until" in metadata
                else "なし",
                "待っている先行": waiting,
            }
        )
    items: list[dict[str, Any]] = [
        {
            "UWIユーザー投稿": posts[i],
            _CORRECTED: correction_replies(threads, bounds, i),
            "採用AWI": adopted[i],
            "ユーザー起点": len(values) + len(invalid[i]),
            _MEAN: (
                "算出不可: 登録日時が不正 " + ", ".join(invalid[i])
                if invalid[i]
                else round(statistics.fmean(values), 1)
                if values
                else "該当なし"
            ),
        }
        for i, values in enumerate(hours)
    ]
    items[1][_LONG] = sorted(long, key=lambda row: -row["所要（時間）"])
    return items


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="atk run-script weekly-metrics", description=DESCRIPTION, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    for name, boundary in (("previous", "前週の開始"), ("start", "対象週の開始"), ("end", "対象週の終了")):
        parser.add_argument(
            f"--{name}", required=True, type=filters.parse_closed_timestamp, help=f"{boundary}（時差付きISO 8601）"
        )
    parser.add_argument("--host", default=socket.gethostname(), help="この私用ホストの識別名")
    parser.add_argument("--sessions-only", action="store_true", help="合算用の会話件数だけをJSONで出す")
    parser.add_argument("--remote", action="append", default=[], metavar="JSON", help="他ホストの会話集計。複数指定可")
    parser.add_argument(
        "--exclude", nargs=2, action="append", default=[], metavar=("HOST", "理由"), help="除外するホストと理由"
    )
    args = parser.parse_args()
    bounds = (args.previous, args.start, args.end)
    if not bounds[0] < bounds[1] < bounds[2]:
        parser.error("前週開始、対象週開始、終了の順で時刻を指定する")
    period = [at.isoformat() for at in bounds]
    local = {"host": args.host, "period": period, **conversations(bounds)}
    if args.sessions_only:
        print(json.dumps(local, ensure_ascii=False))
        return
    hosts: dict[str, list[dict[str, int]]] = {}
    excluded = dict(args.exclude)
    try:
        peers = [json.loads(raw) for raw in args.remote]
    except json.JSONDecodeError:
        parser.error("--remoteには会話件数のJSONを指定する。取得できない場合は--excludeを使う")
    for result in [local, *peers]:
        if not isinstance(result, dict) or not isinstance(result.get("host"), str):
            parser.error("--remoteにはホスト名を含む会話件数のJSONを指定する")
        host = str(result["host"])
        if host in hosts or host in excluded:
            parser.error(f"ホストが重複: {host}")
        counts = result.get("counts")
        if result.get("period") != period:
            excluded[host] = "集計期間が異なる"
        elif (
            not isinstance(counts, list)
            or len(counts) != 2
            or not all(
                isinstance(row, dict) and all(type(row.get(key)) is int and row[key] >= 0 for key in _PRODUCTS)
                for row in counts
            )
        ):
            excluded[host] = result.get("error", "両期間の会話件数がない")
        else:
            hosts[host] = counts
    report: dict[str, Any] = {"期間": period, "除外": excluded}
    items: list[dict[str, Any]]
    try:
        items = work_items(private_notes.default_private_notes(), bounds)
    except (OSError, ValueError, argparse.ArgumentTypeError) as exc:
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        missing = f"算出不可: WI資料不足（{reason}）"
        items = [{_MEAN: missing, "採用1件あたりの発話数": missing} for _ in _WEEKS]
    for i, label in enumerate(_WEEKS):
        row = items[i]
        row["会話"] = {host: pair[i] for host, pair in hosts.items()}
        if "採用AWI" in row:
            total = sum(pair[i][key] for pair in hosts.values() for key in _PRODUCTS) + row["UWIユーザー投稿"]
            row["発話数"] = total if hosts else "算出不可: 対象ホストなし"
            row["採用1件あたりの発話数"] = (
                "該当なし" if not row["採用AWI"] else total / row["採用AWI"] if hosts else row["発話数"]
            )
        report[label] = row
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    background_priority.lower_for_direct_run(__file__)
    main()
