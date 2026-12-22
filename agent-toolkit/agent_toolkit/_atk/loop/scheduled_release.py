from __future__ import annotations

import contextlib
import datetime
import json
import pathlib
import re
from typing import Any

from agent_toolkit._atk import publisher
from agent_toolkit._atk.loop import children, launches, publication_scope, report_history, supervisor_records
from agent_toolkit._atk.wi import process_loop_release
from agent_toolkit._common import display_time, session_registry, task_documents
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._git import command as git

history = report_history.scheduled

_RETRY_SECONDS = 120
_RETRY_MAX_SECONDS = 1800
_FAILURE_LIMIT = 6
"""起動の失敗と、同じ理由・同じ再開位置での担当の終了を続けて数える上限。  pyfltr: allow-comment

間隔は2分から倍に延ばし30分で頭打ちにするため、6回目の失敗は締切から約1時間後、便の時刻のころになる。
"""
_PUBLISHER_LABELS = ("公開", "publication", "release", "リリース", "定時便")
"""役割の記録がない担当を公開の担当と見分ける名前（オーケストレーターの`release-0300`など）。  pyfltr: allow-comment"""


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


def open_records(directory: pathlib.Path) -> list[pathlib.Path]:
    """まだ終わっていない便の記録先。片付けで期限を過ぎても残す。  pyfltr: allow-comment"""
    try:
        rows = _read(directory / "scheduled-releases.json")
    except OSError, ValueError:
        return list(directory.glob("release-*"))
    return [path for stamp, row in rows.items() if not row.get("done") for path in directory.glob(f"release-{stamp}-*")]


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
        elif any(term in str(row.get("label")) for term in _PUBLISHER_LABELS):
            return True
    return False


def _published(repo: pathlib.Path, slot: str) -> str | None:
    """その便のrelease branchがmasterへ取り込まれていれば、マージのOIDを返す。  pyfltr: allow-comment"""
    branch = f"release/{slot[:10]}-{slot[11:13]}"
    log = git.run(
        ["log", "--first-parent", "--merges", "-50", "--format=%H %s", "origin/master"],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if log.returncode:
        raise ValueError("masterの履歴を確認できない")
    for line in log.stdout.splitlines():
        head, _, subject = line.partition(" ")
        if re.search(rf"{re.escape(branch)}(?![\w-])", subject):
            return head
    return None


def _idle(row: dict[str, Any]) -> bool:
    """担当が一度も始まっていないか、起動の再試行を止めた便。  pyfltr: allow-comment"""
    return bool(row.get("stopped")) or not any(name in row for name in ("session", "since", "previous"))


def active(directory: pathlib.Path) -> list[str]:
    """担当が進めている途中の便。修正の取り込みを待つ便は、担当がいないため含めない。  pyfltr: allow-comment"""
    return [
        str(row["slot"])
        for row in _read(directory / "scheduled-releases.json").values()
        if not row.get("done") and not _idle(row) and ("session" in row or "wait_for" not in row)
    ]


def advance(
    directory: pathlib.Path, ops: supervisor_records.Operations, supervisor_id: str, now: float, *, draining: bool = False
) -> None:
    """便を1つ進める。`draining`（終了待ち）の間は、担当が始まった便の続きだけを進める。  pyfltr: allow-comment"""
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
    if key not in rows and not draining:
        rows[key] = {"slot": _iso(slot), "cutoff": _iso(cutoff), "status": "未処理", "attempt": 0}
        rows = {k: v for k, v in rows.items() if not v.get("done") or k in list(rows)[-10:]}
        atomic_write(path, json.dumps(rows, ensure_ascii=False))
    for stamp, row in rows.items():
        # 次の便は、より新しい候補を載せるので、担当が一度も始まらなかった古い便は起動し直さない。  # pyfltr: allow-comment
        # 起動が未確定の便と、担当が途中で止まった便（公開後の検収を含む）は続ける。  # pyfltr: allow-comment
        if int(stamp) < int(cutoff) and not row.get("done") and _idle(row):
            _launch_ended(directory, supervisor_id, f"release-{stamp}-{row['attempt']}")
            row["done"] = True
            row["status"] = f"見送り（次の{_iso(slot)}便が新しい候補を扱う）。直前の状態: {row['status']}"
            atomic_write(path, json.dumps(rows, ensure_ascii=False))
    for stamp, row in sorted(rows.items(), key=lambda entry: entry[1].get("retry", 0)):
        if row.get("done") or row.get("stopped") or now < row.get("retry", 0) or (draining and _idle(row)):
            continue
        row["retry"] = now + 60
        try:
            _advance_one(directory, repo, ops, supervisor_id, stamp, row, now)
        except (KeyError, TypeError, ValueError, OSError, RuntimeError) as error:
            row["status"] = f"未処理（{type(error).__name__}: {_brief(str(error))}、担当の記録を確認）"
        atomic_write(path, json.dumps(rows, ensure_ascii=False))
        return


def _brief(text: str) -> str:
    """状態の1行に収める。応答の末尾に実際の例外が出るため、長い時は両端を残す。  pyfltr: allow-comment"""
    line = " ".join(redact_secrets(text).split())
    return line if len(line) <= 400 else f"{line[:100]} … {line[-300:]}"


def _launch_ended(directory: pathlib.Path, supervisor_id: str, key: str) -> None:
    """担当が始まらなかった試行の、空の記録先と起動の依頼を残さない。  pyfltr: allow-comment"""
    (directory / "launch" / f"start-{launches.request_id(supervisor_id, key)}.json").unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        (directory / key).rmdir()


def _backoff(failures: int) -> int:
    return min(_RETRY_SECONDS * 2 ** (failures - 1), _RETRY_MAX_SECONDS)


def _launch_failed(row: dict[str, Any], launch: supervisor_records.Launch, now: float) -> None:
    reason = supervisor_records.launch_failure_reason(launch)
    detail = _brief(launch.detail)
    row["failure"] = f"{reason}: {detail}" if detail and detail != reason else reason
    waits, engines = supervisor_records.launch_quota(launch, ())
    if waits:
        releases = supervisor_records.launch_releases(launch, engines, now, _RETRY_MAX_SECONDS)
        row["retry"] = min(releases.values(), default=now + _RETRY_MAX_SECONDS)
        row["status"] = f"未処理（利用枠の解除待ち、{_iso(row['retry'])}に起動し直す。理由: {row['failure']}）"
        return
    failures = row["failures"] = row.get("failures", 0) + 1
    if failures >= _FAILURE_LIMIT:
        row["stopped"] = True
        row["status"] = (
            f"未処理（起動に{failures}回失敗したため再試行を止めた。理由: {row['failure']}。"
            "次の便まで待てなければrelease-dotfilesの手順で公開担当を起動する）"
        )
        return
    row["retry"] = now + _backoff(failures)
    row["status"] = f"未処理（起動に{failures}回失敗、{_iso(row['retry'])}に起動し直す。理由: {row['failure']}）"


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
        _finish(repo, base, row, status, now)
        return
    if wait_for := row.get("wait_for"):
        if not _ancestor(repo, wait_for, "origin/develop"):
            return
        row.pop("wait_for")
    # 自分の担当が途中で止まった便は、公開後の検収が残りうるので、公開済みでも担当に続きを任せる。  # pyfltr: allow-comment
    if "previous" not in row and (head := _published(repo, row["slot"])):
        _launch_ended(directory, supervisor_id, key)
        row["done"] = True
        row["status"] = f"公開済み {head}（別の担当が公開した）"
        return
    if "since" not in row and _busy(supervisor_id, repo):
        row["status"] = "未処理（公開担当の終了待ち）"
        return
    base.mkdir(exist_ok=True)
    guide = repo / ".claude/skills/release-dotfiles/scheduled.md"
    task = f"定時便。開始時に{guide}に従う。締切 {row['cutoff']}。記録先 {base}"
    task += (
        "。developへの取り込みの許可: 取り込みの直前に取得したorigin/developと、"
        "同書「developへの取り込みの許可」の照合を通った統合先HEAD（完全OIDを--accepted-headへ渡す）。範囲外なら止めて返す"
    )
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
            "claude_quota_override": "統合済みの変更を定時便で公開する起動",
            "label": f"定時公開-{row['slot'][:10]}-{row['slot'][11:13]}",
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
        row.pop("failure", None)
    elif launch.state == "failed" or now - row["since"] >= supervisor_records.LAUNCH_TIMEOUT_SECONDS:
        _launch_ended(directory, supervisor_id, key)
        row["attempt"] += 1
        row.pop("since")
        _launch_failed(row, launch, now)
    else:
        row["status"] = f"未処理（起動 {launch.state}）"


def _finish(repo: pathlib.Path, base: pathlib.Path, row: dict[str, Any], status: str | None, now: float) -> None:
    row.pop("session")
    ended_before = row.get("ended")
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
    detail = f"{row['resume']}、候補 {saved.get('candidate')}、CI {saved.get('ci_run')}"
    # 同じ所で止まり続ける担当は、起動の失敗と同じ間隔と上限で止める。進んだ担当は数え直す。  # pyfltr: allow-comment
    row["ended"] = [row["resume"], row.get("wait_for")]
    failures = row["failures"] = row.get("failures", 0) + 1 if row["ended"] == ended_before else 1
    if failures >= _FAILURE_LIMIT:
        row["stopped"] = True
        row["status"] = (
            f"未処理（公開担当が同じ理由で{failures}回終わったため再試行を止めた。理由: {detail}。"
            "理由を解消し、次の便まで待てなければrelease-dotfilesの手順で公開担当を起動する）"
        )
        return
    row["retry"] = now + _backoff(failures)
    row["status"] = f"未処理（{detail}）"
