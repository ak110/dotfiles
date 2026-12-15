"""CI修正の公開で、送信記録・CI分析・レビューの証拠と修正commitの対応を照合する。

`check-lane-publication`の`--ci-fix`の入力を扱い、`lane_publication.check`から呼ぶ。  pyfltr: allow-comment
"""

from __future__ import annotations

import hashlib
import pathlib
import re

import pydantic

from agent_toolkit._atk import lane_records, lane_report

_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


class _Fix(pydantic.BaseModel, extra="forbid", strict=True):
    commit: lane_report.GitOid
    cause: lane_report.GitOid
    jobs: list[lane_report.Text]
    clause: lane_report.Text
    wis: list[lane_report.Text]


class Evidence(pydantic.BaseModel, extra="forbid", strict=True):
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


def pinned(source: str, files: dict[pathlib.Path, bytes]) -> str:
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


def prior_deferred(work: pathlib.Path, base: str, source: str) -> dict[str, str]:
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


def ci_fixes(
    work: pathlib.Path,
    evidence: Evidence,
    files: dict[pathlib.Path, bytes],
    sent: set[str],
    trailers: dict[str, set[str]],
    start: str,
    intervals: dict[tuple[str, str], set[str]],
) -> dict[str, str]:
    # 原本の意味と認可は起動元が照合する。固定した対応から今回の対象だけを復元する。  pyfltr: allow-comment
    base, head = evidence.base, evidence.head
    remote = pinned(evidence.remote, files)
    prior = prior_deferred(work, base, pinned(evidence.prior, files))
    analysis = pinned(evidence.analysis, files)
    contract = pinned(evidence.contract, files)
    review = pinned(evidence.review, files).splitlines()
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
            f"レビュー記録に「レビュー開始時点: {start}」（未送信のCI修正のうち最初の統合のverified_base）・"
            f"「レビューHEAD: {head}」"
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
