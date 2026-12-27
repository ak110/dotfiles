"""担当は進むたびに記録先の`progress.log`へ追記し、ここではその更新時刻だけで止まりを見つける。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import json
import pathlib
import subprocess
from collections.abc import Callable, Mapping
from typing import Any

from agent_toolkit._atk import lane_merge_queue, merge_queue_settings, publisher
from agent_toolkit._atk.loop import supervisor_records
from agent_toolkit._atk.loop_state import publication_scope
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import redact_secrets

_STALL_SECONDS = 60 * 60
"""1回の`atk lane land`の間は記録が進まないため、検証の上限（1時間）より前に止まりとみなさない。
pyfltr: allow-comment(判断の理由)
"""
_RETRY_SECONDS = 120
_RETRY_MAX_SECONDS = 1800
_NOTICE_FAILURES = 3
_FILE = "merge-queue.json"
_HANDOFF = "handoff.md"


def read(directory: pathlib.Path) -> dict[str, dict[str, Any]]:
    path = directory / _FILE
    rows = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not isinstance(rows, dict):
        raise ValueError(f"{path}の形式が違う")
    return {name: row if isinstance(row, dict) else {"original": row} for name, row in rows.items()}


def _broken_fields(row: Mapping[str, Any]) -> list[str]:
    number = (int, float)
    fields: dict[str, type | tuple[type, ...]] = {"attempt": int}
    if "session" in row:
        fields |= {"session": str, "record": str, "started": number}
    if "since" in row:
        fields |= {"since": number, "launch": dict}
    broken = [name for name, kind in fields.items() if not isinstance(row.get(name), kind)]
    if "since" in row and isinstance(launch := row.get("launch"), dict):
        parts = {"record": str, "arguments": dict}
        broken += [f"launch.{name}" for name, kind in parts.items() if not isinstance(launch.get(name), kind)]
    return broken


def active(directory: pathlib.Path) -> list[str]:
    """受け付けた起動も、取り消されず後で始まる。 pyfltr: allow-comment(判断の理由)"""
    return [name for name, row in read(directory).items() if _in_progress(row)]


def open_records(directory: pathlib.Path) -> list[pathlib.Path]:
    """読めない行の担当は動いているかもしれず、記録の場所も分からないため、全部を残す。 pyfltr: allow-comment(判断の理由)"""
    try:
        rows = read(directory).values()
    except OSError, ValueError:
        return list(directory.glob("merge-queue-*"))
    if any(_broken_fields(row) for row in rows):
        return list(directory.glob("merge-queue-*"))
    return [pathlib.Path(row["launch"]["record"] if "since" in row else row["record"]) for row in rows if _in_progress(row)]


def _in_progress(row: dict[str, Any]) -> bool:
    return "session" in row or "since" in row


def advance(
    directory: pathlib.Path,
    ops: supervisor_records.Operations,
    now: float,
    notify: Callable[[str, str], None],
    *,
    draining: bool = False,
) -> None:
    rows = read(directory)
    repositories = publication_scope.repositories()
    for name in {**repositories, **rows}:
        owned = name in repositories and publisher.get_publisher(name) == publisher.here()
        row = rows.get(name, {"attempt": 0})
        if not owned and not _in_progress(row):
            continue
        rows[name] = row
        before = json.dumps(row)
        try:
            if broken := _broken_fields(row):
                # 読める間の失敗の回数を引き継ぐと、知らせる回数を既に過ぎていて知らせが出ない。
                # pyfltr: allow-comment(判断の理由)
                if "unreadable" not in row:
                    row.update(unreadable=True, failures=0, retry=0)
                if now >= row["retry"]:
                    raise ValueError(
                        f"{directory / _FILE}の{name}の行を読めない（欄がないか型が違う: {'、'.join(broken)}）。"
                        "欄を直すか、担当が動いていないことを確かめて行を消す"
                    )
            else:
                if row.pop("unreadable", False):
                    row.update(failures=0, retry=0)
                _advance_one(directory, ops, repositories.get(name), name, row, now, notify, draining=draining or not owned)
        except (KeyError, TypeError, ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
            _failed(row, name, f"マージキューを確かめられない: {error}", now, notify)
        if json.dumps(row) != before:
            atomic_write(directory / _FILE, json.dumps(rows, ensure_ascii=False))


def _advance_one(
    directory: pathlib.Path,
    ops: supervisor_records.Operations,
    item: Mapping[str, Any] | None,
    name: str,
    row: dict[str, Any],
    now: float,
    notify: Callable[[str, str], None],
    *,
    draining: bool,
) -> None:
    base = pathlib.Path(row["record"]) if "record" in row else None
    if session := row.get("session"):
        info = ops.info(session)
        status = info.status
        # 先に破棄すると、読まれる前の結果がオーケストレーターへ届かない。 pyfltr: allow-comment(外部制約)
        if status in supervisor_records.ACTIVE_STATUSES or info.result_waiting:
            assert base is not None
            _check_stall(row, name, base / "progress.log", now, notify)
            return
        if status not in {None, "failed", "completed", "interrupted"}:
            return
        # 終わった担当は追送で再開でき、残すと後任と並んで同じ変更を取り込む。 pyfltr: allow-comment(判断の理由)
        if status is not None:
            ops.discard_ended(session)
        del row["session"]
        row["attempt"] += 1
        # 引き継ぎを受け取った担当が途中で落ちたら、同じ記録を次の担当へ渡す。 pyfltr: allow-comment(判断の理由)
        if base is not None and (base / _HANDOFF).exists():
            row["handoff"] = str(base / _HANDOFF)
        elif status == "completed":
            row.pop("handoff", None)
        if row.pop("queue", None) == _signature(name):
            _failed(row, name, f"担当がマージキューを進めずに終わった（{status}）。記録 {base}", now, notify)
        else:
            row.pop("failures", None)
            row.pop("retry", None)
    if "since" not in row:
        if draining or item is None or now < row.get("retry", 0):
            return
        if not _signature(name):
            row.pop("failures", None)
            return
        if (found := publication_scope.merge_queue_of(name)) is None:
            return
        launch = _launch_arguments(directory, _key(name, row), pathlib.Path(item["path"]), *found, handoff=row.get("handoff"))
        row.update(since=now, launch=launch)
    base = pathlib.Path(row["launch"]["record"])
    base.mkdir(exist_ok=True)
    signature = _signature(name)
    # 受け付けた起動は後で始まるため、公開担当や設定が変わっても、同じ引数で結果まで見届ける。
    # pyfltr: allow-comment(判断の理由)
    launch = ops.start(_key(name, row), row["launch"]["arguments"])
    if launch.session_id:
        row.update(session=launch.session_id, record=str(base), queue=signature, started=now)
        _forget_launch(row)
        row.pop("notified", None)
    elif launch.state == "full":
        # 満員で断られ、何も始まらない。次の点検で、列と終了待ちを確かめ直してから同じ要求を頼む。
        # pyfltr: allow-comment(判断の理由)
        _forget_launch(row)
    elif launch.state == "pending":
        row["since"] = now
    else:
        row["attempt"] += 1
        _forget_launch(row)
        reason = supervisor_records.launch_failure_reason(launch)
        waits, engines = supervisor_records.launch_quota(launch, ())
        if waits:
            releases = supervisor_records.launch_releases(launch, engines, now, _RETRY_MAX_SECONDS)
            row["retry"] = min(releases.values(), default=now + _RETRY_MAX_SECONDS)
        else:
            _failed(row, name, f"担当を起動できない: {reason}", now, notify)


def _key(name: str, row: Mapping[str, Any]) -> str:
    return f"merge-queue-{name.replace('/', '-')}-{row['attempt']}"


def _launch_arguments(
    directory: pathlib.Path,
    key: str,
    repo: pathlib.Path,
    branch: str,
    config: merge_queue_settings.Settings,
    *,
    handoff: str | None,
) -> dict[str, Any]:
    base = directory / key
    prompt = (
        f"{repo / config.guide}に従い、マージキューの変更を{branch}へ取り込む。マージキューが空になったら終える。\n"
        f"統合先のリポジトリ: {repo}\n記録先: {base}（進むたびに`progress.log`へ1行追記する）\n"
        f"引き継ぎ記録先: {base / _HANDOFF}\n"
    )
    # 後任が記録を探して読む前に取り込みを始めないように、内容を起動の本文へ入れる。 pyfltr: allow-comment(判断の理由)
    if handoff and pathlib.Path(handoff).exists():
        prompt += f"前任の引き継ぎ記録（{handoff}）の全文:\n\n{pathlib.Path(handoff).read_text(encoding='utf-8')}"
    arguments = {
        "cwd": str(repo),
        "mode": "delegate",
        "model_type": "chores_fast",
        "claude_quota_override": "検証済みの変更を統合先へ取り込む起動",
        "label": "マージキュー",
        "prompt": prompt,
    }
    return {"record": str(base), "arguments": arguments}


def _forget_launch(row: dict[str, Any]) -> None:
    del row["since"], row["launch"]


def _signature(name: str) -> str:
    return " ".join(lane_merge_queue.waiting_branches(name, publication_scope.merge_target(name)))


def _check_stall(
    row: dict[str, Any], name: str, progress: pathlib.Path, now: float, notify: Callable[[str, str], None]
) -> None:
    updated = max(row["started"], progress.stat().st_mtime if progress.exists() else 0)
    if now - updated < _STALL_SECONDS:
        row.pop("notified", None)
    elif not row.get("notified"):
        row["notified"] = True
        notify(
            f"merge-queue-stall-{int(updated)}",
            f"{name}のマージキューが{int((now - updated) / 60)}分進んでいない（担当 {row['session']}、記録 {progress}）。"
            "担当と検証の状態を確かめ、止まっていれば担当を止める。列は次の点検で新しい担当が続ける。",
        )


def _failed(row: dict[str, Any], name: str, reason: str, now: float, notify: Callable[[str, str], None]) -> None:
    failures = row["failures"] = row.get("failures", 0) + 1
    row["retry"] = now + min(_RETRY_SECONDS * 2 ** min(failures - 1, 10), _RETRY_MAX_SECONDS)
    if failures == _NOTICE_FAILURES:
        text = " ".join(redact_secrets(reason).split())[:400]
        notify(
            f"merge-queue-failure-{int(now)}",
            f"{name}のマージキューが{failures}回続けて進められない。{text}。原因を取り除く。それまでも間隔を空けて試し直す。",
        )
