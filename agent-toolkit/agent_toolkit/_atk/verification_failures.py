"""検証の出力から、失敗した試験と、止める直前に実行中だった試験を取り出す。  pyfltr: allow-comment

出力の形式が合わなければ空を返す。検証の合否には使わない。
"""

from __future__ import annotations

import json
import pathlib
import re
import time
from collections.abc import Collection, Mapping
from typing import TypedDict

import psutil

from agent_toolkit._common import process_tree
from agent_toolkit._common.atomic_file import atomic_write

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_PYTEST_FAILED = re.compile(r"^(?:FAILED|ERROR)\s+(\S+\.py::.+?)(?:\s+-\s.*)?$")
_VITEST_FAILED = re.compile(r"^\s*(?:FAIL|×)\s+(\S+\.(?:test|spec)\.[cm]?[jt]sx?(?:\s+>\s+.+?)?)(?:\s+\d+ms)?\s*$")
_XDIST_STARTED = re.compile(r"^(\S+\.py::\S.*?)\s*$")
_XDIST_FINISHED = re.compile(r"^\[gw\d+\]\s+(?:\[\s*\d+%\]\s+)?[A-Z]+\s+(\S+\.py::\S.*?)\s*$")
_XDIST_TITLE = re.compile(r"^\[pytest-xdist running\]\s+(\S+\.py::\S.*)$")
_LIMIT = 50
RUNNING_FILE = "running.json"


class RunningProcess(TypedDict):
    pid: int
    name: str
    cpu_seconds: float
    elapsed: float


class Running(TypedDict):
    """止める直前の状態。`processes`は、実行中の試験が分からない時だけ入れる。  pyfltr: allow-comment"""

    tests: list[str]
    processes: list[RunningProcess]


def _lines(path: object) -> list[str]:
    if not isinstance(path, str):
        return []
    try:
        return _ANSI.sub("", pathlib.Path(path).read_text(encoding="utf-8", errors="replace")).splitlines()
    except OSError:
        return []


def _pyfltr_failures(line: str) -> list[str]:
    try:
        item = json.loads(line)
    except ValueError:
        return []
    if not isinstance(item, dict) or item.get("kind") != "diagnostic" or item.get("command") not in {"pytest", "vitest"}:
        return []
    file, messages = item.get("file"), item.get("messages")
    texts = [message.get("msg") for message in messages if isinstance(message, dict)] if isinstance(messages, list) else []
    return [f"{file}::{text.partition(': ')[0]}" if isinstance(text, str) else f"{file}" for text in texts or [None]]


def failed_tests(observed: Mapping[str, object]) -> list[str]:
    """実行記録の両出力から、pytestとvitestの失敗した試験のIDを名前順に返す。  pyfltr: allow-comment"""
    found: set[str] = set()
    for name in ("stdout_path", "stderr_path"):
        for line in _lines(observed.get(name)):
            if line.startswith("{"):
                found.update(_pyfltr_failures(line))
            elif match := _PYTEST_FAILED.match(line) or _VITEST_FAILED.match(line):
                found.add(match.group(1))
    return sorted(found)[:_LIMIT]


def _running_tests(stdout: pathlib.Path, commands: Collection[str]) -> list[str]:
    if titles := {match.group(1) for command in commands if (match := _XDIST_TITLE.match(command))}:
        return sorted(titles)
    started: dict[str, None] = {}
    for line in _lines(str(stdout)):
        if match := _XDIST_FINISHED.match(line):
            started.pop(match.group(1), None)
        elif match := _XDIST_STARTED.match(line):
            started[match.group(1)] = None
    return list(started)


def save_running(pid: int, stdout: pathlib.Path) -> Running:
    """子孫を止める前の状態を、出力と同じディレクトリへ保存して返す。

    プロセスの引数は資格情報を含みうるため、名前だけを残す。  pyfltr: allow-comment
    """
    processes: list[RunningProcess] = []
    commands: list[str] = []
    for process in process_tree.collect_descendants(pid, include_root=True):
        try:
            with process.oneshot():
                times = process.cpu_times()
                commands.append(" ".join(process.cmdline()))
                processes.append(
                    {
                        "pid": process.pid,
                        "name": process.name(),
                        "cpu_seconds": round(times.user + times.system, 2),
                        "elapsed": round(max(0.0, time.time() - process.create_time()), 1),
                    }
                )
        except psutil.Error, OSError:
            continue
    tests = _running_tests(stdout, commands)[:_LIMIT]
    processes.sort(key=lambda item: -item["cpu_seconds"])
    running: Running = {"tests": tests, "processes": [] if tests else processes[:_LIMIT]}
    atomic_write(stdout.with_name(RUNNING_FILE), json.dumps(running, ensure_ascii=False) + "\n")
    return running


def describe_running(running: object) -> str:
    if not isinstance(running, dict):
        return ""
    if tests := running.get("tests"):
        return f"止めた時に実行中だった試験: {'、'.join(tests)}"
    if processes := running.get("processes"):
        shown = "、".join(f"{item['name']}（pid {item['pid']}、CPU {item['cpu_seconds']}秒）" for item in processes[:5])
        return f"止めた時に実行中だった試験は出力から分からない。残っていたプロセス: {shown}"
    return ""


def unstable_note(directory: pathlib.Path, observed: Mapping[str, object]) -> str:
    """同じHEAD・同じargvの直前の回と失敗した試験が違えば、不安定な試験の疑いを示す文を返す。  pyfltr: allow-comment

    `directory`は同じ段の実行記録を回ごとに置く場所とする。
    合否が分からない回（失敗したのに試験IDを取り出せない回と、時間切れの回）とは比べない。
    """
    current = observed.get("failed_tests", [])
    if not isinstance(current, list) or (not current and observed.get("child_exit_code") != 0):
        return ""
    previous: tuple[str, list[str]] | None = None
    for path in directory.glob("*/record.json"):
        if str(path) == observed.get("record_path"):
            continue
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            continue
        if not isinstance(saved, dict) or any(saved.get(key) != observed.get(key) for key in ("git_head", "argv_digest")):
            continue
        failed = saved.get("failed_tests")
        if saved.get("timed_out") is not False or (saved.get("child_exit_code") != 0 and not failed):
            continue
        timing = saved.get("timing")
        started = str(timing.get("started_at")) if isinstance(timing, dict) else ""
        if previous is None or started > previous[0]:
            previous = started, failed if isinstance(failed, list) else []
    if previous is None or set(previous[1]) == set(current):
        return ""
    return (
        "同じHEADで失敗した試験が回ごとに違う（不安定な試験の疑い）: "
        f"今回 {'、'.join(current) or '失敗なし'} / 前の回 {'、'.join(previous[1]) or '失敗なし'}"
    )
