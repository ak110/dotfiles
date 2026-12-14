from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import pathlib
import re
import subprocess
import sys
from collections.abc import Container, Sequence
from typing import Any

import pydantic

from agent_toolkit._atk import lane_integration_input, lane_records, lane_report
from agent_toolkit._atk.lane_published_part import PublishedPart
from agent_toolkit._atk.outcome import report_failure
from agent_toolkit._atk.wi import entries, observation_record
from agent_toolkit._atk.wi.constants import (
    OBSERVATION_ONLY_RESUME_LINE,
    WI_STATE_ADOPTED,
    WI_STATE_PROCESSING,
    WI_STATE_REJECTED,
)
from agent_toolkit._atk.wi.entry_text import parse_frontmatter
from agent_toolkit._common.markdown_headings import top_level_atx_headings
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._git import command as git_command
from agent_toolkit._git import remote as git_remote
from agent_toolkit._plan import locations

_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _read_wi(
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


class _Fix(pydantic.BaseModel, extra="forbid", strict=True):
    commit: lane_report.GitOid
    cause: lane_report.GitOid
    jobs: list[lane_report.Text]
    clause: lane_report.Text
    wis: list[lane_report.Text]


class _Evidence(pydantic.BaseModel, extra="forbid", strict=True):
    lane: str
    repository: str
    ref: str
    base: lane_report.GitOid
    head: lane_report.GitOid
    run: lane_report.Text
    remote: str
    prior: str
    analysis: str
    contract: str
    review: str
    fixes: list[_Fix]


def _pinned(source: str, files: dict[pathlib.Path, bytes]) -> str:
    digest, _, name = source.partition(":")
    path = pathlib.Path(name)
    if not path.is_absolute():
        raise ValueError(f"証拠はSHA256:絶対パスで指定する: {source}")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"証拠が固定した内容と異なる: {path}")
    if files.setdefault(path, data) != data:
        raise ValueError(f"照合中に証拠が変わった: {path}")
    return data.decode("utf-8")


def _prior_deferred(work: pathlib.Path, base: str, source: str) -> dict[str, str]:
    report = lane_report.LaneReport.model_validate_json(source)
    head = report.integrated_head
    outcome = report.outcome
    if (
        report.phase != "integrated"
        or lane_report.field_problems(report)
        or outcome is None
        or head is None
        or not lane_records.is_ancestor(work, head, base)
    ):
        raise ValueError(f"前便の統合を公開先の基点で確認できない: {head}")
    prior = {}
    for item in outcome.deferred:
        if (
            item.awi in prior
            or item.awi in outcome.adopted
            or item.awi in outcome.rejected
            or not _OID.fullmatch(item.commit)
            or not lane_records.is_ancestor(work, item.commit, head)
        ):
            raise ValueError(f"前便の延期記録が統合と一致しない: {item.awi}")
        prior[item.awi] = item.commit
    return prior


def _review_start(work: pathlib.Path, base: str, start: str, head: str, intervals: dict[tuple[str, str], set[str]]) -> None:
    """CI入力の後、修正の検証済み基点までに入った別レーンの変更を照合する。  pyfltr: allow-comment"""
    if start == base:
        return
    if not lane_records.is_ancestor(work, base, start):
        raise ValueError(f"レビュー開始時点がCI入力を含まない: {base}..{start}")

    def paths(before: str, after: str) -> set[str]:
        return set(lane_records.git(work, "diff", "--no-renames", "--name-only", before, after).splitlines())

    between = set(lane_records.git(work, "rev-list", f"{base}..{start}").splitlines())
    remaining = between.copy()
    repaired = paths(start, head)
    for (left, right), commits in intervals.items():
        if right not in between or not lane_records.is_ancestor(work, base, left):
            continue
        if overlap := repaired & paths(left, right):
            raise ValueError(f"レビュー開始前の統合と修正の対象が重なる: {left}..{right} {sorted(overlap)}")
        remaining.difference_update(commits)
    if remaining:
        raise ValueError(f"レビュー開始までの最終化を確認できない: {base}..{start} {sorted(remaining)}")


def _ci_fixes(
    work: pathlib.Path,
    evidence: _Evidence,
    files: dict[pathlib.Path, bytes],
    sent: set[str],
    trailers: dict[str, set[str]],
    start: str,
    intervals: dict[tuple[str, str], set[str]],
) -> dict[str, str]:
    # 原本の意味と認可は起動元が照合する。固定した対応から今回の対象だけを復元する。  pyfltr: allow-comment
    base, head = evidence.base, evidence.head
    remote = _pinned(evidence.remote, files)
    prior = _prior_deferred(work, base, _pinned(evidence.prior, files))
    analysis = _pinned(evidence.analysis, files)
    contract = _pinned(evidence.contract, files)
    review = _pinned(evidence.review, files).splitlines()
    if (
        remote.split() != [base, evidence.ref]
        or base not in analysis
        or not re.search(rf"\brun {re.escape(evidence.run)}\b", analysis)
        or not re.search(r"^修正認可根拠: [^\s]", analysis, re.M)
        or "failure" not in analysis
    ):
        raise ValueError(f"送信記録とCIの入力・runが一致しない: {base} / {evidence.run}")
    _review_start(work, base, start, head, intervals)
    if not {f"レビュー開始時点: {start}", f"レビューHEAD: {head}", "状態: completed", "未解決の指摘数: 0"} <= set(review):
        raise ValueError(
            f"CI修正の独立コンテキストレビューを確認できない: {start}..{head}。"
            f"レビュー記録に「レビュー開始時点: {start}」（修正レーンのverified_base）・「レビューHEAD: {head}」"
            "（integrated_head）・「状態: completed」・「未解決の指摘数: 0」の各行が要る"
        )
    commits = [fix.commit for fix in evidence.fixes]
    if len(set(commits)) != len(commits) or set(commits) != sent:
        raise ValueError(f"CI修正の対応に重複か過不足がある: {head} {sorted(sent ^ set(commits))}")
    for fix in evidence.fixes:
        oid = fix.commit
        names = set(fix.wis)
        declared = {wi for wi, oids in trailers.items() if oid in oids}
        if not names or len(names) != len(fix.wis) or (declared and declared != names):
            raise ValueError(f"CI修正のWIとtrailerの対応が不正: {oid} {fix.wis}")
        if (
            not fix.jobs
            or not all(re.search(rf"(?<![0-9]){re.escape(job)}(?![0-9])", analysis) for job in fix.jobs)
            or fix.cause not in analysis
            or not lane_records.is_ancestor(work, fix.cause, base)
        ):
            raise ValueError(f"CI失敗のjob・原因commitを確認できない: {oid} {fix.cause}")
        sources = re.findall(rf"^## {re.escape(fix.clause)}\n((?:(?!^## ).)*)", contract, re.M | re.S)
        verdicts = [line for line in review if line.startswith(f"{fix.clause}: 達成")]
        changed = lane_records.git(work, "diff-tree", "--no-commit-id", "--name-only", "-r", oid).splitlines()
        if (
            len(sources) != 1
            or not re.search(rf"(?<![0-9]){re.escape(evidence.run)}(?![0-9])", sources[0])
            or set(re.findall(r"\d{8}-\d{6}-\d{3}\.md", sources[0])) != names
            or len(verdicts) != 1
            or not any(path in verdicts[0] for path in changed)
        ):
            raise ValueError(f"CI修正の差分とレビュー条項の対応が不正: {oid} {fix.clause} {fix.wis}")
        for wi in fix.wis:
            if wi not in prior:
                raise ValueError(
                    f"CI修正元が前便の延期にない: {wi}（前便の延期: {', '.join(sorted(prior)) or 'なし'}）。"
                    "--ci-fixは前便で延期したWIの修正だけを照合する。採用済みWIのCI修正は--ci-fixを使わず、"
                    "CI失敗のAWIを修正レーンの割当へ足して延期として統合する"
                )

    return prior


def _observed_commit(text: str) -> str | None:
    """最新の観測再開記録が反映後の観測だけを残すとき、その実装commitを返す。  pyfltr: allow-comment"""
    lines = observation_record.latest_lines(text) or []
    mode = next((line.rstrip() for line in lines if line.strip()), "")
    prefix = "- 実装commit: "
    oids = [line.removeprefix(prefix).strip() for line in lines if line.startswith(prefix)]
    return oids[0] if mode == OBSERVATION_ONLY_RESUME_LINE and len(oids) == 1 else None


def _matches_observation(text: str, commit: str) -> bool:
    return _observed_commit(text) == commit


def deferred_commit(
    row: dict[str, Any], assigned: Container[str], entry: tuple[str, str | None, str, str], repository: str | None
) -> str | None:
    """延期WI（`processing`のまま公開する延期adoptのAWI）なら、最新の観測再開記録の実装commitを返す。

    延期WIは、割当内でmanifestの行が`commands: []`、同じリポジトリの`processing`のAWIで、
    最新の観測再開記録が反映後の観測だけを残すWIとする。`entry`は対象repo・種別・状態・本文。
    公開前検査（当回の統合報告の延期分との照合）と統合前のtrailer照合が同じ定義を使う。  pyfltr: allow-comment
    """
    repo, kind, state, text = entry
    if row["name"] not in assigned or row["commands"] or repo != repository or kind != "awi" or state != WI_STATE_PROCESSING:
        return None
    return _observed_commit(text)


def observed_deferred_wis(
    manifest: dict[str, Any], assigned: Container[str], tree: pathlib.Path, reviewed: str
) -> dict[str, tuple[str, str]]:
    """最新の観測再開記録の実装commitが承認HEADに含まれる延期の候補を、WI名から（状態、実装commit）で返す。

    割当内で`commands: []`の行、同じリポジトリのAWIで、最新の観測再開記録が反映後の観測だけを残すWIを対象とし、
    採用・不採用で終えたWIを除き、状態は問わない（`processing`でない候補を統合前に拒否するため）。
    原本の無いWIは含めない。  pyfltr: allow-comment
    """
    rows = {row["name"]: row for row in manifest["wis"] if row["name"] in assigned and not row["commands"]}
    notes = locations.private_notes_root()
    if not rows or not notes.is_dir():
        return {}
    found, _ = entries.read_named_entries(notes, [(name, name) for name in rows], target_repo=None)
    if not found:
        return {}
    repository = git_remote.resolve_repo_identifier(str(tree))
    result = {}
    for path, repo, text, state, kind in found:
        # 採用・不採用で終えたWIは延期にならないため、候補に含めない。  pyfltr: allow-comment
        if repo != repository or kind != "awi" or state in {WI_STATE_ADOPTED, WI_STATE_REJECTED}:
            continue
        commit = _observed_commit(text)
        if commit is None or not _OID.fullmatch(commit):
            continue
        # 記録の実装commitが作業ツリーのリポジトリに無ければ、承認HEADに含まれないと判定する。  pyfltr: allow-comment
        known = git_command.run(["cat-file", "-e", f"{commit}^{{commit}}"], tree, capture_output=True, check=False)
        if known.returncode == 0 and lane_records.is_ancestor(tree, commit, reviewed):
            result[path.name] = (state, commit)
    return result


def integrating_deferred_wis(
    manifest: dict[str, Any],
    assigned: Container[str],
    tree: pathlib.Path,
    target_head: str,
    reviewed: str,
    published: str | None,
) -> set[str]:
    """統合前に、実装commitが承認HEADの統合範囲（統合先HEAD..承認HEAD）にある延期WIを返す。

    統合の時点では統合報告が無いため、WIの現在の原本で`deferred_commit`と同じ条件を判定する。
    未公開の延期の候補が`processing`でなければ、統合後の報告（`deferred_commit`）で拒否される前に、ここで拒否する。
    実装commitが公開済み（`published`は統合先branchの取得済み追跡refの先端）の候補は、冷却待ちでinboxへ戻した実装済みのWIなど
    今回の公開の延期ではないため、状態を問わない。未送信の前回分へ追加統合する延期は統合先にあっても未公開のため、拒否の対象に残す。
    原本の無いWIは延期WIと確定できないため含めない。  pyfltr: allow-comment
    """
    candidates = {
        name: (state, commit)
        for name, (state, commit) in observed_deferred_wis(manifest, assigned, tree, reviewed).items()
        if published is None or not lane_records.is_ancestor(tree, commit, published)
    }
    if idle := sorted(f"{name}（状態 {state}）" for name, (state, _) in candidates.items() if state != WI_STATE_PROCESSING):
        raise ValueError(
            "反映後の観測の再開記録を持ち、実装commitが承認HEADに含まれ未公開の延期の候補がprocessingでない: "
            + "、".join(idle)
            + "。延期として統合するなら`atk wi start-processing <ファイル名>`でprocessingにしてから"
            "同じlane integrateを再実行する。"
            "延期しないなら統合入力のmanifestから行を外す"
        )
    return {name for name, (_, commit) in candidates.items() if not lane_records.is_ancestor(tree, commit, target_head)}


def reported_deferred_problems(record: dict[str, Any], report: lane_report.LaneReport) -> list[str]:
    """`integrated`の報告の延期WIを公開前検査と同じ`deferred_commit`で照合し、WIごとの不一致を返す。

    公開担当の検査で初めて止まらないよう、報告の受理の時点でWIの現在の原本を照らす。
    所有登録に統合入力のmanifestが無い（手動統合を`--force`で整合させた）場合は、
    割当内の`commands: []`の行とみなす。  pyfltr: allow-comment
    """
    if report.phase != "integrated" or report.outcome is None or not report.outcome.deferred:
        return []
    integration = record.get("integration")
    state = integration.get("input") if isinstance(integration, dict) else None
    manifest = state.get("manifest") if isinstance(state, dict) else None
    assigned = set(record.get("wis") or [])
    if isinstance(manifest, dict):
        rows = {row["name"]: row for row in manifest["wis"]}
    else:
        rows = {item.awi: {"name": item.awi, "commands": []} for item in report.outcome.deferred}
        assigned |= set(rows)
    names = [item.awi for item in report.outcome.deferred]
    notes = locations.private_notes_root()
    found = []
    if notes.is_dir():
        found = entries.read_named_entries(notes, [(name, name) for name in names], target_repo=None)[0]
    texts = {path.name: (repo, kind, state, text) for path, repo, text, state, kind in found}
    repository = git_remote.resolve_repo_identifier(record["repo"])
    result = []
    for item in report.outcome.deferred:
        entry = texts.get(item.awi)
        if entry is None:
            result.append(f"{item.awi}: WIの原本をprivate-notesで見つけられない")
            continue
        row = rows.get(item.awi)
        if row is None or item.awi not in assigned or row["commands"]:
            result.append(f"{item.awi}: レーンの割当で統合入力のmanifestの行が`commands: []`ではない")
            continue
        if deferred_commit(row, assigned, entry, repository) == item.commit:
            continue
        repo, kind, state, text = entry
        lines = observation_record.latest_lines(text) or []
        mode = next((line.strip() for line in lines if line.strip()), "なし")
        oids = [line.removeprefix("- 実装commit: ").strip() for line in lines if line.startswith("- 実装commit: ")]
        result.append(
            f"{item.awi}: 対象repo {repo}（期待 {repository}）、種別 {kind}、状態 {state}、"
            f"最新の観測再開記録の再開区分「{mode}」（期待「{OBSERVATION_ONLY_RESUME_LINE}」）、"
            f"実装commit {', '.join(oids) or 'なし'}（期待 {item.commit}の1件）"
        )
    return result


def _published_parts(
    args: argparse.Namespace,
    work: pathlib.Path,
    notes: pathlib.Path,
    revision: str,
    files: dict[pathlib.Path, bytes],
    reports: dict[pathlib.Path, set[pathlib.Path]],
) -> dict[tuple[str, str], PublishedPart]:
    parts = {}
    for raw in args.published_part:
        part = PublishedPart.model_validate_json(_pinned(raw, files))
        edge = part.consumer, part.prior
        if edge in parts or part.base != args.base or part.candidate != args.candidate:
            raise ValueError(f"先行の対応が重複するか公開範囲が異なる: {edge}")
        texts = []
        for wi, source in ((part.consumer, part.consumer_source), (part.prior, part.prior_source)):
            _, repo, kind, status, text = _read_wi(notes, revision, wi, files)
            if (
                repo != args.repository
                or kind != "awi"
                or (wi == part.prior and status not in {"inbox", WI_STATE_PROCESSING})
                or _pinned(source, files).replace("\r\n", "\n") != text.replace("\r\n", "\n")
            ):
                raise ValueError(f"公開済み部分のWI原本が一致しない: {wi}")
            texts.append(text)
        consumer, prior = texts
        lines = part.check_conditions(consumer, prior)
        recorded = next(
            (line.removeprefix("- 実装commit: ").strip() for line in lines if line.startswith("- 実装commit: ")), ""
        )
        if not _matches_observation(prior, recorded):
            raise ValueError(f"先行の最新の観測再開記録が一致しない: {part.prior}")
        part.check_history(work, recorded)
        lane = part.check_plan(notes, revision, _pinned(part.plan, files), lines)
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
                or _prior_deferred(work, args.base, data.decode()).get(part.prior) != recorded
            ):
                raise ValueError(f"前便と観測再開記録が一致しない: {path}")
        parts[edge] = part
    return parts


def _check_dependencies(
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
) -> list[str]:
    used: set[tuple[str, str]] = set()
    visiting: set[str] = set()
    checked: set[tuple[str, bool, str | None, bool]] = set()
    selected = set(names)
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
        data, repo, kind, status, text = _read_wi(notes, revision, wi, files if parts or wi in corrections else None)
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
                or not _matches_observation(text, previous[wi])
            ):
                raise ValueError(f"前便の延期と最新の観測再開記録が一致しない: {wi}")
        elif status not in {"adopted", "rejected"} and not (status == "processing" and wi in selected and wi in included):
            raise ValueError(f"WIが終了済みまたは今回の候補に含まれることを確認できない: {wi}")
        dependencies = data.get("depends_on", [])
        schedule = data.get("schedule")
        if "depends_on" not in data and isinstance(schedule, dict) and schedule.get("dependency"):
            raise ValueError(f"旧形式の先行条件を公開前に確定できない: {wi}")
        if not isinstance(dependencies, list) or not all(isinstance(name, str) for name in dependencies):
            raise ValueError(f"WIの先行集合が不正: {wi}")
        if part and not set(part.observation_only) <= set(dependencies):
            raise ValueError(f"観測だけに使う依存が先行の原本にない: {wi}")
        for name in dependencies:
            visit(
                name,
                repair=repair or name in repaired,
                parent=wi,
                observation=observation or (part is not None and name in part.observation_only),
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


def _finalized(
    work: pathlib.Path, path: pathlib.Path, record: dict[str, Any], branch: str, candidate: str
) -> tuple[list[str], set[str]]:
    if "selection_file" not in record or record["selection_file"] is not None:
        raise ValueError("選定原本のある割当はpick-wi-checkで原本を照合する")
    if path != lane_records.find_lane(record["lane"], work).resolve():
        raise ValueError("公開先の正規の所有登録と一致しない")
    state = record.get("integration")
    if not isinstance(state, dict) or state.get("phase") != "finalized":
        raise ValueError(f"今回の統合が最終化されていない: {path}")
    saved = state["input"]
    if saved["branch"] != branch or pathlib.Path(saved["target"]).resolve() != work:
        raise ValueError("今回のGit統合の宛先が公開先と一致しない")
    head = state["integrated_head"]
    if not _OID.fullmatch(head) or not lane_records.is_ancestor(work, head, candidate):
        raise ValueError(f"候補OIDは最終化した統合結果を含まない: {path}")
    processed = lane_integration_input.processed_wis(saved["manifest"])
    if len(processed) != len(set(processed)) or not set(processed) <= set(record["wis"]):
        raise ValueError(f"当回のWI集合を所有登録から確定できない: {path}")
    no_merge = saved["no_merge"] is True
    if no_merge and not lane_records.is_ancestor(work, saved["reviewed_head"], head):
        raise ValueError(f"マージなし最終化の成果は統合済みではない: {path}")
    if no_merge:
        return processed, set()
    base = state["verified_base"]
    if not _OID.fullmatch(base) or not lane_records.is_ancestor(work, base, head):
        raise ValueError(f"統合時の検証済み基点と統合結果を照合できない: {path}")
    return processed, set(lane_records.git(work, "rev-list", f"{base}..{head}").splitlines())


def _carried_wis(
    work: pathlib.Path,
    path: pathlib.Path,
    processed: list[str],
    head: str,
    base: str,
    trailers: dict[str, set[str]],
    files: dict[pathlib.Path, bytes],
) -> set[str]:
    """当回の処置済みWIのうち、送信済みの前回までの統合が処置し、当回の送信範囲にtrailerがないWIを返す。

    統合の入力検査が重複を拒否する前に最終化した所有登録は、前回分を当回の処置済みWIに重ねている。
    それらを当回の公開集合から除き、延期WIの状態と所有登録は書き換えない。
    前回の処置は、同じレーンの統合報告のうち統合結果が公開先の基点に含まれるものの採否・延期で確かめる。

    pyfltr: allow-comment
    """
    candidates = {wi for wi in processed if not trailers.get(wi)}
    carried: set[str] = set()
    if not candidates:
        return carried
    for report_path in sorted(lane_report.reports_directory(path).glob(f"{path.stem}-*-integrated.json")):
        parsed = lane_report.parse_report_name(report_path)
        if parsed is None or parsed[0] != path.stem:
            continue
        report = lane_report.LaneReport.model_validate_json(files.setdefault(report_path, report_path.read_bytes()))
        outcome = report.outcome
        previous = report.integrated_head
        if (
            report.lane_id != path.stem
            or outcome is None
            or not isinstance(previous, str)
            or previous == head
            or not _OID.fullmatch(previous)
            or not lane_records.is_ancestor(work, previous, base)
        ):
            continue
        carried |= candidates & {*outcome.adopted, *outcome.rejected, *(row.awi for row in outcome.deferred)}
    return carried


def _wi_commits(work: pathlib.Path, base: str, candidate: str) -> dict[str, set[str]]:
    log = lane_records.git(work, "log", "-z", "--format=%H%x00%(trailers:key=WI,valueonly)", f"{base}..{candidate}")
    fields = iter(log.removesuffix("\0").split("\0")) if log else iter(())
    result: dict[str, set[str]] = {}
    for oid, trailers in zip(fields, fields, strict=True):
        for wi in filter(None, trailers.splitlines()):
            result.setdefault(wi, set()).add(oid)
    return result


def _latest_integrated(path: pathlib.Path) -> tuple[pathlib.Path, bytes] | None:
    reports = {}
    for report in lane_report.reports_directory(path).glob(f"{path.stem}-*-integrated.json"):
        parsed = lane_report.parse_report_name(report)
        if parsed is not None and parsed[0] == path.stem:
            reports[parsed[1]] = report
    if not reports:
        return None
    latest = reports[max(reports)]
    return latest, latest.read_bytes()


def _deferred_wis(
    path: pathlib.Path,
    head: str,
    rows: dict[str, Any],
    assigned: set[str],
    evidence: tuple[pathlib.Path, bytes] | None,
    commits: set[str],
    trailers: dict[str, set[str]],
    notes: pathlib.Path,
    revision: str,
    repository: str,
) -> list[str]:
    if evidence is None:
        return []
    report = lane_report.LaneReport.model_validate_json(evidence[1])
    if report.integrated_head != head:
        return []
    if (
        report.lane_id != path.stem
        or report.phase != "integrated"
        or lane_report.field_problems(report)
        or report.outcome is None
    ):
        raise ValueError(f"当回の統合報告を確認できない: {evidence[0]}")
    result = []
    for item in report.outcome.deferred:
        wi = item.awi
        if (
            wi not in assigned
            or wi not in rows
            or rows[wi]["commands"]
            or wi in result
            or wi in report.outcome.adopted
            or wi in report.outcome.rejected
            or item.commit not in commits
            or not trailers.get(wi, set()) & commits
        ):
            raise ValueError(f"延期WIが実送信範囲内の当回の統合に帰属しない: {wi}")
        _, repo, kind, state, text = _read_wi(notes, revision, wi)
        if deferred_commit(rows[wi], assigned, (repo, kind, state, text), repository) != item.commit:
            raise ValueError(f"延期WIの状態・対象・最新の観測再開記録が当回の統合報告と一致しない: {wi}")
        result.append(wi)
    return result


def _correction_wis(
    work: pathlib.Path,
    record: dict[str, Any],
    rows: dict[str, Any],
    group: list[str],
    sent: set[str],
    trailers: dict[str, set[str]],
    base: str,
    foreign: set[str],
) -> list[str]:
    fixes = []
    for wi, row in rows.items():
        if wi in group or row["commands"] or not trailers.get(wi, set()) & sent:
            continue
        if wi not in record["wis"] or not trailers[wi] <= sent:
            raise ValueError(f"公開対象の修正が当回の割当に帰属しない: {wi}")
        fixes.append(wi)
    if fixes:
        attributed = {oid for wi in (*group, *fixes) for oid in trailers.get(wi, set())}
        if unknown := sent - attributed - foreign:
            state = record["integration"]
            span = f"{base}..{state['integrated_head']}"
            merges = lane_records.git(work, "rev-list", "--merges", span)
            if missing := unknown - set(merges.splitlines()):
                raise ValueError(f"公開対象の修正の出所をWI trailerで確認できない: {', '.join(sorted(missing))}")
    return fixes


def _check_origin(work: pathlib.Path, repository: str, branch: str) -> str:
    fetch = lane_records.git(work, "remote", "get-url", "--all", "origin").splitlines()
    push = lane_records.git(work, "remote", "get-url", "--push", "--all", "origin").splitlines()
    if not fetch or not push or {git_remote.normalize_remote_url(url) for url in (*fetch, *push)} != {repository}:
        raise ValueError("originの取得先と送信先が同じ公開先ではないため、取得済み追跡refを使えない")
    ref = f"refs/heads/{branch}"
    tracking = f"refs/remotes/origin/{branch}"
    source_refs: set[str] = set()
    excluded = False
    for spec in lane_records.git(work, "config", "--get-all", "remote.origin.fetch").splitlines():
        if spec.startswith("^"):
            excluded |= fnmatch.fnmatchcase(ref, spec[1:])
            continue
        source, _, destination = spec.removeprefix("+").partition(":")
        if destination == tracking:
            source_refs.add(source)
        elif "*" in destination:
            prefix, _, suffix = destination.partition("*")
            if tracking.startswith(prefix) and tracking.endswith(suffix) and len(tracking) >= len(prefix) + len(suffix):
                match = tracking[len(prefix) : len(tracking) - len(suffix)]
                source_refs.add(source.replace("*", match))
    if excluded or source_refs != {ref}:
        raise ValueError("originの同名branchを取得する追跡refとして確認できない")
    return tracking


def require_previous_publication(record: dict[str, Any], *, remaining_wis: Sequence[str] | None = None) -> None:
    """選定原本のないレーンの最終化記録は、送信する範囲の証明に使い終えてから置き換える。  pyfltr: allow-comment"""
    state = record.get("integration")
    if record.get("selection_file") is not None or not state or state["phase"] != "finalized":
        return
    saved = state["input"]
    if remaining_wis is not None and all(row["name"] in remaining_wis for row in saved["manifest"]["wis"]):
        return
    require_published(record["lane"], pathlib.Path(saved["target"]), saved["branch"], state["integrated_head"])


def published_head(work: pathlib.Path, branch: str) -> str | None:
    """統合先branchの取得済み追跡refの先端を返す。追跡refが無ければNoneを返す。  pyfltr: allow-comment"""
    result = git_command.run(
        ["rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}^{{commit}}"], work, capture_output=True, check=False
    )
    return (result.stdout.decode("utf-8").strip() or None) if result.returncode == 0 else None


def require_published(lane: str, work: pathlib.Path, branch: str, head: str) -> None:
    """統合先branchの取得済み追跡refが、レーンの前回の統合結果を含むことを確かめる。  pyfltr: allow-comment"""
    try:
        repository = git_remote.resolve_repo_identifier(str(work))
        if not repository:
            raise ValueError("公開先を確認できない")
        tracking = _check_origin(work, repository, branch)
        published = lane_records.git(work, "rev-parse", "--verify", tracking)
        if not lane_records.is_ancestor(work, head, published):
            raise ValueError(f"{tracking}が前回の統合結果を含まない")
    except ValueError as error:
        raise ActionableError(
            f"{lane}の前回の統合先 {work} {branch} {head} の送信を確認できない: {error}",
            next_action=(
                "前回分を先に送信して追跡refを更新するか、集約するレーンの組み合わせを変える。"
                "未送信の前回分を補うcommit（WI: trailerの補正など）は、統合先が前回の統合結果から進んでいなければ、"
                "その子孫を--reviewed-headに渡したatk lane integrateで追加統合できる"
            ),
        ) from error


def check(args: argparse.Namespace) -> dict[str, Any]:
    work = args.work_dir.resolve(strict=True)
    paths = [raw.resolve(strict=True) for raw in args.record]
    records = {path: lane_report.read_record(path) for path in paths}
    if len(records) != len(paths):
        raise ValueError("同じ所有登録を重ねて指定できない")
    repository = args.repository
    tracking = _check_origin(work, repository, args.branch)
    ref = f"refs/heads/{args.branch}"
    if lane_records.git(work, "symbolic-ref", "HEAD") != ref:
        raise ValueError(f"公開先branchの作業ツリーを指定する: {ref}")
    if not _OID.fullmatch(args.candidate) or lane_records.git(work, "rev-parse", ref) != args.candidate:
        raise ValueError("公開先branchの先端が検収候補と一致しない")
    if not _OID.fullmatch(args.base) or lane_records.git(work, "rev-parse", "--verify", tracking) != args.base:
        raise ValueError("公開先の基点が取得済み追跡refと一致しない")
    if args.base == args.candidate or not lane_records.is_ancestor(work, args.base, args.candidate):
        raise ValueError("候補は公開先の基点から進んだ統合結果ではない")

    publication: list[str] = []
    excluded: set[str] = set()
    covered: set[str] = set()
    corrections: set[str] = set()
    notes = locations.private_notes_root()
    revision = lane_records.git(notes, "rev-parse", "HEAD")
    files: dict[pathlib.Path, bytes] = {}
    proofs = {}
    previous: dict[str, str] = {}
    repaired: set[str] = set()
    for source in args.ci_fix:
        proof = _Evidence.model_validate_json(_pinned(source, files))
        if (
            proof.lane in proofs
            or proof.repository != repository
            or proof.ref != ref
            or proof.base != args.base
            or not any(record["lane"] == proof.lane for record in records.values())
        ):
            raise ValueError(f"CI修正の割当・送信先・基点が一致しない: {proof.lane}")
        proofs[proof.lane] = proof
    reports = {}
    outgoing = set(lane_records.git(work, "rev-list", f"{args.base}..{args.candidate}").splitlines())
    trailers = _wi_commits(work, args.base, args.candidate)
    finalized = {path: _finalized(work, path, record, args.branch, args.candidate) for path, record in records.items()}
    intervals = {}
    contributions = {}
    for path, (_, commits) in finalized.items():
        state = records[path]["integration"]
        if commits:
            intervals[state["verified_base"], state["integrated_head"]] = commits
        contributions[path] = commits & outgoing
        if state["input"]["no_merge"]:
            # pyfltr: allow-comment 参加レーンの承認先端は修正の帰属だけを示す。集約全体の証明には加えない。
            span = f"{args.base}..{state['input']['reviewed_head']}"
            contributions[path] = set(lane_records.git(work, "rev-list", span).splitlines())
    for path, record in records.items():
        processed, commits = finalized[path]
        state = record["integration"]
        rows = {row["name"]: row for row in state["input"]["manifest"]["wis"]}
        if carried := _carried_wis(work, path, processed, state["integrated_head"], args.base, trailers, files):
            processed = [wi for wi in processed if wi not in carried]
            excluded.update(carried)
        group = list(processed)
        sent = commits & outgoing
        contribution = contributions[path]
        # pyfltr: allow-comment 自分の寄与を包む代表の範囲は除き、集約した他レーンの寄与を修正の出所の候補から外す。
        foreign = set().union(*(other for key, other in contributions.items() if key != path and not contribution <= other))
        proof = proofs.get(record["lane"])
        if proof is not None:
            if not sent or processed or state["integrated_head"] != proof.head:
                raise ValueError(
                    f"CI修正の最終化範囲が一致しない: {path}（所有登録のintegrated_head {state['integrated_head']}、"
                    f"--ci-fixのhead {proof.head}、送信範囲の修正commit {len(sent)}件、処置済みWI {len(processed)}件）。"
                    "headには所有登録のintegrated_headを渡し、修正だけの統合（処置済みWIなし）であることを確かめる"
                )
            reports[path] = evidence = _latest_integrated(path)
            if evidence is not None:
                report = lane_report.LaneReport.model_validate_json(evidence[1])
                if report.integrated_head == proof.head and (
                    report.lane_id != proof.lane
                    or report.phase != "integrated"
                    or report.outcome is None
                    or report.outcome.deferred
                    or report.outcome.adopted
                    or report.outcome.rejected
                ):
                    raise ValueError(f"CI修正だけの統合と当回の報告が一致しない: {path}")
            prior = _ci_fixes(work, proof, files, sent, trailers, state["verified_base"], intervals)
            for name, commit in prior.items():
                if previous.setdefault(name, commit) != commit:
                    raise ValueError(f"前便の延期記録が競合する: {name}")
            targets = {name for fix in proof.fixes for name in fix.wis}
            for name in targets:
                if name not in rows or rows[name]["commands"] or name not in record["wis"]:
                    raise ValueError(f"CI修正が当回の未処置の割当に帰属しない: {name}")
            repaired.update(targets)
            group.extend(name for name in rows if name in targets)
        elif contribution and (
            not processed or any(trailers.get(wi, set()) & contribution for wi in rows.keys() - set(processed))
        ):
            reports[path] = evidence = _latest_integrated(path)
            deferred = _deferred_wis(
                path,
                state["integrated_head"],
                rows,
                set(record["wis"]),
                evidence,
                contribution & outgoing,
                trailers,
                notes,
                revision,
                repository,
            )
            group.extend(wi for wi in deferred if wi not in processed)
            fixes = _correction_wis(work, record, rows, group, contribution, trailers, args.base, foreign)
            corrections.update(fixes)
            group.extend(fixes)
        if not group and (not contribution or any(oids & contribution for oids in trailers.values())):
            raise ValueError(f"当回の公開対象を所有登録・延期報告・修正履歴から確定できない: {path}")
        publication.extend(group)
        covered.update(commits)
    if len(publication) != len(set(publication)) or len(args.wi) != len(publication) or set(publication) != set(args.wi):
        raise ValueError(f"公開対象のWI集合が今回の統合の公開集合と一致しない。各WIを1回指定する: {publication}")
    if unseen := outgoing - covered:
        raise ValueError(f"実送信範囲に最終化を証明できないcommitがある: {', '.join(sorted(unseen))}")
    prior_reports: dict[pathlib.Path, set[pathlib.Path]] = {}
    parts = _published_parts(args, work, notes, revision, files, prior_reports)
    requirements = _check_dependencies(
        work, repository, args.base, publication, set(trailers), corrections, previous, repaired, notes, revision, parts, files
    )
    _check_origin(work, repository, args.branch)
    if (
        any(value != lane_report.read_record(path) for path, value in records.items())
        or lane_records.git(work, "symbolic-ref", "HEAD") != ref
        or lane_records.git(work, "rev-parse", ref) != args.candidate
        or lane_records.git(work, "rev-parse", "--verify", tracking) != args.base
    ):
        raise ValueError("照合中に所有登録か公開先・追跡refの先端が変わった")
    for pattern, found in prior_reports.items():
        if set(pattern.parent.glob(pattern.name)) != found:
            raise ValueError("照合中に前便の統合報告が変わった")
    for path, data in files.items():
        if path.read_bytes() != data:
            raise ValueError(f"照合中に証拠が変わった: {path}")
    if any(evidence != _latest_integrated(path) for path, evidence in reports.items()):
        raise ValueError("照合中に当回の統合報告が変わった")
    if lane_records.git(notes, "rev-parse", "HEAD") != revision:
        raise ValueError("照合中にprivate-notesの先端が変わった")
    return {
        "repository": repository,
        "ref": ref,
        "base": args.base,
        "candidate": args.candidate,
        "wis": publication,
        "prerequisites": requirements,
        **({"carried_over": sorted(excluded)} if excluded else {}),
        **(
            {
                "observations": [
                    part.model_dump(include={"consumer", "prior", "remaining", "observation_only"}) for part in parts.values()
                ]
            }
            if parts
            else {}
        ),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="atk run-script check-lane-publication",
        description="選定原本なしのレーンの最終化結果と先行WIを照合し、公開に渡す固定候補をJSONで返す。push・同期は行わない。",
    )
    parser.add_argument(
        "--record",
        type=pathlib.Path,
        metavar="PATH",
        action="append",
        required=True,
        help="公開対象のレーンの正規の所有登録。複数の場合は全件を反復指定する",
    )
    parser.add_argument(
        "--ci-fix",
        action="append",
        default=[],
        metavar="SHA256:PATH",
        help="前便で延期した観測待ちAWIの修正だけを統合したレーンごとに、起動元が原本と照合して固定したJSONを指定する。"
        "前便で採用済みのWIのCI修正には使わず、CI失敗のAWIを修正レーンの割当へ足して延期として統合し、--ci-fixなしで照合する。"
        "各ファイルはSHA256の小文字16進値と絶対パスをコロンでつなぐ。"
        "JSONのキーはlane（修正レーンの割当識別子）、repository、ref（refs/heads/から）、"
        "base（CI入力。--baseと同じ公開先の追跡refの基点）、head（修正レーンの所有登録のintegrated_head。修正commit自体ではない）、"
        "run（文字列）、"
        "remote（送信確認のOIDとref）、prior（前便のintegrated報告）、analysis（CI記録）、contract（レビュー条項）、"
        "review（独立コンテキストレビュー結果。レビュー開始時点は修正レーンのverified_base、レビューHEADはhead）、fixes（修正ごとのcommit・causeの完全OID、jobsの文字列配列、clause（条項1など）、wisの配列を持つオブジェクトの配列）。"
        "remoteからreviewまでもSHA256:PATHで渡す。"
        "CI記録には入力OID・run 番号・failure・失敗job番号・原因の完全OIDと「修正認可根拠: 内容」を残す。"
        "レビュー条項は「## 条項1」のように節を分け、各節にrun番号とWI名、達成の行に変更パスを記す",
    )
    parser.add_argument(
        "--published-part",
        action="append",
        default=[],
        metavar="SHA256:PATH",
        help="公開済みの実装だけを使う依存ごとに固定したJSONを指定する。base、candidate、integratedは完全OID。"
        "consumer（後続）とprior（先行）はWI名、consumer_source・prior_source・plan（保存計画）はSHA256:絶対パス。"
        "uses・provided・remainingは後続、先行、最新の再開記録の該当箇所。reasonに残件を必要としない理由、"
        "observation_onlyに残件だけの依存名の配列、changesに利用する実装と文書のcommit（完全OID）・path・line（追加行）の配列を書く",
    )
    parser.add_argument("--work-dir", type=pathlib.Path, metavar="DIR", required=True, help="公開先branchの作業ツリー")
    parser.add_argument("--repository", required=True, help="認可を確認した公開先リポジトリの正規化済み識別子")
    parser.add_argument("--branch", required=True, help="今回の公開先branch")
    parser.add_argument("--base", required=True, help="取得済み公開先の追跡refが示す基点の完全OID")
    parser.add_argument("--candidate", required=True, help="固定する公開候補の完全OID")
    parser.add_argument(
        "--wi",
        action="append",
        required=True,
        help="今回の公開対象だけを1件ずつ指定する。--ci-fixのレーンは割当全体ではなくfixes[].wisの和集合。他レーンの公開分も加え、先行だけのWI（prerequisites）は含めない",
    )
    try:
        result = check(parser.parse_args(argv))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError) as error:
        report_failure(
            f"公開候補を渡せない: {error}",
            next_action=(
                "公開先・候補・先行の原本を確かめる。前便の観測待ちの修正は--ci-fixの対応を原本と照合し直す。延期分は当回の統合報告と対象AWIの最新の観測再開記録を確認する。"
                "記録やrefが変わったら入力を取り直す。選定原本のある割当はpick-wi-checkを使う"
            ),
        )
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
