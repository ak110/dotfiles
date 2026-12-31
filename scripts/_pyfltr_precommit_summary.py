"""`レビュー前チェック`の出力を、ログの全文と短い要約に分ける。

生のJSONLを標準出力へ出していた間は、呼び出し側が毎回ファイルへ移して`grep`で拾い、診断の形の違いで失敗を見落とした。
どの試験が動いたかも見えず、同じ試験を手動で重ねていた。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import json
import os
import pathlib
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Generator, Sequence
from typing import Any

import verification_records
from agent_toolkit._common import json_lines

_LOGS_DIR = "review-static-logs"
_RETENTION_SECONDS = 14 * 24 * 3600
_EXCERPTS = 10
_EXCERPT_LENGTH = 600
_TAIL_LINES = 20
_PASSED = frozenset({"succeeded", "formatted"})

_ACTIVE: contextvars.ContextVar[Summary | None] = contextvars.ContextVar("review_static_summary", default=None)


@dataclasses.dataclass
class Summary:
    root: pathlib.Path
    log: pathlib.Path
    label: str
    changed: frozenset[str]
    passed: list[str] = dataclasses.field(default_factory=list)
    warned: list[str] = dataclasses.field(default_factory=list)
    failures: list[str] = dataclasses.field(default_factory=list)
    tests: list[str] = dataclasses.field(default_factory=list)
    failed_files: list[str | None] = dataclasses.field(default_factory=list)

    def launch(self, argv: Sequence[str], env: dict[str, str] | None, targets: Sequence[str]) -> int:
        """`targets`は試験の実行の時だけ渡す。 pyfltr: allow-comment(判断の理由)"""
        report = self.log.with_suffix(".xml")
        report.unlink(missing_ok=True)
        with self.log.open("ab") as stream:
            stream.write(f"$ {subprocess.list2cmdline(argv)}\n".encode())
            stream.flush()
            start = stream.tell()
            code = subprocess.run(
                argv, cwd=self.root, env=env, stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT, check=False
            ).returncode
        with self.log.open("rb") as stream:
            stream.seek(start)
            output = stream.read().decode("utf-8", errors="replace")
        explained = self._commands(output, skip_tests=bool(targets))
        if targets:
            explained = self._tests(report, targets, code) or explained
        report.unlink(missing_ok=True)
        if code and not explained:
            tail = "\n".join(line[:_EXCERPT_LENGTH] for line in output.splitlines()[-_TAIL_LINES:])
            self.failures.append(f"終了コード{code}で終わった。出力の末尾:\n{_indented(tail)}")
        return code

    def _commands(self, output: str, *, skip_tests: bool) -> bool:
        rows = [row for line in json_lines.split_lines(output) if (row := _record(line)) is not None]
        failed = False
        for row in rows:
            if row.get("kind") != "command" or "rc" not in row and row.get("status") in {"skipped", "running"}:
                continue
            name, status = str(row.get("command")), row.get("status")
            if skip_tests and name == "pytest" and status in _PASSED:
                continue
            if status in _PASSED:
                self.passed.append(name)
            elif status == "warning":
                self.warned.append(f"{name} {row.get('diagnostics', 0)}件\n{_indented(_diagnostics(rows, name))}".rstrip())
            elif status not in {"skipped", "running"}:
                failed = True
                self.failures.append(f"{name}に失敗した\n{_indented(_diagnostics(rows, name) or _excerpt(row.get('message')))}")
        return failed

    def _tests(self, report: pathlib.Path, targets: Sequence[str], code: int) -> bool:
        relative = [pathlib.Path(path).relative_to(self.root).as_posix() for path in targets]
        try:
            cases = list(ET.parse(report).getroot().iter("testcase"))
        except OSError, ET.ParseError:
            self.tests.append(f"{len(relative)}ファイルを{'実行して失敗した' if code else '実行した'}（件数は読めない）")
            return False
        modules = {name.removesuffix(".py").replace("/", "."): name for name in relative}
        counts = dict.fromkeys(relative, 0)
        failures = []
        for case in cases:
            where = case.get("classname") or case.get("name") or ""
            module = max((key for key in modules if where == key or where.startswith(f"{key}.")), key=len, default=None)
            file = modules[module] if module is not None else where
            counts[file] = counts.get(file, 0) + 1
            if (problem := case.find("failure") if case.find("failure") is not None else case.find("error")) is not None:
                self.failed_files.append(modules.get(module) if module is not None else None)
                failures.append(f"{file}::{case.get('name')}\n{_indented(_excerpt(problem.get('message') or problem.text))}")
        with self.log.open("a", encoding="utf-8") as stream:
            stream.writelines(f"試験の件数: {name} {count}件\n" for name, count in counts.items())
        state = f"{len(failures)}件が失敗した" if failures else "成功した" if not code else f"終了コード{code}で終わった"
        others = {name: count for name, count in counts.items() if name not in self.changed}
        parts = [f"{name} {count}件" for name, count in counts.items() if name in self.changed]
        if others:
            parts.append(
                f"横断の試験（pytest-always-targets）{len(others)}ファイル {sum(others.values())}件"
                "（`*_invariant_test.py`は全部入っているので、同じHEADで手動のpytestを重ねない）"
            )
        self.tests.append(f"{state}: {'、'.join(parts)}")
        self.failures += failures[:_EXCERPTS]
        if len(failures) > _EXCERPTS:
            self.failures.append(f"ほか{len(failures) - _EXCERPTS}件の試験の失敗は詳細ログにある")
        return bool(failures)

    def text(self, code: int) -> str:
        lines = [f"{self.label}: {'失敗した' if code else '成功した'}"]
        if self.passed:
            lines.append(f"- 合格した静的検査: {'、'.join(dict.fromkeys(self.passed))}")
        lines += [f"- 警告（終了コードに影響しない）: {text}" for text in self.warned]
        lines += [f"- 試験: {text}" for text in self.tests or ["実行していない"]]
        lines += [f"- 失敗: {text}" for text in self.failures]
        lines.append(f"- 詳細ログ: {self.log}")
        return "\n".join(lines)


def _record(line: str) -> dict[str, Any] | None:
    try:
        row = json.loads(line)
    except ValueError:
        return None
    return row if isinstance(row, dict) else None


def _excerpt(text: object) -> str:
    value = str(text or "").strip()
    return value if len(value) <= _EXCERPT_LENGTH else f"{value[:_EXCERPT_LENGTH]}…"


def _indented(text: str) -> str:
    return "\n".join(f"    {line}" for line in text.splitlines())


def _diagnostics(rows: Sequence[dict[str, Any]], command: str) -> str:
    found = [
        f"{row.get('file')}:{message.get('line')}: {_excerpt(message.get('msg'))}"
        for row in rows
        if row.get("kind") == "diagnostic" and row.get("command") == command
        for message in row.get("messages", ())
    ]
    rest = [f"ほか{len(found) - _EXCERPTS}件は詳細ログにある"] if len(found) > _EXCERPTS else []
    return "\n".join([*found[:_EXCERPTS], *rest])


def active() -> Summary | None:
    return _ACTIVE.get()


def _log_path(root: pathlib.Path) -> pathlib.Path:
    records = verification_records.records_dir(root)
    if records is None:
        raise ValueError("Gitのディレクトリを読めず、詳細ログを保存できない")
    directory = records / _LOGS_DIR
    directory.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - _RETENTION_SECONDS
    for path in directory.iterdir():
        with contextlib.suppress(OSError):
            if path.stat().st_mtime < cutoff:
                path.unlink()
    descriptor, name = tempfile.mkstemp(".log", time.strftime("%Y%m%d-%H%M%S-"), directory)
    os.close(descriptor)
    return pathlib.Path(name)


@contextlib.contextmanager
def _summarizing(summary: Summary) -> Generator[None]:
    token = _ACTIVE.set(summary)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def run(root: pathlib.Path, label: str, changed: Sequence[str], check: Callable[[], int]) -> int:
    names = frozenset(pathlib.Path(path).relative_to(root).as_posix() for path in changed)
    summary = Summary(root, _log_path(root), label, names)
    with _summarizing(summary):
        code = check()
    print(summary.text(code), flush=True)
    return code


def failed(root: pathlib.Path, label: str, name: str, output: str) -> int:
    """`output`の全文は、呼び出し側が標準出力へ出している。 pyfltr: allow-comment(判断の理由)"""
    summary = Summary(root, _log_path(root), label, frozenset())
    summary.log.write_text(f"{output}\n", encoding="utf-8")
    summary.failures.append(f"{name}に失敗した（理由は上の出力）")
    print(summary.text(1), flush=True)
    return 1


def log_path() -> pathlib.Path:
    summary = _ACTIVE.get()
    assert summary is not None
    return summary.log


def junit_argument() -> str:
    return f"--junitxml={log_path().with_suffix('.xml').as_posix()}"
