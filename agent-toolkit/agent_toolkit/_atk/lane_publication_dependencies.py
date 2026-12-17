"""公開対象のWIが先行WIへ依存する時、先行WIの採用・延期・公開済み部分を公開先の基点で照合する。  pyfltr: allow-comment"""

from __future__ import annotations

import argparse
import pathlib
import re
from collections.abc import Iterable
from typing import Any

from agent_toolkit._atk import lane_ci_fix_evidence, lane_deferred, lane_records, lane_report
from agent_toolkit._atk.lane_published_part import PublishedPart
from agent_toolkit._atk.wi import entries
from agent_toolkit._atk.wi.constants import WI_STATE_ADOPTED, WI_STATE_HOLD, WI_STATE_INBOX, WI_STATE_PROCESSING
from agent_toolkit._atk.wi.entry_text import parse_frontmatter
from agent_toolkit._common.markdown_headings import top_level_atx_headings
from agent_toolkit._git import command as git_command


def _atk_wi_subcommand(argv: object) -> tuple[str, list[str]] | None:
    if not isinstance(argv, list) or len(argv) < 3 or not all(isinstance(part, str) for part in argv):
        return None
    tool = pathlib.PurePath(argv[0]).name.lower()
    if tool in {"atk", "atk.cmd", "atk.ps1", "atk.exe"}:
        args = argv[1:]
    elif (
        tool.startswith("python")
        and argv[1:3] == ["-m", "agent_toolkit.atk"]
        or tool.startswith("python")
        and len(argv) >= 5
        and argv[1] == "-c"
        and "atk.main" in argv[2]
    ):
        args = argv[3:]
    else:
        return None
    if len(args) < 2 or args[0] != "wi":
        return None
    return args[1], args[2:]


def _returns_wi_to_inbox(args: list[str], wi: str) -> bool:
    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    for flag in (
        "--cooldown-until",
        "--cooldown-reason",
        "--force-lease",
        "--type",
        "--state",
        "--status",
        "--answered",
        "--source",
        "--target-repo",
    ):
        parser.add_argument(flag)
    for flag in ("--recheck", "--all", "--yes", "--skip-pull"):
        parser.add_argument(flag, action="store_true")
    parser.add_argument("filenames", nargs="*")
    try:
        parsed, rest = parser.parse_known_args(args)
    except argparse.ArgumentError, SystemExit:
        return False
    return not rest and not parsed.all and wi in parsed.filenames


def _added_dependencies(args: list[str], wi: str) -> set[str]:
    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    parser.add_argument("--depends-on", action="append", default=[])
    parser.add_argument("--add", action="append", default=[])
    parser.add_argument("--remove", action="append", default=[])
    parser.add_argument("--target-repo")
    parser.add_argument("filename", nargs="?")
    try:
        parsed, rest = parser.parse_known_args(args)
    except argparse.ArgumentError, SystemExit:
        return set()
    if rest or parsed.filename != wi:
        return set()
    return {dep for dep in parsed.add if isinstance(dep, str) and dep}


def returned_to_inbox(rows: dict[str, Any], processed: Iterable[str]) -> dict[str, set[str]]:
    """manifestのcommandsで`return-to-inbox`した処置済みWIと、同じ行で`--add`した上流依存を返す。  pyfltr: allow-comment"""
    returned: dict[str, set[str]] = {}
    for wi in processed:
        row = rows.get(wi)
        if not isinstance(row, dict):
            continue
        commands = row.get("commands")
        if not isinstance(commands, list):
            continue
        has_return = False
        added: set[str] = set()
        for argv in commands:
            parsed = _atk_wi_subcommand(argv)
            if parsed is None:
                continue
            subcommand, sub_args = parsed
            if subcommand == "return-to-inbox" and _returns_wi_to_inbox(sub_args, wi):
                has_return = True
            elif subcommand == "set-dependencies":
                added.update(_added_dependencies(sub_args, wi))
        if has_return:
            returned[wi] = added
    return returned


def returned_without_commits(
    rows: dict[str, Any],
    processed: Iterable[str],
    trailers: dict[str, set[str]],
    sent: set[str],
) -> set[str]:
    """`commands`の最後が`return-to-inbox`または`hold`で、送信範囲にtrailerの無い処置済みWIを返す。  pyfltr: allow-comment"""
    excluded: set[str] = set()
    for wi in processed:
        if trailers.get(wi, set()) & sent:
            continue
        row = rows.get(wi)
        if not isinstance(row, dict):
            continue
        commands = row.get("commands")
        if not isinstance(commands, list) or not commands:
            continue
        parsed = _atk_wi_subcommand(commands[-1])
        if parsed is None:
            continue
        subcommand, sub_args = parsed
        if subcommand in {"return-to-inbox", "hold"} and _returns_wi_to_inbox(sub_args, wi):
            excluded.add(wi)
    return excluded


def read_wi(
    notes: pathlib.Path, revision: str, wi: str, files: dict[pathlib.Path, bytes] | None = None
) -> tuple[dict[str, object], str, str | None, str, str]:
    if not wi.endswith(".md") or pathlib.PurePath(wi).name != wi or "\\" in wi:
        raise ValueError(f"先行WIのファイル名が不正: {wi}")
    found, _ = entries.read_named_entries(notes, [(wi, wi)], target_repo=None)
    if len(found) != 1:
        raise ValueError(f"先行WIの原本を取得できない: {wi}")
    path, repo, _, _, kind = found[0]
    relative = path.relative_to(notes).as_posix()
    result = git_command.run(["show", f"{revision}:{relative}"], notes, capture_output=True, check=False)
    changes = git_command.run(
        ["diff", "--quiet", "--no-ext-diff", revision, "--", relative], notes, capture_output=True, check=False
    )
    if result.returncode != 0 or changes.returncode != 0:
        raise ValueError(f"WIの現在の原本がprivate-notesのローカルcommitと一致しない: {wi}")
    text = result.stdout.decode("utf-8")
    if files is not None:
        current = path.read_bytes()
        if files.setdefault(path, current) != current or current.decode().replace("\r\n", "\n") != text.replace("\r\n", "\n"):
            raise ValueError(f"照合中にWI原本が変わった: {wi}")
    parsed = parse_frontmatter(text)
    if parsed is None:
        raise ValueError(f"先行WIのメタデータを取得できない: {wi}")
    return parsed[0], repo, kind, entries.entry_state_of(path, text), text


def _adopted_commits(wi: str, text: str) -> list[str]:
    headings = top_level_atx_headings(text, 2)
    for index in reversed(range(len(headings))):
        token, title = headings[index]
        if title != "処理結果" or token.map is None:
            continue
        following = headings[index + 1][0].map if index + 1 < len(headings) else None
        result = text.splitlines()[token.map[1] : following[0] if following else None]
        last = next((i for i in reversed(range(len(result))) if result[i].startswith("- 採否: ")), None)
        if last is not None and result[last] == f"- 採否: {WI_STATE_ADOPTED}":
            return [line.removeprefix("- 対応commit: ").strip() for line in result[last:] if line.startswith("- 対応commit: ")]
        break
    raise ValueError(f"先行WIの正式な採用記録を取得できない: {wi}")


def published_parts(
    args: argparse.Namespace,
    work: pathlib.Path,
    notes: pathlib.Path,
    revision: str,
    files: dict[pathlib.Path, bytes],
    reports: dict[pathlib.Path, set[pathlib.Path]],
) -> dict[tuple[str, str], PublishedPart]:
    parts = {}
    for raw in args.published_part:
        part = PublishedPart.model_validate_json(lane_ci_fix_evidence.pinned(raw, files))
        edge = part.consumer, part.prior
        if edge in parts or part.base != args.base or part.candidate != args.candidate:
            raise ValueError(f"先行の対応が重複するか公開範囲が異なる: {edge}")
        texts = []
        for wi, source in ((part.consumer, part.consumer_source), (part.prior, part.prior_source)):
            _, repo, kind, status, text = read_wi(notes, revision, wi, files)
            if (
                repo != args.repository
                or kind != "awi"
                or (wi == part.prior and status not in {"inbox", WI_STATE_PROCESSING})
                or lane_ci_fix_evidence.pinned(source, files).replace("\r\n", "\n") != text.replace("\r\n", "\n")
            ):
                raise ValueError(f"公開済み部分のWI原本が一致しない: {wi}")
            texts.append(text)
        consumer, prior = texts
        lines = part.check_conditions(consumer, prior)
        recorded = next(
            (line.removeprefix("- 実装commit: ").strip() for line in lines if line.startswith("- 実装commit: ")), ""
        )
        if not lane_deferred._matches_observation(prior, recorded):
            raise ValueError(f"先行の最新の観測再開記録が一致しない: {part.prior}")
        part.check_history(work, recorded)
        lane = part.check_plan(notes, revision, lane_ci_fix_evidence.pinned(part.plan, files), lines)
        directory = lane_report.reports_directory(args.record[0])
        pattern = f"{lane}-*-integrated.json"
        paths = set(directory.glob(pattern))
        if reports.setdefault(directory / pattern, paths) != paths:
            raise ValueError(f"照合中に前便の報告が変わった: {lane}")
        for path in paths:
            data = files.setdefault(path, path.read_bytes())
            report = lane_report.LaneReport.model_validate_json(data)
            if report.lane_id != lane:
                raise ValueError(f"前便のレーンが一致しない: {path}")
            outcome = report.outcome
            if outcome is None:
                raise ValueError(f"前便の統合結果がない: {path}")
            if (
                part.prior in outcome.adopted
                or part.prior in outcome.rejected
                or any(row.awi == part.prior for row in outcome.deferred)
                or report.integrated_head == part.integrated
            ) and (
                report.integrated_head != part.integrated
                or lane_ci_fix_evidence.prior_deferred(work, args.base, data.decode()).get(part.prior) != recorded
            ):
                raise ValueError(f"前便と観測再開記録が一致しない: {path}")
        parts[edge] = part
    return parts


def check_dependencies(
    work: pathlib.Path,
    repository: str,
    base: str,
    names: list[str],
    included: set[str],
    corrections: set[str],
    previous: dict[str, str],
    repaired: set[str],
    notes: pathlib.Path,
    revision: str,
    parts: dict[tuple[str, str], PublishedPart],
    files: dict[pathlib.Path, bytes],
    returned: dict[str, set[str]] | None = None,
    partial_continues: set[str] | None = None,
) -> list[str]:
    used: set[tuple[str, str]] = set()
    visiting: set[str] = set()
    checked: set[tuple[str, bool, str | None, bool]] = set()
    selected = set(names)
    returned_map = returned or {}
    partial_set = partial_continues or set()
    if included - selected:
        raise ValueError(
            f"公開差分に別のWIが含まれる: {', '.join(sorted(included - selected))}。"
            "WI: trailerのWIを修正レーンの割当へ足し（atk lane create --wiで既存の割当を含めて再実行）、"
            "延期か採用として統合入力へ載せてから照合し直す"
        )

    def visit(wi: str, *, repair: bool, parent: str = "", observation: bool = False) -> None:
        if wi in visiting:
            raise ValueError(f"先行WIに循環がある: {wi}")
        edge = parent, wi
        part = parts.get(edge) if not observation and not repair and wi not in selected else None
        key = wi, repair, parent if part else None, observation
        if key in checked:
            return
        visiting.add(wi)
        data, repo, kind, status, text = read_wi(notes, revision, wi, files if parts or wi in corrections else None)
        if kind is None:
            raise ValueError(f"WIの種別を確認できない: {wi}")
        if wi in selected and repo != repository:
            raise ValueError(f"公開対象のWIの対象リポジトリが異なる: {wi}")
        if part:
            used.add(edge)
        elif observation:
            # 観測だけの枝でも循環と原本の欠落は検出する。  pyfltr: allow-comment
            pass
        elif wi in repaired or (repair and wi not in selected and status == WI_STATE_PROCESSING):
            if (
                wi not in previous
                or kind != "awi"
                or repo != repository
                or status != WI_STATE_PROCESSING
                or not lane_deferred._matches_observation(text, previous[wi])
            ):
                raise ValueError(f"前便の延期と最新の観測再開記録が一致しない: {wi}")
        elif (
            wi in returned_map
            and status in {WI_STATE_INBOX, WI_STATE_HOLD}
            and wi in selected
            and wi in included
            or wi in partial_set
            and status in {WI_STATE_PROCESSING, WI_STATE_INBOX}
            and wi in selected
            and wi in included
        ):
            pass
        elif status not in {"adopted", "rejected"} and not (status == "processing" and wi in selected and wi in included):
            if status in {WI_STATE_INBOX, WI_STATE_HOLD} and wi in selected and wi in included:
                raise ValueError(
                    f"WIが終了済みまたは今回の候補に含まれることを確認できない: {wi}。"
                    "上流待ちで差し戻す場合は、統合の受理の後ではなく統合のmanifestのcommandsに"
                    "`atk wi set-dependencies <WI> --add <上流WI>`と`atk wi return-to-inbox <WI>`を置いて最終化する"
                )
            raise ValueError(f"WIが終了済みまたは今回の候補に含まれることを確認できない: {wi}")
        dependencies = data.get("depends_on", [])
        schedule = data.get("schedule")
        if "depends_on" not in data and isinstance(schedule, dict) and schedule.get("dependency"):
            raise ValueError(f"旧形式の先行条件を公開前に確定できない: {wi}")
        if not isinstance(dependencies, list) or not all(isinstance(name, str) for name in dependencies):
            raise ValueError(f"WIの先行集合が不正: {wi}")
        if part and not set(part.observation_only) <= set(dependencies):
            raise ValueError(f"観測だけに使う依存が先行の原本にない: {wi}")
        returned_deps = returned_map.get(wi, set())
        for name in dependencies:
            visit(
                name,
                repair=repair or name in repaired,
                parent=wi,
                observation=observation or (part is not None and name in part.observation_only) or (name in returned_deps),
            )

        if wi in corrections and (kind != "awi" or status != WI_STATE_ADOPTED):
            raise ValueError(f"公開対象の修正元が採用済みAWIではない: {wi}")
        if not observation and (wi not in selected or wi in corrections) and kind == "awi" and status == WI_STATE_ADOPTED:
            commits = _adopted_commits(wi, text)
            if wi in corrections and not commits:
                raise ValueError(f"修正元AWIの対応commitがない: {wi}")
            if repo == repository:
                for oid in commits:
                    if not re.fullmatch(r"[0-9a-f]{7,64}", oid) or not lane_records.is_ancestor(work, oid, base):
                        raise ValueError(f"採用済みWIの反映を公開先の基点で確認できない: {wi} ({oid})")
        visiting.remove(wi)
        checked.add(key)

    for wi in names:
        visit(wi, repair=wi in repaired)
    if parts.keys() != used:
        raise ValueError("今回の通常の依存関係にない公開済み部分が指定された")
    return sorted({wi for wi, _, _, observation in checked if not observation} - selected)
