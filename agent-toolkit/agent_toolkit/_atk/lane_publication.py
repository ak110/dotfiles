from __future__ import annotations

import argparse
import fnmatch
import json
import pathlib
import re
import subprocess
import sys
from collections.abc import Sequence
from typing import Any

from agent_toolkit._atk import (
    lane_ci_fix_evidence,
    lane_deferred,
    lane_integration_input,
    lane_publication_dependencies,
    lane_records,
    lane_report,
)
from agent_toolkit._atk.outcome import report_failure
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._git import command as git_command
from agent_toolkit._git import remote as git_remote
from agent_toolkit._plan import locations

_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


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
        _, repo, kind, state, text = lane_publication_dependencies.read_wi(notes, revision, wi)
        if lane_deferred.deferred_commit(rows[wi], assigned, (repo, kind, state, text), repository) != item.commit:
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
        # pyfltr: allow-comment 同じWIを処置した元のレーンのcommitは、集約した他レーンの寄与として帰属を確かめる。
        if wi not in record["wis"] or not trailers[wi] <= sent | foreign:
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


def _observe(work: pathlib.Path, ref: str) -> str | None:
    return git_remote.remote_ref_head(work, "origin", ref, timeout=lane_records.TIMEOUT)


def _destination(work: pathlib.Path, args: argparse.Namespace, ref: str, tracking: str) -> tuple[str, str | None]:
    """統合先と異なる送信先refを照会し、指定した観測と基点に結び付ける。  pyfltr: allow-comment

    既存のrefは照会した先端を基点とする。新規のrefは、統合先の取得済み追跡refの先端を基点とし、
    その基点が実リポジトリの統合先refに含まれることを確かめる。取得済みrefが無いだけでは不存在としない。
    """
    destination = f"refs/heads/{args.destination}"
    if destination == ref:
        raise ValueError("--destinationは統合先と異なるbranchを指定する。同じbranchへ送る時は--destinationを省く")
    expected = None if args.destination_absent else args.destination_head
    if expected is not None and not _OID.fullmatch(expected):
        raise ValueError("--destination-headは送信先の先端の完全OIDを指定する")
    observed = _observe(work, destination)
    if observed != expected:
        raise ValueError(
            f"送信先{destination}の照会結果が指定した観測と一致しない"
            f"（照会: {observed or '不存在'}、指定: {expected or '不存在'}）"
        )
    if not _OID.fullmatch(args.base):
        raise ValueError("基点は完全OIDで指定する")
    if observed is not None:
        if args.base != observed:
            raise ValueError("既存の送信先では、照会した先端を基点に指定する")
        return destination, observed
    if lane_records.git(work, "rev-parse", "--verify", tracking) != args.base:
        raise ValueError("新規の送信先では、統合先の取得済み追跡refの先端を基点に指定する")
    published = _observe(work, ref)
    if published is None or not lane_records.is_ancestor(work, args.base, published):
        raise ValueError(f"新規の送信先の基点が実リポジトリの{ref}に含まれることを確認できない")
    return destination, None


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
    sent_ref, observed = ref, None
    base_tip = lane_records.git(work, "rev-parse", "--verify", tracking)
    if args.destination is None:
        if not _OID.fullmatch(args.base) or lane_records.git(work, "rev-parse", "--verify", tracking) != args.base:
            raise ValueError("公開先の基点が取得済み追跡refと一致しない")
    else:
        sent_ref, observed = _destination(work, args, ref, tracking)
    if args.base == args.candidate or not lane_records.is_ancestor(work, args.base, args.candidate):
        raise ValueError("候補は公開先の基点から進んだ統合結果ではない")

    publication: list[str] = []
    owners: dict[str, list[pathlib.Path]] = {}
    repairs: dict[pathlib.Path, set[str]] = {}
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
        proof = lane_ci_fix_evidence.Evidence.model_validate_json(lane_ci_fix_evidence.pinned(source, files))
        if (
            proof.lane in proofs
            or proof.repository != repository
            or proof.ref != sent_ref
            or proof.base != args.base
            or not any(record["lane"] == proof.lane for record in records.values())
        ):
            raise ValueError(f"CI修正の割当・送信先・基点が一致しない: {proof.lane}")
        proofs[proof.lane] = proof
    reports = {}
    outgoing = set(lane_records.git(work, "rev-list", f"{args.base}..{args.candidate}").splitlines())
    trailers = lane_deferred.wi_commits(work, args.base, args.candidate)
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
        if commits:
            # pyfltr: allow-comment 参加レーンが代表の未公開commitから分岐しても、代表の第1親の系列は他レーンに数えない。
            span = f"{state['verified_base']}..{state['integrated_head']}"
            foreign -= set(lane_records.git(work, "rev-list", "--first-parent", span).splitlines())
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
            # pyfltr: allow-comment 代表として集約した他レーンの寄与と集約のmergeは、CI修正の過不足の照合から外す。
            merges = set(
                lane_records.git(work, "rev-list", "--merges", f"{args.base}..{state['integrated_head']}").splitlines()
            )
            own = sent - foreign - merges
            prior = lane_ci_fix_evidence.ci_fixes(work, proof, files, own, trailers, state["verified_base"], intervals)
            for name, commit in prior.items():
                if previous.setdefault(name, commit) != commit:
                    raise ValueError(f"前便の延期記録が競合する: {name}")
            targets = {name for fix in proof.fixes for name in fix.wis}
            for name in targets:
                if name not in rows or rows[name]["commands"] or name not in record["wis"]:
                    raise ValueError(f"CI修正が当回の未処置の割当に帰属しない: {name}")
            repaired.update(targets)
            repairs[path] = targets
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
            repairs[path] = repairs.get(path, set()) | set(fixes)
            group.extend(fixes)
        if not group and (not contribution or any(oids & contribution for oids in trailers.values())):
            raise ValueError(f"当回の公開対象を所有登録・延期報告・修正履歴から確定できない: {path}")
        publication.extend(group)
        owners.update({wi: [*owners.get(wi, []), path] for wi in group})
        covered.update(commits)
    for wi, holders in owners.items():
        # pyfltr: allow-comment 同じWIは、処置した元のレーンと修正として持つ割当（CI修正を含む）の2件だけ1件にまとめる。
        if len(holders) == 2 and sum(wi in repairs.get(holder, set()) for holder in holders) == 1:
            publication.remove(wi)
            # pyfltr: allow-comment 元のレーンが当回に処置するため、公開済みの採用への修正としては照合しない。
            corrections.discard(wi)
    if len(publication) != len(set(publication)) or len(args.wi) != len(publication) or set(publication) != set(args.wi):
        raise ValueError(f"公開対象のWI集合が今回の統合の公開集合と一致しない。各WIを1回指定する: {publication}")
    if unseen := outgoing - covered:
        raise ValueError(f"実送信範囲に最終化を証明できないcommitがある: {', '.join(sorted(unseen))}")
    prior_reports: dict[pathlib.Path, set[pathlib.Path]] = {}
    parts = lane_publication_dependencies.published_parts(args, work, notes, revision, files, prior_reports)
    requirements = lane_publication_dependencies.check_dependencies(
        work, repository, args.base, publication, set(trailers), corrections, previous, repaired, notes, revision, parts, files
    )
    _check_origin(work, repository, args.branch)
    if (
        any(value != lane_report.read_record(path) for path, value in records.items())
        or lane_records.git(work, "symbolic-ref", "HEAD") != ref
        or lane_records.git(work, "rev-parse", ref) != args.candidate
        or lane_records.git(work, "rev-parse", "--verify", tracking) != base_tip
        or (args.destination is not None and _observe(work, sent_ref) != observed)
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
        "ref": sent_ref,
        **({"integration_ref": ref, "destination_observed": observed} if args.destination is not None else {}),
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
    parser.add_argument(
        "--destination",
        help="統合先（--branch）と異なる同じリポジトリのbranchへ送る時の送信先branch。"
        "省くと--branchへ送る。指定時は--destination-headか--destination-absentで送信直前に観測した状態を渡す",
    )
    observed = parser.add_mutually_exclusive_group()
    observed.add_argument(
        "--destination-head", help="git ls-remoteで観測した既存の送信先の先端の完全OID（--baseにも同じ値を渡す）"
    )
    observed.add_argument(
        "--destination-absent",
        action="store_true",
        help="git ls-remoteで送信先が無いと確かめた時に指定する（--baseには統合先の取得済み追跡refの先端を渡す）",
    )
    parser.add_argument(
        "--base",
        required=True,
        help="取得済み公開先の追跡refが示す基点の完全OID。--destinationでは既存の送信先の先端か、新規なら統合先の追跡refの先端",
    )
    parser.add_argument("--candidate", required=True, help="固定する公開候補の完全OID")
    parser.add_argument(
        "--wi",
        action="append",
        required=True,
        help="今回の公開対象だけを1件ずつ指定する。--ci-fixのレーンは割当全体ではなくfixes[].wisの和集合。他レーンの公開分も加え、先行だけのWI（prerequisites）は含めない",
    )
    args = parser.parse_args(argv)
    if args.destination is not None and args.destination_head is None and not args.destination_absent:
        parser.error("--destinationには--destination-headか--destination-absentを指定する")
    if args.destination is None and (args.destination_head is not None or args.destination_absent):
        parser.error("--destination-head・--destination-absentは--destinationと指定する")
    try:
        result = check(args)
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
