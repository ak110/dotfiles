from __future__ import annotations

import datetime
import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict

from agent_toolkit._atk import config_settings, outcome
from agent_toolkit._common import file_lock, file_times, process_tree, state_paths
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import exception_excerpt, redact_secrets
from agent_toolkit._common.json_lines import split_lines
from agent_toolkit._common.next_action import for_error
lazy from agent_toolkit._atk import usage_review

_REPO = "github.com/ak110/dotfiles"
_JOURNALS = {
    "process-loop": ["-u", "atk-process-loop.service"],
    "serve": [
        "_SYSTEMD_USER_UNIT=atk-serve.service",
        "+",
        "USER_UNIT=atk-serve.service",
        "+",
        "SYSLOG_IDENTIFIER=atk-serve-setup",
    ],
}
_FILES = ("agents-server.log", "update-dotfiles.log", "sync-report.json", "update-failures.json")
_LEVELS = {"CRITICAL": 2, "FATAL": 2, "ERROR": 3, "WARNING": 4, "WARN": 4}
_JOURNAL_LOG = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+ \S+ (\w+) ")
_LOOP_LOG = re.compile(r"^(ERROR|WARNING) process-loop:")
_EXIT = re.compile(r"異常終了|Main process exited, code=(?:killed|dumped|exited), status=[1-9]|Failed with result '")
_UPDATE_FAILURE = re.compile(r"完了: 更新 \d+ 件 / スキップ \d+ 件 / 失敗 [1-9]\d* 件")
_RESTART = re.compile(r"Scheduled restart job|restart counter|再起動", re.I)
_LOG = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+) (?:run=\S+ )?(\w+) (.*)")
_CREDITS_FAILURE = re.compile(r"cli_session_failure session_id=(\S+) .*message=Gemini API: HTTP 402 ")
_CREDITS_RECOVERED = re.compile(r"agy_credits_recovered session_id=(\S+)")
_REPEATED_WARNINGS = 3
_VARIABLE = re.compile(r"(?<![0-9A-Za-z])(?:[0-9a-f]{8,}(?:-[0-9a-f]{4,})*|\d{8}T\d+|\d+)(?![0-9A-Za-z])")


class _LogPosition(TypedDict, total=False):
    inode: int
    offset: int


class _Cursor(_LogPosition):
    at: float
    failures: NotRequired[int]


type _Kind = Literal["error", "restart", "warning"]


class _Candidate(TypedDict):
    kind: _Kind
    cause: str
    count: int
    first: str
    last: str


class _Result(TypedDict):
    name: str
    repo: str
    status: Literal["ok", "対象外", "失敗"]
    candidates: list[_Candidate]
    error: NotRequired[str]
    failures: NotRequired[int]
    next_action: NotRequired[str]


def _iso(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts).astimezone().isoformat()


def _journal_available(name: str) -> bool:
    if not Path("/run/systemd/system").exists() or not shutil.which("journalctl"):
        return False
    unit = "atk-process-loop.service" if name == "process-loop" else "atk-serve.service"
    return "LoadState=not-found" not in split_lines(_run(["systemctl", "--user", "show", "--property=LoadState", unit]))


def _run(argv: list[str]) -> str:
    return process_tree.run_with_timeout(
        argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=True
    ).stdout


def _reason(error: Exception) -> str:
    return f"{type(error).__name__}: {exception_excerpt(error)}"


def _journal_message(data: dict[str, Any]) -> str:
    raw = data.get("MESSAGE")
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        return bytes(raw).decode("utf-8", errors="replace")
    if raw is None:
        ident = data.get("SYSLOG_IDENTIFIER") or data.get("_COMM")
        return f"{ident}: (MESSAGEなし)" if isinstance(ident, str) and ident else "(MESSAGEなし)"
    return str(raw)


def _events(name: str, argv: list[str], since: float, until: float) -> list[tuple[float, int, str]]:
    if name in _JOURNALS:
        argv = ["journalctl", "--user", *_JOURNALS[name], "--since", f"@{since:.6f}", "--until", f"@{until:.6f}", "-o", "json"]
    else:
        argv = [arg.replace("{since}", _iso(since)).replace("{until}", _iso(until)) for arg in argv]
    events = []
    for line in split_lines(_run(argv)):
        data = json.loads(line)
        if name in _JOURNALS:
            ts = int(data["__REALTIME_TIMESTAMP"]) / 1_000_000
            priority = int(data.get("PRIORITY", 6))
            if name == "process-loop" and data.get("SYSLOG_IDENTIFIER") == "powershell" and priority == 4:
                continue
            message = _journal_message(data)
            if name == "process-loop" and (match := _LOOP_LOG.match(message)):
                priority = min(priority, _LEVELS[match[1]])
            elif name == "serve" and (match := _JOURNAL_LOG.match(message)):
                priority = min(priority, _LEVELS.get(match[1], 6))
            elif name == "serve" and data.get("SYSLOG_IDENTIFIER") == "atk-serve" and data.get("_TRANSPORT") == "stdout":
                priority = 6
        else:
            stamp = datetime.datetime.fromisoformat(data["time"])
            if stamp.tzinfo is None:
                raise ValueError("観測元の時差がない")
            ts = stamp.timestamp()
            priority = int(data["priority"])
            message = data["message"]
        if since < ts <= until:
            events.append((ts, priority, str(message)))
    return events


def _local(path: Path, previous: _Cursor, cursor: _LogPosition) -> list[tuple[float, int, str]]:
    stat = path.stat()
    if path.suffix == ".log":
        events = []
        if previous.get("inode") != stat.st_ino:
            for rotated in reversed(sorted(path.parent.glob(f"{path.name}.[1-3]"))):
                if file_times.maybe_written_after(rotated.stat(), previous["at"]):
                    events.extend(_read_log(rotated, previous, {}))
        events.extend(_read_log(path, previous, cursor))
        return _without_recovered_credits(events)
    return _update_events(path, previous)


def _without_recovered_credits(events: list[tuple[float, int, str]]) -> list[tuple[float, int, str]]:
    """失敗を記録する時点では、ほかの接続で始め直せるかが決まっていない。 pyfltr: allow-comment(判断の理由)"""
    recovered = {match[1] for _, _, text in events if (match := _CREDITS_RECOVERED.search(text))}
    return [event for event in events if not ((match := _CREDITS_FAILURE.search(event[2])) and match[1] in recovered)]


def _read_log(path: Path, previous: _Cursor, cursor: _LogPosition) -> list[tuple[float, int, str]]:
    stat = path.stat()
    events = []
    with path.open("rb") as stream:
        resume = previous.get("inode") == stat.st_ino and stat.st_size >= previous.get("offset", 0)
        if resume:
            stream.seek(previous["offset"])
        while raw := stream.readline():
            if not raw.endswith(b"\n"):
                stream.seek(-len(raw), 1)
                break
            if m := _LOG.match(raw.decode("utf-8", errors="replace")):
                stamp = datetime.datetime.fromisoformat(m[1]).timestamp()
                if resume or stamp > previous["at"]:
                    priority = _LEVELS.get(m[2], 6)
                    if path.name.startswith("update-dotfiles.log") and _UPDATE_FAILURE.fullmatch(m[3]):
                        priority = 3
                    events.append((stamp, priority, m[2] + " " + m[3]))
        cursor.update(inode=stat.st_ino, offset=stream.tell())
    return events


def _update_events(path: Path, previous: _Cursor) -> list[tuple[float, int, str]]:
    stat = path.stat()
    if not file_times.maybe_written_after(stat, previous["at"]):
        return []
    text = path.read_text(encoding="utf-8", errors="replace")
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("更新記録の形式が不正")
    if path.name == "sync-report.json":
        if data.get("exit_code") or data.get("status") == "failed":
            return [(stat.st_mtime, 3, str(data.get("failed_stage") or "update-dotfiles"))]
        return []
    return [(stat.st_mtime, 3, key) for key in data]


def _candidates(events: list[tuple[float, int, str]]) -> list[_Candidate]:
    groups: dict[tuple[_Kind, str], list[float]] = defaultdict(list)
    kind: _Kind
    for stamp, priority, text in events:
        message = " ".join(redact_secrets(text).split())
        if priority <= 3 or _EXIT.search(message):
            kind = "error"
        elif _RESTART.search(message):
            kind = "restart"
        elif priority == 4:
            kind = "warning"
        else:
            continue
        cause = _VARIABLE.sub("#", message)
        groups[kind, cause].append(stamp)
    result: list[_Candidate] = []
    for (kind, cause), stamps in groups.items():
        stamps.sort()
        repeated = kind == "warning" and len(stamps) >= _REPEATED_WARNINGS
        if kind != "error" and not repeated and not any(b - a <= 300 for a, b in zip(stamps, stamps[1:], strict=False)):
            continue
        result.append({"kind": kind, "cause": cause, "count": len(stamps), "first": _iso(stamps[0]), "last": _iso(stamps[-1])})
    return result


def check(root: Path, sources: list[config_settings.OpsSource], now: float) -> list[_Result]:
    path = root / "operations.json"
    saved = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not isinstance(saved, dict) or any(
        not isinstance(row, dict) or not isinstance(row.get("at"), (float, int)) for row in saved.values()
    ):
        raise ValueError("点検記録の形式が不正")
    updated: dict[str, _Cursor] = {}
    results: list[_Result] = []
    tasks: list[tuple[str, str, list[str]]] = [(name, _REPO, []) for name in (*_JOURNALS, *_FILES)]
    tasks.extend((item["name"], item["repo"], item["argv"]) for item in sources)
    for name, repo, argv in tasks:
        key = hashlib.sha256(json.dumps([name, repo, argv]).encode()).hexdigest()
        old: _Cursor = saved.get(key, {"at": now - 86400})
        cursor: _Cursor = {"at": now}
        row: _Result = {"name": name, "repo": repo, "status": "ok", "candidates": []}
        try:
            if name in _JOURNALS and not _journal_available(name) or name in _FILES and not (root / name).exists():
                row["status"] = "対象外"
            else:
                events = _local(root / name, old, cursor) if name in _FILES else _events(name, argv, old["at"], now)
                row["candidates"] = _candidates(events)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
            cursor = {**old, "failures": old.get("failures", 0) + 1}
            row.update(
                status="失敗",
                error=_reason(exc),
                failures=cursor["failures"],
                next_action=for_error(exc, hint="観測元の接続とログの形式も確かめる"),
            )
        results.append(row)
        updated[key] = cursor
    atomic_write(path, json.dumps(updated))
    return results


def _inspect() -> list[_Result]:
    root = state_paths.state_dir()
    root.mkdir(parents=True, exist_ok=True)
    sources = config_settings.parse_ops_sources(config_settings.load_config_strict().get("ops_sources", "[]"))
    with (root / "operations.lock").open("a+b") as handle:
        file_lock.acquire_lock(handle)
        try:
            results = check(root, sources, round(time.time(), 6))
            try:
                issues = usage_review.outstanding()
            except (OSError, ValueError, sqlite3.Error) as error:
                results.append(
                    {"name": "利用枠の配分", "repo": _REPO, "status": "失敗", "candidates": [], "error": _reason(error)}
                )
            else:
                if issues:
                    candidates: list[_Candidate] = [
                        {"kind": "error", "cause": message, "count": 1, "first": _iso(at), "last": _iso(at)}
                        for at, message in issues
                    ]
                    results.insert(0, {"name": "利用枠の配分", "repo": _REPO, "status": "ok", "candidates": candidates})
            return results
        finally:
            file_lock.release_lock(handle)


def dispatch() -> int:
    try:
        rows = _inspect()
    except (OSError, ValueError, TypeError) as exc:
        outcome.report_failure(
            f"ログの点検を実行できません: {_reason(exc)}",
            next_action=for_error(exc, hint="関係する設定は`ops_sources`、状態のファイルは`operations.json`である"),
        )
        return 1
    print(json.dumps(rows, ensure_ascii=False))
    return int(any(row["status"] == "失敗" for row in rows))
