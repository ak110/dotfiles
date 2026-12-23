"""マージキューに変更がある間、列の担当を1人だけ動かす。  pyfltr: allow-comment

公開担当の場所だけが起こす。担当が何をするかは、リポジトリの設定が指す手順書にある。
担当は進むたびに記録先の`progress.log`へ追記し、ここではその更新時刻だけで止まりを見つける。
設計の経緯は`docs/development/design-release.md`「マージキュー」にある。
"""

from __future__ import annotations

import json
import pathlib
import subprocess
from collections.abc import Callable
from typing import Any

from agent_toolkit._atk import merge_queue, publisher
from agent_toolkit._atk.loop import publication_scope, supervisor_records
from agent_toolkit._atk.wi import branches
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import redact_secrets

_STALL_SECONDS = 30 * 60
_RETRY_SECONDS = 120
_RETRY_MAX_SECONDS = 1800
_NOTICE_FAILURES = 3
_FILE = "merge-queue.json"


def read(directory: pathlib.Path) -> dict[str, dict[str, Any]]:
    path = directory / _FILE
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def active(directory: pathlib.Path) -> list[str]:
    """担当が動いているリポジトリ。  pyfltr: allow-comment"""
    return [name for name, row in read(directory).items() if row.get("session")]


def advance(
    directory: pathlib.Path,
    ops: supervisor_records.Operations,
    now: float,
    notify: Callable[[str, str], None],
    *,
    draining: bool = False,
) -> None:
    """列を持つリポジトリごとに、担当の起動・終わり・止まりを1つ進める。  pyfltr: allow-comment

    `draining`（終了待ち）の間は、動いている担当の終わりだけを見る。
    """
    rows = read(directory)
    for name, item in publication_scope.repositories().items():
        if publisher.get_publisher(name) != publisher.here():
            continue
        row = rows.setdefault(name, {"attempt": 0})
        before = json.dumps(row)
        try:
            _advance_one(directory, ops, pathlib.Path(item["path"]), name, row, now, notify, draining=draining)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            _failed(row, name, f"列を確かめられない: {error}", now, notify)
        if json.dumps(row) != before:
            atomic_write(directory / _FILE, json.dumps(rows, ensure_ascii=False))


def _advance_one(
    directory: pathlib.Path,
    ops: supervisor_records.Operations,
    repo: pathlib.Path,
    name: str,
    row: dict[str, Any],
    now: float,
    notify: Callable[[str, str], None],
    *,
    draining: bool,
) -> None:
    base = pathlib.Path(row["record"]) if "record" in row else None
    if session := row.get("session"):
        status = ops.info(session).status
        if status in supervisor_records.ACTIVE_STATUSES:
            assert base is not None
            _check_stall(row, name, base / "progress.log", now, notify)
            return
        if status not in {None, "failed", "completed", "interrupted"}:
            return
        del row["session"]
        row["attempt"] += 1
        # 列に残りがあれば次の点検で起こす。何も進めずに終わり続ける担当は、間隔を空けて知らせる。  # pyfltr: allow-comment
        if row.pop("queue", None) == _signature(name):
            _failed(row, name, f"担当が列を進めずに終わった（{status}）。記録 {base}", now, notify)
        else:
            row.pop("failures", None)
            row.pop("retry", None)
    if draining or now < row.get("retry", 0):
        return
    signature = _signature(name)
    if not signature and "since" not in row:
        row.pop("failures", None)
        return
    branch = _base_branch(name)
    if branch is None or (config := merge_queue.settings(repo, f"origin/{branch}")) is None:
        return
    key = f"merge-queue-{name.replace('/', '-')}-{row['attempt']}"
    base = directory / key
    base.mkdir(exist_ok=True)
    row.setdefault("since", now)
    launch = ops.start(
        key,
        {
            "cwd": str(repo),
            "mode": "delegate",
            "model_type": "chores_fast",
            "whole_contract_path": str(directory / "contract.md"),
            "claude_quota_override": "検証済みの変更を統合先へ入れる起動",
            "label": "マージキュー",
            "prompt": (
                f"{repo / config.guide}に従い、列にある変更を{branch}へ入れる。列が空になったら終える。\n"
                f"統合先のリポジトリ: {repo}\n記録先: {base}（進むたびに`progress.log`へ1行追記する）\n"
            ),
        },
    )
    if launch.session_id:
        row.update(session=launch.session_id, record=str(base), queue=signature, started=now)
        row.pop("since")
        row.pop("notified", None)
    elif launch.state == "pending":
        row["since"] = now
    elif launch.state == "failed" or now - row["since"] >= supervisor_records.LAUNCH_TIMEOUT_SECONDS:
        row["attempt"] += 1
        row.pop("since")
        reason = supervisor_records.launch_failure_reason(launch)
        waits, engines = supervisor_records.launch_quota(launch, ())
        if waits:
            releases = supervisor_records.launch_releases(launch, engines, now, _RETRY_MAX_SECONDS)
            row["retry"] = min(releases.values(), default=now + _RETRY_MAX_SECONDS)
        else:
            _failed(row, name, f"担当を起動できない: {reason}", now, notify)


def _base_branch(name: str) -> str | None:
    settings = branches.registry().get(name)
    return settings.default_branch if settings is not None else None


def _signature(name: str) -> str:
    """列にある枝。空なら担当は要らない。通信はしない。  pyfltr: allow-comment"""
    branch = _base_branch(name)
    return "" if branch is None else " ".join(merge_queue.waiting_branches(name, branch))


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
