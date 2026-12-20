from __future__ import annotations

import datetime
import json
import pathlib
import re
from typing import Any

from agent_toolkit._atk import publisher
from agent_toolkit._atk.loop import children, publication_scope, report_history, supervisor_records
from agent_toolkit._atk.wi import process_loop_release
from agent_toolkit._common import display_time, session_registry, task_documents
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._git import command as git

history = report_history.scheduled


def _iso(stamp: float) -> str:
    moment = datetime.datetime.fromtimestamp(stamp, datetime.UTC).astimezone()
    return display_time.format_display_time_with_offset(moment).replace(" ", "T")


def _read(path: pathlib.Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path}の形式が違う")
    return value


def _ancestor(repo: pathlib.Path, commit: str, head: str) -> bool:
    if not re.fullmatch("[0-9a-f]{40}", commit):
        raise ValueError("完全なcommit IDが必要")
    result = git.run(["merge-base", "--is-ancestor", commit, head], cwd=repo, capture_output=True, timeout=10)
    if result.returncode not in (0, 1):
        raise ValueError("commitの包含を確認できない")
    return result.returncode == 0


def verdict(repo: pathlib.Path, cutoff: str, evidence: dict[str, Any], result: dict[str, Any]) -> str | None:
    if evidence.get("cutoff") != cutoff:
        return None
    if evidence.get("exit") == 1 and "candidate" in evidence and evidence["candidate"] is None and evidence.get("reason"):
        return f"候補なし（{evidence['reason']}）"
    candidate = evidence.get("candidate")
    ci = evidence.get("ci_run")
    if evidence.get("exit") != 0 or not candidate or not ci:
        return None
    if result.get("candidate") != candidate:
        return None
    detail = f"候補 {candidate}、CI {ci}"
    if (
        result.get("outcome") == "released"
        and _ancestor(repo, result["head"], "origin/master")
        and _ancestor(repo, candidate, result["head"])
    ):
        return f"公開済み {result['head']}。{detail}"
    if result.get("outcome") == "regression" and result.get("wi") and _ancestor(repo, result["cause"], candidate):
        fix = result.get("fix")
        if (fix and not _ancestor(repo, fix, candidate)) or (fix is None and result.get("unfixed")):
            if result.get("head") is not None:
                safe = result["safe_candidate"]
                if not (
                    result.get("safe_ci_run")
                    and _ancestor(repo, safe, candidate)
                    and not _ancestor(repo, result["cause"], safe)
                    and _ancestor(repo, safe, result["head"])
                    and _ancestor(repo, result["head"], "origin/master")
                    and not _ancestor(repo, result["cause"], result["head"])
                ):
                    return None
                detail += f"。手前の候補 {safe}、CI {result['safe_ci_run']}、公開済み {result['head']}"
            elif result.get("safe_candidate") or result.get("safe_ci_run"):
                return None
            return f"既知の退行 {result['wi']}（原因 {result['cause']}、修正 {fix or result['unfixed']}）。{detail}"
    return None


def _busy(supervisor_id: str, repo: pathlib.Path) -> bool:
    response = children.atk(["agents", "list", "--json"], session_id=supervisor_id, timeout=15)
    if response.returncode:
        raise ValueError("公開担当を照会できない")
    for row in children.json_output(response)["sessions"]:
        if row.get("status") not in {"pending", "starting", "running"}:
            continue
        info = session_registry.resolve(row["session_id"]).resume_info
        if info and info.launch_info.task_role:
            role = pathlib.Path(info.launch_info.task_role).name.removesuffix(task_documents.TASK_DOCUMENT_SUFFIX)
            if role == "publication" and (not info.cwd or pathlib.Path(info.cwd).resolve() == repo.resolve()):
                return True
        elif any(term in str(row.get("label")) for term in ("公開", "publication")):
            return True
    return False


def advance(directory: pathlib.Path, ops: supervisor_records.Operations, supervisor_id: str, now: float) -> None:
    for name, item in publication_scope.repositories().items():
        repo = pathlib.Path(item["path"])
        marker = repo / ".claude/skills/release-dotfiles/scheduled.md"
        if marker.is_file() and publisher.get_publisher(name) == publisher.here():
            break
    else:
        return
    path = directory / "scheduled-releases.json"
    rows = _read(path)
    cutoff, slot = process_loop_release.release_cutoff(now)
    key = str(int(cutoff))
    if key not in rows:
        rows[key] = {"slot": _iso(slot), "cutoff": _iso(cutoff), "status": "未処理", "attempt": 0}
        rows = {k: v for k, v in rows.items() if not v.get("done") or k in list(rows)[-10:]}
        atomic_write(path, json.dumps(rows, ensure_ascii=False))
    for stamp, row in sorted(rows.items(), key=lambda entry: entry[1].get("retry", 0)):
        if row.get("done") or now < row.get("retry", 0):
            continue
        try:
            _advance_one(directory, repo, ops, supervisor_id, stamp, row, now)
        except (KeyError, TypeError, ValueError, OSError, RuntimeError) as error:
            row["status"] = f"未処理（{type(error).__name__}、担当の記録を確認）"
        row["retry"] = now + 60
        atomic_write(path, json.dumps(rows, ensure_ascii=False))
        return


def _advance_one(
    directory: pathlib.Path,
    repo: pathlib.Path,
    ops: supervisor_records.Operations,
    supervisor_id: str,
    stamp: str,
    row: dict[str, Any],
    now: float,
) -> None:
    key = f"release-{stamp}-{row['attempt']}"
    base = directory / key
    if session := row.get("session"):
        status = ops.info(session).status
        if status not in {None, "failed", "completed", "interrupted"}:
            if status not in {"pending", "starting", "running"}:
                row["status"] = "未処理（担当の稼働を照会できない）"
            return
        _finish(repo, base, row, status)
        return
    if wait_for := row.get("wait_for"):
        if not _ancestor(repo, wait_for, "origin/develop"):
            return
        row.pop("wait_for")
    if "since" not in row and _busy(supervisor_id, repo):
        row["status"] = "未処理（公開担当の終了待ち）"
        return
    base.mkdir(exist_ok=True)
    guide = repo / ".claude/skills/release-dotfiles/scheduled.md"
    task = f"定時便。開始時に{guide}に従う。締切 {row['cutoff']}。記録先 {base}"
    if source := row.get("source"):
        task += f"。工程1の確定済みの根拠 {source} を引き継ぐ。今回もcandidate --receiptで試行を確認する"
    if previous := row.get("previous"):
        task += f"。前回の記録先 {previous}。{row['resume']}。前回の引き継ぎと公開状態を照合し、済んだ工程を繰り返さない"
    row.setdefault("since", now)
    launch = ops.start(
        key,
        {
            "cwd": str(repo),
            "mode": "task",
            "subagent_md_path": "publication",
            "whole_contract_path": str(directory / "contract.md"),
            "label": f"定時公開 {row['slot']}",
            "extra_params": {
                "bump種別": "工程1の候補から判定",
                "引き継ぎ記録先": str(base / "handoff.md"),
                "プロジェクト固有の公開後の操作": task,
            },
        },
    )
    if launch.session_id:
        row["session"] = launch.session_id
        row["status"] = "公開担当が判定中"
        row.pop("since")
    else:
        if launch.state == "failed" or now - row["since"] >= supervisor_records.LAUNCH_TIMEOUT_SECONDS:
            row["attempt"] += 1
            row.pop("since")
        row["status"] = f"未処理（起動 {launch.state}）"


def _finish(repo: pathlib.Path, base: pathlib.Path, row: dict[str, Any], status: str | None) -> None:
    row.pop("session")
    row["attempt"] += 1
    row["previous"] = str(base)
    row["done"] = False
    row.setdefault("resume", f"{status}、再開: 工程1と公開状況の照合")
    try:
        progress = _read(base / "progress.json")
        if progress.get("step"):
            row["resume"] = f"{progress.get('reason', status)}、再開: {progress['step']}"
            if wait_for := progress.get("wait_for"):
                if isinstance(wait_for, str) and re.fullmatch("[0-9a-f]{40}", wait_for):
                    row["wait_for"] = wait_for
                else:
                    row["resume"] += "（修正のOIDを再確認）"
    except ValueError, OSError:
        row["resume"] = "中断理由の記録不備、再開: 前回の公開状況の照合"
    try:
        if "evidence" not in row:
            receipt = base / "candidate.json"
            evidence = _read(receipt)
            if (
                evidence.get("cutoff") == row["cutoff"]
                and evidence.get("exit") == 0
                and re.fullmatch("[0-9a-f]{40}", evidence.get("candidate") or "")
                and evidence.get("ci_run")
            ):
                row["evidence"] = evidence
                row["source"] = str(receipt)
        else:
            evidence = row["evidence"]
        if decision := verdict(repo, row["cutoff"], evidence, _read(base / "result.json")):
            row["done"] = True
            row["status"] = decision
            return
    except KeyError, TypeError, ValueError, OSError, RuntimeError:
        if not row["resume"].startswith("候補または結果の記録不備"):
            row["resume"] = f"候補または結果の記録不備を確認。{row['resume']}"
    saved = row.get("evidence", {})
    row["status"] = f"未処理（{row['resume']}、候補 {saved.get('candidate')}、CI {saved.get('ci_run')}）"
