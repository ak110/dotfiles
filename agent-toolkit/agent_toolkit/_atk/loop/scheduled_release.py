from __future__ import annotations

import contextlib
import datetime
import json
import pathlib
import re
import subprocess
from typing import Any

from agent_toolkit._atk import publisher
from agent_toolkit._atk.loop import children, launches, publication_workers, report_history, supervisor_records
from agent_toolkit._atk.loop_state import publication_scope
from agent_toolkit._atk.wi import process_loop_release
from agent_toolkit._common import display_time
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._git import command as git

history = report_history.scheduled

_RETRY_SECONDS = 120
_RETRY_MAX_SECONDS = 1800
_FAILURE_LIMIT = 6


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
    try:
        rows = _read(directory / "scheduled-releases.json")
    except OSError, ValueError:
        return list(directory.glob("release-*"))
    return [path for stamp, row in rows.items() if not row.get("done") for path in directory.glob(f"release-{stamp}-*")]


def _ancestor(repo: pathlib.Path, commit: str, head: str) -> bool:
    if not re.fullmatch("[0-9a-f]{40}", commit):
        raise ValueError("完全なコミットIDが必要")
    result = git.run(["merge-base", "--is-ancestor", commit, head], cwd=repo, capture_output=True, timeout=10)
    if result.returncode not in (0, 1):
        raise ValueError("コミットの包含を確認できない")
    return result.returncode == 0


def verdict(repo: pathlib.Path, target: str, cutoff: str, evidence: dict[str, Any], result: dict[str, Any]) -> str | None:
    if evidence.get("cutoff") != cutoff:
        return None
    if evidence.get("exit") == 1 and "candidate" in evidence and evidence["candidate"] is None and evidence.get("reason"):
        return f"候補なし（{evidence['reason']}）"
    released = f"origin/{target}"
    candidate = evidence.get("candidate")
    ci = evidence.get("ci_run")
    if evidence.get("exit") != 0 or not candidate or not ci:
        return None
    if result.get("candidate") != candidate:
        return None
    detail = f"候補 {candidate}、CI {ci}"
    if (
        result.get("outcome") == "released"
        and _ancestor(repo, result["head"], released)
        and _ancestor(repo, candidate, result["head"])
    ):
        return f"公開済み {result['head']}。{detail}"
    if result.get("outcome") == "ci_failed" and isinstance(failed_ci := result.get("ci_run"), str) and failed_ci.strip():
        return f"CI失敗で候補除外（失敗CI {failed_ci.strip()}）。{detail}"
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
                    and _ancestor(repo, result["head"], released)
                    and not _ancestor(repo, result["cause"], result["head"])
                ):
                    return None
                detail += f"。手前の候補 {safe}、CI {result['safe_ci_run']}、公開済み {result['head']}"
            elif result.get("safe_candidate") or result.get("safe_ci_run"):
                return None
            return f"既知の退行 {result['wi']}（原因 {result['cause']}、修正 {fix or result['unfixed']}）。{detail}"
    return None


def confirmed_evidence(receipt: pathlib.Path, cutoff: datetime.datetime) -> dict[str, Any] | None:
    base = receipt.parent
    stamp = str(int(cutoff.timestamp()))
    row = _read(base.parent / "scheduled-releases.json").get(stamp, {})
    if base.name != f"release-{stamp}-{row.get('attempt')}":
        raise ValueError("定時便の試行が交代した。公開せず終了する")
    if row.get("done"):
        raise ValueError("定時便は終わっている。公開せず終了する")
    return row.get("evidence")


def _busy(supervisor_id: str, repo: pathlib.Path, key: str) -> list[str]:
    """起動の受付と保存の間で常駐が止まると、始まった自分の担当を記録していない。
    それをほかの公開担当と数えると、終わるまで引き取れない。 pyfltr: allow-comment(判断の理由)
    """
    response = children.atk(["agents", "list", "--json"], session_id=supervisor_id, timeout=15)
    if response.returncode:
        raise ValueError("公開担当を照会できない")
    own = launches.session_id(supervisor_id, key)
    rows = [row for row in children.json_output(response)["sessions"] if row.get("session_id") != own]
    return [item.name for item in publication_workers.covering(publication_workers.running(rows), repo)]


def _published(repo: pathlib.Path, release: process_loop_release.Settings, slot: str) -> str | None:
    branch = datetime.datetime.fromisoformat(slot).strftime(release.branch)
    log = git.run(
        ["log", "--first-parent", "--merges", "-50", "--format=%H %s", f"origin/{release.target}"],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if log.returncode:
        raise ValueError(f"{release.target}の履歴を確認できない")
    for line in log.stdout.splitlines():
        head, _, subject = line.partition(" ")
        if re.search(rf"{re.escape(branch)}(?![\w-])", subject, re.ASCII):
            return head
    return None


def _idle(row: dict[str, Any]) -> bool:
    return bool(row.get("stopped")) or not any(name in row for name in ("session", "since", "previous"))


def active(directory: pathlib.Path) -> list[str]:
    return [
        str(row["slot"])
        for row in _read(directory / "scheduled-releases.json").values()
        if not row.get("done") and not _idle(row) and ("session" in row or "wait_for" not in row)
    ]


type ReleasePlan = tuple[str, pathlib.Path, process_loop_release.Settings]


def _plans() -> list[ReleasePlan]:
    plans = []
    failure: OSError | ValueError | None = None
    for name, item in publication_scope.repositories().items():
        repo = pathlib.Path(item["path"])
        try:
            if release := process_loop_release.settings(repo):
                plans.append((name, repo, release))
        except (OSError, ValueError) as error:
            failure = failure or error
    if not plans and failure is not None:
        raise failure
    return plans


def _automatic(plans: list[ReleasePlan]) -> ReleasePlan | None:
    return next((plan for plan in plans if publisher.get_publisher(plan[0]) == publisher.here()), None)


def cutoff_repositories(plans: list[ReleasePlan]) -> tuple[list[str], list[str]]:
    found = _automatic(plans)
    auto = [found[0]] if found else []
    manual = [name for name in sorted(publication_scope.repositories()) if name not in auto]
    return auto, [name for name in manual if publication_scope.responsible(name)]


def last_cutoff(now: float) -> tuple[float, float, list[ReleasePlan]] | None:
    """便を自分で判断するリポジトリの分も含めて起こすため、公開担当が別の場所の設定も使う。
    pyfltr: allow-comment(判断の理由)
    """
    try:
        plans = _plans()
    except OSError, ValueError, RuntimeError:
        return None
    if not plans:
        return None
    cutoff, slot = max(release.last_cutoff(now) for _, _, release in plans)
    return cutoff, slot, plans


def advance(
    directory: pathlib.Path, ops: supervisor_records.Operations, supervisor_id: str, now: float, *, draining: bool = False
) -> None:
    if (found := _automatic(_plans())) is None:
        return
    name, repo, release = found
    path = directory / "scheduled-releases.json"
    rows = _read(path)
    cutoff, slot = release.last_cutoff(now)
    key = str(int(cutoff))
    if key not in rows and not draining:
        rows[key] = {"repository": name, "slot": _iso(slot), "cutoff": _iso(cutoff), "status": "未処理", "attempt": 0}
        rows = {k: v for k, v in rows.items() if not v.get("done") or k in list(rows)[-10:]}
        atomic_write(path, json.dumps(rows, ensure_ascii=False))
    owned = {stamp: row for stamp, row in rows.items() if row.get("repository", name) == name}
    for stamp, row in owned.items():
        if int(stamp) < int(cutoff) and not row.get("done") and _idle(row):
            _launch_ended(directory, supervisor_id, f"release-{stamp}-{row['attempt']}")
            row["done"] = True
            row["status"] = (
                f"見送り（次の{display_time.format_display_time(slot)}便が新しい候補を扱う）。直前の状態: {row['status']}"
            )
            atomic_write(path, json.dumps(rows, ensure_ascii=False))
    for stamp, row in sorted(owned.items(), key=lambda entry: entry[1].get("retry", 0)):
        if row.get("done") or row.get("stopped") or now < row.get("retry", 0) or (draining and _idle(row)):
            continue
        row["retry"] = now + 60
        try:
            _advance_one(directory, repo, release, ops, supervisor_id, stamp, row, now)
        except (KeyError, TypeError, ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
            row["status"] = f"未処理（{type(error).__name__}: {_brief(str(error))}、担当の記録を確認）"
        atomic_write(path, json.dumps(rows, ensure_ascii=False))
        return


def _brief(text: str) -> str:
    line = " ".join(redact_secrets(text).split())
    return line if len(line) <= 400 else f"{line[:100]} … {line[-300:]}"


def _launch_ended(directory: pathlib.Path, supervisor_id: str, key: str) -> None:
    (directory / "launch" / f"start-{launches.request_id(supervisor_id, key)}.json").unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        (directory / key).rmdir()


def _backoff(failures: int) -> int:
    return min(_RETRY_SECONDS * 2 ** (failures - 1), _RETRY_MAX_SECONDS)


def _launch_failed(row: dict[str, Any], guide: str, launch: supervisor_records.Launch, now: float) -> None:
    reason = supervisor_records.launch_failure_reason(launch)
    detail = _brief(launch.detail)
    row["failure"] = f"{reason}: {detail}" if detail and detail != reason else reason
    waits, engines = supervisor_records.launch_quota(launch, ())
    if waits:
        releases = supervisor_records.launch_releases(launch, engines, now, _RETRY_MAX_SECONDS)
        row["retry"] = min(releases.values(), default=now + _RETRY_MAX_SECONDS)
        row["status"] = (
            f"未処理（利用枠の解除待ち、{display_time.format_display_time(row['retry'])}に起動し直す。理由: {row['failure']}）"
        )
        return
    failures = row["failures"] = row.get("failures", 0) + 1
    if failures >= _FAILURE_LIMIT:
        row["stopped"] = True
        row["status"] = (
            f"未処理（起動に{failures}回失敗したため再試行を止めた。理由: {row['failure']}。"
            f"次の便まで待てなければ「{guide}」の手順で公開担当を起動する）"
        )
        return
    row["retry"] = now + _backoff(failures)
    row["status"] = (
        f"未処理（起動に{failures}回失敗、{display_time.format_display_time(row['retry'])}に起動し直す。理由: {row['failure']}）"
    )


def _advance_one(
    directory: pathlib.Path,
    repo: pathlib.Path,
    release: process_loop_release.Settings,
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
            if status not in supervisor_records.ACTIVE_STATUSES:
                row["status"] = "未処理（担当の稼働を照会できない）"
            return
        _finish(repo, base, release, row, status, now)
        return
    if wait_for := row.get("wait_for"):
        if not _ancestor(repo, wait_for, f"origin/{release.source}"):
            return
        row.pop("wait_for")
    if "previous" not in row and (head := _published(repo, release, row["slot"])):
        _launch_ended(directory, supervisor_id, key)
        row["done"] = True
        row["status"] = f"公開済み {head}（別の担当が公開した）"
        return
    if "since" not in row and (names := _busy(supervisor_id, repo, key)):
        row["status"] = f"未処理（公開担当の終了待ち: {'、'.join(names)}）"
        return
    base.mkdir(exist_ok=True)
    guide = repo / release.guide
    task = f"定時便。開始時に{guide}に従う。締切 {row['cutoff']}。記録先 {base}"
    task += f"。同書が定める条件の範囲で、{release.source}への取り込みとプッシュを許可する。範囲外なら止めて返す"
    if source := row.get("source"):
        task += f"。候補の確定済みの根拠 {source} を引き継ぐ。今回も同書の手順で試行を確認する"
    if previous := row.get("previous"):
        task += f"。前回の記録先 {previous}。{row['resume']}。前回の引き継ぎと公開状態を照合し、済んだ工程を繰り返さない"
    row.setdefault("since", now)
    launch = ops.start(
        key,
        {
            "cwd": str(repo),
            "role": "publication",
            "claude_quota_override": "取り込み済みの変更を定時便で公開する起動",
            "label": f"定時公開-{row['slot'][:10]}-{row['slot'][11:13]}",
            "params": {
                "bump種別": "手順書で決めた候補から判定",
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
    elif launch.state == "full":
        # 次の点検で同じ要求を頼み直す。それまでにほかの公開担当が始まりうるので、稼働から確かめ直す。
        # pyfltr: allow-comment(判断の理由)
        row.pop("since")
        row["status"] = "未処理（公開担当の起動待ち。空きができしだい始まる）"
    elif launch.state == "pending":
        # 受け付けた起動は後で始まるので、待った時間では失敗にしない。 pyfltr: allow-comment(判断の理由)
        row["since"] = now
        row["status"] = "未処理（公開担当の起動待ち）"
    else:
        _launch_ended(directory, supervisor_id, key)
        row["attempt"] += 1
        row.pop("since")
        _launch_failed(row, release.guide, launch, now)


def _finish(
    repo: pathlib.Path,
    base: pathlib.Path,
    release: process_loop_release.Settings,
    row: dict[str, Any],
    status: str | None,
    now: float,
) -> None:
    row.pop("session")
    ended_before = row.get("ended")
    row["attempt"] += 1
    row["previous"] = str(base)
    row["done"] = False
    row.setdefault("resume", f"{status}、再開: 候補と公開状況の照合")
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
        if decision := verdict(repo, release.target, row["cutoff"], evidence, _read(base / "result.json")):
            row["done"] = True
            row["status"] = decision
            return
    except KeyError, TypeError, ValueError, OSError, RuntimeError, subprocess.SubprocessError:
        if not row["resume"].startswith("候補または結果の記録不備"):
            row["resume"] = f"候補または結果の記録不備を確認。{row['resume']}"
    saved = row.get("evidence", {})
    detail = row["resume"]
    if saved:
        detail += f"、候補 {saved['candidate']}、CI {saved['ci_run']}"
    row["ended"] = [row["resume"], row.get("wait_for")]
    failures = row["failures"] = row.get("failures", 0) + 1 if row["ended"] == ended_before else 1
    if failures >= _FAILURE_LIMIT:
        row["stopped"] = True
        row["status"] = (
            f"未処理（公開担当が同じ理由で{failures}回終わったため再試行を止めた。理由: {detail}。"
            f"理由を解消し、次の便まで待てなければ「{release.guide}」の手順で公開担当を起動する）"
        )
        return
    row["retry"] = now + _backoff(failures)
    row["status"] = f"未処理（{detail}）"
