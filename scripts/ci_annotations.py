"""CIで失敗した検査を、GitHub Actionsのrunの概要に出る注釈（`::error`）へ変換する。

`gh run view`の概要にはジョブの終了コードしか出ず、失敗した検査と箇所はログの末尾まで読まないと分からない。
pyfltrの`--output-format=github-annotations`は、出力の順で非失敗の検査の警告を先に出し、
重大度のない診断を警告に、診断を解析できない検査を注釈なしにするため、失敗が概要の先頭に出ない。
本スクリプトは失敗した検査だけを、検査ごとの要約を先に、個別の診断を後にして`error`で出す。
警告は、警告だけで失敗した検査の分だけを注釈にする（失敗の注釈の位置と件数の枠を譲らないため）。

入力はpyfltrの`--output-format=jsonl --output-file`のJSONLか、pytestの`--junitxml`のJUnit XMLである。
pytestが通った後に`scripts/golden_paths.py check-junit`だけが失敗した時は、JUnit XMLに失敗の記録がないため、
同じ判定でスキップされた主要な流れの試験を注釈に出す。
"""

import argparse
import json
import pathlib
import typing
import xml.etree.ElementTree as ET

import golden_paths
from agent_toolkit._atk import outcome
from agent_toolkit._common.json_lines import split_lines

MAX_ANNOTATIONS = 10
MESSAGE_MAX_LINES = 5
MESSAGE_MAX_CHARS = 500
UNREADABLE_RESULT = "結果ファイルを読めなかった"
NO_FAILURE_RECORD = "結果ファイルに失敗の記録が無い"
_FAILED_STATUSES = frozenset({"failed", "resolution_failed"})


def _escape_property(value: str) -> str:
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A").replace(":", "%3A").replace(",", "%2C")


def _escape_message(value: str) -> str:
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _head(text: str) -> str:
    lines = [line for line in text.strip().splitlines() if line.strip()]
    head = "\n".join(lines[:MESSAGE_MAX_LINES])
    if len(lines) > MESSAGE_MAX_LINES or len(head) > MESSAGE_MAX_CHARS:
        head = head[:MESSAGE_MAX_CHARS] + "\n（以下省略。全文はジョブのログにある）"
    return head


def annotation(title: str, message: str, *, file: str | None = None, line: int | None = None, col: int | None = None) -> str:
    props = []
    if file:
        props.append(f"file={_escape_property(file)}")
        if line:
            props.append(f"line={line}")
            if col:
                props.append(f"col={col}")
    props.append(f"title={_escape_property(title)}")
    return f"::error {','.join(props)}::{_escape_message(message)}"


def _limit(summaries: list[str], details: list[str]) -> list[str]:
    lines = summaries + details[: max(MAX_ANNOTATIONS - len(summaries), 0)]
    return lines[:MAX_ANNOTATIONS]


def from_pyfltr_jsonl(text: str) -> list[str]:
    records = [json.loads(line) for line in split_lines(text) if line.strip()]
    failed = [r for r in records if r.get("kind") == "command" and r.get("status") in _FAILED_STATUSES]
    failed_names = {r["command"] for r in failed}
    details_by_command: dict[str, list[tuple[bool, str]]] = {name: [] for name in failed_names}
    for record in records:
        if record.get("kind") != "diagnostic" or record.get("command") not in failed_names:
            continue
        command = record["command"]
        for message in record.get("messages", []):
            rule = message.get("rule")
            details_by_command[command].append(
                (
                    message.get("severity") in (None, "error"),
                    annotation(
                        f"{command}: {rule}" if rule else command,
                        message.get("msg", ""),
                        file=record.get("file"),
                        line=message.get("line"),
                        col=message.get("col"),
                    ),
                )
            )
    for command, entries in details_by_command.items():
        details_by_command[command] = [entry for entry in entries if entry[0]] or entries
    summaries = []
    for record in failed:
        command = record["command"]
        count = len(details_by_command[command])
        summary = f"{command}が失敗した（終了コード{record.get('rc')}、診断{count}件）。"
        if record.get("message"):
            summary += "\n" + _head(record["message"])
        summaries.append(annotation(f"pyfltr {command}", summary))
    details = [
        entry
        for _, entry in sorted(
            ((not is_error, entry) for entries in details_by_command.values() for is_error, entry in entries),
            key=lambda item: item[0],
        )
    ]
    return _limit(summaries, details)


def _junit_reason(element: ET.Element) -> str:
    message, text = element.get("message") or "", element.text or ""
    if message != "collection failure":
        return message or text
    raised = [line.removeprefix("E").strip() for line in text.splitlines() if line.startswith("E ")]
    return "\n".join(["収集のエラー", *raised]) if raised else f"収集のエラー\n{text}"


def from_junit(text: str) -> list[str]:
    root = ET.fromstring(text)
    details = []
    for case in root.iter("testcase"):
        for kind in ("failure", "error"):
            element = case.find(kind)
            if element is None:
                continue
            name = "::".join(part for part in (case.get("classname"), case.get("name")) if part)
            # `gh run view`は題名を表示しないため、名前を本文にも入れる。 pyfltr: allow-comment(外部制約)
            body = _junit_reason(element) or kind
            line = case.get("line")
            details.append(
                annotation(
                    f"pytest {kind}: {name}",
                    f"{name}\n{_head(body)}",
                    file=case.get("file"),
                    line=int(line) + 1 if line and line.isdigit() else None,
                )
            )
    if not details:
        return []
    summary = annotation("pytest", f"pytestで{len(details)}件の試験が失敗した。各試験の注釈とジョブのログを確認する。")
    return _limit([summary], details)


def from_skipped_golden_paths(junit: pathlib.Path) -> list[str]:
    title = "主要な流れの試験"
    try:
        ledger = golden_paths.load(pathlib.Path.cwd())
    except ValueError as error:
        return [annotation(title, f"主要な流れの一覧を読めない: {error}")]
    if ledger is None:
        return []
    return _limit([annotation(title, problem) for problem in golden_paths.check_junit(ledger, junit)], [])


def main(argv: list[str] | None = None) -> int:
    outcome.force_utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("pyfltr", "junit"))
    parser.add_argument("path", type=pathlib.Path)
    args = parser.parse_args(argv)
    convert: typing.Callable[[str], list[str]] = from_pyfltr_jsonl if args.kind == "pyfltr" else from_junit
    try:
        lines = convert(args.path.read_text(encoding="utf-8"))
        if not lines and args.kind == "junit":
            lines = from_skipped_golden_paths(args.path)
    except (OSError, ValueError, ET.ParseError) as error:
        lines = [annotation(args.kind, f"{UNREADABLE_RESULT}（{error}）。ジョブのログを確認する。")]
    if not lines:
        lines = [annotation(args.kind, f"{NO_FAILURE_RECORD}（検査の起動前の失敗など）。ジョブのログを確認する。")]
    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
