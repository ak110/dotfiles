from __future__ import annotations

import argparse
import collections
import dataclasses
import datetime
import json
import re
import subprocess
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path

from agent_toolkit._atk.config_settings import repository_settings
from agent_toolkit._common import host_homes, private_notes, session_record_paths
from agent_toolkit._common.session_family import _codex_text_blocks, _load_records, _record_timestamp, _text_blocks
from effect_candidate_classification import Observation, Release, Result, classify
from effect_candidate_queue import pending
from effect_record_observations import DEVELOPMENT_VERSION, RecordEvent, Runtime, observations
from effect_release_evidence import History
from session_evidence_execution import command_file_inputs, command_input_observations, prints_file_body, shell_simple_commands
from session_evidence_stats import _parse_cli_timestamp
from session_evidence_tool_calls_records import _record_tool_calls, _recorded_input, _recorded_result


def _version_report(
    commands: tuple[tuple[str, ...], ...], output: str | None, tagged: Mapping[str, tuple[str, Path]]
) -> Runtime | None:
    if len(commands) != 1 or len(commands[0]) != 2 or commands[0][1] != "--version" or output is None:
        return None
    name = Path(commands[0][0].replace("\\", "/")).stem.casefold()
    package = tagged.get(name)
    if package is None:
        return None
    pattern = rf"(?m)^{re.escape(name)} v?([0-9]+\.[0-9]+(?:\.[0-9]+)?(?:[-+][0-9A-Za-z.-]+)?)\s*$"
    matches = re.findall(pattern, output)
    if len(matches) != 1:
        return None
    return Runtime(package[0], matches[0], str(package[1]))


def _claude_notices(entry: Mapping[str, object]) -> list[str]:
    """Claude Codeは実行環境の通知を、user型の本文とhookの追加コンテキストとして記録する。

    ツールの結果は記録の本文を表示しうるため、通知として読まない。pyfltr: allow-comment
    """
    if entry.get("type") == "user" and isinstance(message := entry.get("message"), dict):
        return _text_blocks(message.get("content"))
    attachment = entry.get("attachment")
    if entry.get("type") != "attachment" or not isinstance(attachment, dict):
        return []
    if attachment.get("type") != "hook_additional_context":
        return []
    content = attachment.get("content")
    return [content] if isinstance(content, str) else [text for text in content or () if isinstance(text, str)]


def _read_paths(file: Path, tagged: Mapping[str, tuple[str, Path]]) -> Iterator[RecordEvent]:
    records = _load_records(str(file)) or []
    calls = collections.defaultdict(list)
    for call in _record_tool_calls(records):
        calls[call.line].append(call)
    entries = {row.line: row.entry for row in records}
    for row in records:
        if (time := _record_timestamp(row)) is None:
            continue
        entry = row.entry
        texts: list[str] = []
        paths: list[str] = []
        plugins: list[str] = []
        skills: list[str] = []
        runtimes: list[Runtime] = []
        payload = entry.get("payload", {})
        if isinstance(payload, dict) and payload.get("role") in {"developer", "system"}:
            texts.extend(_codex_text_blocks(payload.get("content")))
        texts.extend(_claude_notices(entry))
        for call in calls[row.line]:
            name = call.tool.rsplit("__", 1)[-1].rsplit(".", 1)[-1]
            arguments = _recorded_input(entry, call.call_id)
            if name in {"Read", "read", "read_file"}:
                value = arguments.get("file_path", arguments.get("filePath", arguments.get("path")))
                if isinstance(value, str):
                    paths.append(value)
            elif name in {"Skill", "skill"}:
                value = arguments.get("skill", arguments.get("name"))
                if isinstance(value, str):
                    skills.append(value)
            elif name in {"Bash", "bash", "shell", "exec", "exec_command", "CommandExecution", "run_command"}:
                operations = command_input_observations(call.tool, call.text)
                for operation in operations:
                    if not (command := operation.get("command")):
                        continue
                    segments = tuple(shell_simple_commands(command))
                    if len(operations) == 1 and call.result_line in entries:
                        words = tuple(tuple(segment.words) for segment in segments if segment.parsed)
                        if (
                            len(words) == len(segments)
                            and (
                                runtime := _version_report(
                                    words, _recorded_result(entries[call.result_line], call.call_id), tagged
                                )
                            )
                            is not None
                        ):
                            runtimes.append(runtime)
                    for segment in segments:
                        if not segment.parsed or not segment.words:
                            continue
                        binary, *operands = segment.words
                        executable = Path(binary).name.casefold()
                        if executable in {"atk", "atk.cmd"}:
                            plugins.append(binary)
                        elif prints_file_body(executable, tuple(operands)):
                            paths.extend(command_file_inputs(executable, tuple(operands)))
        if texts or paths or plugins or skills or runtimes:
            yield RecordEvent(
                time, f"{file}:{row.line}", tuple(texts), tuple(plugins), tuple(paths), tuple(skills), tuple(runtimes)
            )


def _record_files(args: argparse.Namespace, since: datetime.datetime) -> Iterator[Path]:
    if args.record:
        yield from dict.fromkeys(file.resolve() for file in args.record)
        return
    sessions, archive = session_record_paths.codex_record_roots(host_homes.codex_home())
    fallback = (Path.home() / ".claude" / "projects").rglob("*.jsonl")
    for group in (sessions.rglob("rollout-*.jsonl"), archive.glob("rollout-*.jsonl"), fallback):
        for file in group:
            if file.stat().st_mtime >= since.timestamp():
                yield file


def _release_histories() -> tuple[dict[str, History], dict[str, dict[str, tuple[Release, ...]]], frozenset[str]]:
    histories: dict[str, History] = {}
    catalogs: dict[str, dict[str, tuple[Release, ...]]] = {}
    plugins: set[str] = set()
    for key, entry in repository_settings(check_paths=False).items():
        if not (value := entry.get("path")) or not (path := Path(value)).is_dir():
            continue
        history = History(path)
        try:
            if (path / ".claude-plugin" / "marketplace.json").is_file():
                catalog = history.marketplace()
                plugins.add(key)
            else:
                catalog = {f"repo:{key}": history.tags()}
        except OSError, ValueError, subprocess.CalledProcessError:
            continue
        histories[key] = history
        catalogs[key] = catalog
    return histories, catalogs, frozenset(plugins)


def _development_versions(
    records: Mapping[str, list[Observation]],
    histories: Mapping[str, History],
    catalogs: Mapping[str, Mapping[str, tuple[Release, ...]]],
    plugins: frozenset[str],
) -> dict[str, str]:
    """記録に現れた開発バージョンを、配布元のリポジトリの履歴で一意に定まるcommitへ解決する。

    解決できない開発バージョンは対応に含めず、呼出し側で稼働の根拠から外す。pyfltr: allow-comment
    """
    resolved: dict[str, str] = {}
    for repo in plugins:
        versions = {
            row.version: int(match["count"])
            for package in catalogs[repo]
            for row in records.get(package, ())
            if (match := DEVELOPMENT_VERSION.fullmatch(row.version)) is not None
        }
        commits = histories[repo].development_commits(versions.values())
        resolved.update({version: commits[count] for version, count in versions.items() if count in commits})
    return resolved


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="採用済みAWIの効果確認待ちを、公開・稼働・適用機会の候補の根拠で分類して並べる。"
    )
    parser.add_argument("--since", required=True, metavar="DATE", help="期間の開始。日付かISO 8601。")
    parser.add_argument("--until", metavar="DATE", help="期間の終了。省略時は実行時刻。")
    parser.add_argument("--private-notes", type=Path, metavar="DIR", help="確認待ちAWIを読むprivate-notes。")
    parser.add_argument("--record", type=Path, action="append", metavar="PATH", help="記録を明示する時に1件ずつ指定。")
    args = parser.parse_args(argv)
    try:
        since = _parse_cli_timestamp(args.since)
        until = _parse_cli_timestamp(args.until) if args.until else datetime.datetime.now().astimezone()
        if since >= until:
            raise ValueError("開始は終了より前で指定する")
        histories, catalogs, plugins = _release_histories()
        tagged = frozenset(repo for repo, packages in catalogs.items() if packages.get(f"repo:{repo}"))
        names = collections.Counter(key.rsplit("/", 1)[-1].casefold() for key in tagged)
        tagged_tools = {
            name: (f"repo:{key}", histories[key].path)
            for key in tagged
            if names[name := key.rsplit("/", 1)[-1].casefold()] == 1
        }
        notes = (args.private_notes or private_notes.default_private_notes()).expanduser().resolve()
        queue = tuple(pending(notes, histories, plugins, tagged))
        for repo in {item.repository for item in queue} & histories.keys():
            histories[repo].prepare_ancestry(value for group in catalogs[repo].values() for value in group)
        requested = frozenset(path for item in queue for change in item.changes for path in change.paths)
        records: dict[str, list[Observation]] = collections.defaultdict(list)
        oldest: datetime.datetime | None = None
        for file in _record_files(args, since):
            events = list(_read_paths(file, tagged_tools))
            if events:
                first = min(event.time for event in events)
                oldest = first if oldest is None else min(oldest, first)
            for observation in observations(events, since, until, expected_paths=requested):
                records[observation.package].append(observation)
        retained = oldest is not None and oldest <= since
        development = _development_versions(records, histories, catalogs, plugins)
        seen = {
            key: tuple(row for row in rows if row.version in development or not DEVELOPMENT_VERSION.fullmatch(row.version))
            for key, rows in records.items()
        }
        results = []
        for item in queue:
            if item.detail is not None or (history := histories.get(item.repository)) is None:
                results.append((Result(item.name, "記録不明", item.detail or "宛先のGit履歴が無い"), item.reason))
                continue
            catalog = catalogs[item.repository]
            result = classify(
                item.name,
                item.time,
                item.changes,
                catalog,
                seen,
                retains_period=retained,
                includes=history.includes,
                first_parent_packages=frozenset(catalog) if item.repository in plugins else frozenset(),
                development=development,
            )
            results.append((result, item.reason))
        totals: collections.Counter[str] = collections.Counter(
            {"観測可能": 0, "適用機会待ち": 0, "配布未確認": 0, "記録不明": 0}
        )
        for result, reason in sorted(results, key=lambda row: row[0].order()):
            totals[result.state] += 1
            print(
                json.dumps(
                    {"kind": "effect-candidate", **dataclasses.asdict(result), "pending_reason": reason},
                    default=str,
                    ensure_ascii=False,
                )
            )
        print(json.dumps({"kind": "effect-candidates", "counts": dict(totals)}, ensure_ascii=False))
        return 0
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"失敗: {error}", file=sys.stderr)
        print("次の操作: 入力の期間と記録・private-notes・登録repoの所在を確認する", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
