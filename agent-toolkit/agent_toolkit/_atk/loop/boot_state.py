"""後任は起動のたびに、担当・レーン・公開の記録を1つずつ開いていた。
2026年12月16日10時からの24時間では、最初のターンが平均32.5応答・1.75ドルで、読み込んだ約8.5万トークンを以後の全応答が読
み直していた。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import pathlib
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from agent_toolkit._atk import lane_records, lane_stage, runner_records_port
from agent_toolkit._atk.loop import agent_names, children, intake_status, lane_timeline, snapshot
from agent_toolkit._atk.wi import entry_index
from agent_toolkit._common import agents_db, display_time
from agent_toolkit._common.diagnostic_redaction import redact_secrets

HEADING = "## 起動時点の状態"
PENDING_FULL_BYTES = 400
_PENDING_TITLE_CHARS = 80
_PENDING_TAIL_CHARS = 160
"""2026年12月21日のeuryaleでは、4,096バイトまで全文を載せた記録が41件・約5.4万字あり、起動の依頼の9割を占めて増
え続けていた。 pyfltr: allow-comment(判断の理由)
"""
_LIST_SECONDS = 60


def text(directory: pathlib.Path, private_notes: pathlib.Path, supervisor_id: str, *, now: float) -> str:
    visible: set[str] | None = None

    def read_agents() -> Iterable[str]:
        nonlocal visible
        listed: set[str] = set()
        lines = list(_agents(supervisor_id, listed))
        visible = listed
        return lines

    agents = _part("担当", "atk agents list", read_agents)
    parts = [
        f"{HEADING}（{display_time.format_display_time(now)}）\n\n"
        "スーパーバイザーが起動時点で抜き出した一覧。起動直後のレーン回収の判断もこれを使い、一覧を取り直さない。"
        "取り直すのは、下に「読めなかった」とある項目、伝言の担当・レーンが下にない時、伝言と食い違う時、進みが止まって見える時だけで、当たる項目だけを読む。",
        _part("処理量とキュー", "atk wi process-loop snapshot", lambda: _throughput(directory, private_notes, now)),
        _part(
            "保留の見直し",
            "atk wi process-loop status",
            lambda: [intake_status.display_line(now=now), "再開可は見直しの目安であり、保留の解除や承認ではない。"],
        ),
        _part("レーン", "atk lane delete --list", lambda: _lanes(supervisor_id, now, visible)),
        agents,
        _part("満員で断られた起動", "atk agents start", lambda: _refused_starts(supervisor_id)),
        _part(
            "完了していない公開",
            "process-loop/publications/*/pending.md",
            lambda: publications(publication_records(directory.parent)),
        ),
    ]
    return "\n\n".join(parts) + "\n"


def _part(title: str, source: str, read: Any) -> str:
    try:
        lines = list(read())
    except Exception as error:  # noqa: BLE001  # 状態の一部を読めなくても後任の起動を止めない
        lines = [f"読めなかった（{type(error).__name__}: {redact_secrets(str(error))}）。`{source}`で読む。"]
    return f"### {title}\n\n" + "\n".join(lines or ["なし"])


def _throughput(directory: pathlib.Path, private_notes: pathlib.Path, now: float) -> Iterable[str]:
    lines = snapshot.summary(directory, private_notes, now=now, cache_path=directory / entry_index.CACHE_NAME)
    return [f"- {line}" for line in lines]


def _lanes(supervisor_id: str, now: float, visible: set[str] | None) -> Iterable[str]:
    listed = lane_records.list_resources()
    if listed["errors"]:
        raise ValueError(listed["errors"][0])
    callers = frozenset({supervisor_id})
    for row in listed["records"]:
        record, path = row["record"], pathlib.Path(row["record_path"])
        if record.get("ready") is not True or lane_records.recovered(record):
            continue
        yield _lane_line(record, path, callers, now, visible)


def _lane_line(
    record: Mapping[str, Any], path: pathlib.Path, callers: frozenset[str], now: float, visible: set[str] | None
) -> str:
    lane = str(record.get("lane") or "")
    try:
        stage = str(lane_stage.stage(dict(record)))
        allocation = lane_records.allocation(dict(record))
        rest = sorted(lane_records.held_wis(dict(record)))
        wis = f"残り{len(rest)}件（{'、'.join(rest) or 'なし'}）、処置済み{len(allocation['lane_wis']) - len(rest)}件"
        state, owned = lane_records.lane_wi_ownership(dict(record), callers)
        ownership = {
            "owned": "",
            "unleased": "。所有する会話なし",
            "foreign": "。他のセッションが所有するWIを含む",
        }[state]
        sessions = lane_records.delegate_agents(owned)
        ownership += "。委譲先: " + ("、".join(sessions) or "なし")
        if visible is not None and (missing := sorted(set(sessions) - visible)):
            ownership += f"。担当一覧にない{'、'.join(missing)}は`atk agents send-message`で同じセッションを続けられる"
    except Exception as error:  # noqa: BLE001  # 割当を読めない登録も、あることは示す
        stage, wis, ownership = "読めない", f"読めない（{redact_secrets(str(error))}）", ""
    reports = [entry for entry in lane_timeline.report_entries(path, lane) if entry[0] <= now]
    latest = f"{reports[-1][1]} {display_time.format_display_time(reports[-1][0])} {reports[-1][2]}" if reports else "なし"
    target = f"{pathlib.Path(str(record.get('repo'))).name}:{record.get('base_branch')}"
    return (
        f"- {record.get('display_lane') or lane}（{lane}、{target}）\n"
        f"  - WI: {wis}{ownership}\n"
        f"  - 最新の報告: {latest}。段階: {stage}\n"
        f"  - 作業ツリー: {record.get('worktree')}。登録: {path}"
    )


def _agents(supervisor_id: str, visible: set[str]) -> Iterable[str]:
    result = children.atk(["agents", "list", "--json"], session_id=supervisor_id, timeout=_LIST_SECONDS)
    if result.returncode != 0:
        raise ValueError(children.tail(result, 300))
    sessions: Sequence[Mapping[str, Any]] = children.json_output(result)["sessions"]
    ended = agents_db.parents_ended()
    left = False
    failures = {row["session_id"]: row for row in agents_db.orphaned_failures(supervisor_id)}
    for row in [*(row for row in sessions if row["session_id"] not in failures), *failures.values()]:
        failed = row["session_id"] in failures
        uncollected = "起動の失敗は未回収" if failed else "結果は未回収" if row.get("result_available") else ""
        parent = row["host_session_id"] if failed else ended.get(row["session_id"])
        visible.add(row["session_id"])
        model = "/".join(str(row[key]) for key in ("engine", "model", "effort") if row.get(key))
        facts = [model, str(row.get("status")), uncollected]
        if uncollected and parent is not None:
            facts.append(f"起動した担当{parent}は終了")
            left = True
        yield f"- {agent_names.name(row)}: {row['session_id']}（{'、'.join(filter(None, facts))}）"
    if left:
        yield (
            "\n起動した担当が終了した行は、"
            "`atk agents transfer-ownership --predecessor-session-id <起動した担当> --session-id <その行のID>`で引き取り、"
            "届いた結果の失敗と`気付いた改善点:`まで処置する。"
        )


def _refused_starts(supervisor_id: str) -> Iterable[str]:
    if not (starts := runner_records_port.refused_starts(supervisor_id)):
        return
    yield (
        "前任が頼んで断られ、まだ始めていない仕事。空きの知らせが来たら、今も始めるものを次のコマンドで頼む。"
        "始めたものと、知らせの後に頼まなかったものは、自動で外れる。着手を戻したWIの仕事は、着手からやり直す。\n"
    )
    for at, command in starts:
        yield f"- {display_time.format_display_iso(at)}に断られた:\n\n````sh\n{command}\n````\n"


def publication_records(loop: pathlib.Path) -> list[pathlib.Path]:
    paths = (loop / "publications").glob("*/pending.md")
    return sorted(paths, key=lambda path: (path.stat().st_mtime, path), reverse=True)


def publications(records: Iterable[pathlib.Path]) -> Iterable[str]:
    for path in records:
        body = path.read_text(encoding="utf-8", errors="replace").strip()
        lines = body.splitlines()
        if len(body.encode()) > PENDING_FULL_BYTES:
            title = lines[0].lstrip("# ")[:_PENDING_TITLE_CHARS]
            tail = lines[-1].lstrip("- ")[:_PENDING_TAIL_CHARS]
            yield f"- {path}（{len(lines)}行。扱う時に開く）\n  > {title}\n  > 末尾: {tail}"
            continue
        yield f"- {path}\n\n" + "\n".join(f"  > {line}".rstrip() for line in lines)
