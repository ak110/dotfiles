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


UNSENT_FINALIZATIONS = "unsent_finalizations"
"""所有登録で置き換えた未送信の最終化記録を古い順に持つ欄。公開前検査が照合する。  pyfltr: allow-comment"""


def _same_finalization(entry: dict[str, Any], state: dict[str, Any]) -> bool:
    """履歴の要素が同じ最終化（統合結果・検証済み基点・入力が一致する）の写しかを返す。  pyfltr: allow-comment"""
    keys = ("integrated_head", "verified_base")
    return all(entry.get(key) == state.get(key) for key in keys) and json.dumps(
        entry["input"], sort_keys=True, ensure_ascii=False
    ) == json.dumps(state["input"], sort_keys=True, ensure_ascii=False)


def _finalizations(work: pathlib.Path, path: pathlib.Path, record: dict[str, Any], base: str) -> list[dict[str, Any]]:
    """今回の最終化と、検査の基点に含まれない（未送信の）最終化の履歴を古い順に返す。  pyfltr: allow-comment"""
    if "selection_file" not in record or record["selection_file"] is not None:
        raise ValueError("選定原本のある割当はpick-wi-checkで原本を照合する")
    if path != lane_records.find_lane(record["lane"], work).resolve():
        raise ValueError("公開先の正規の所有登録と一致しない")
    history = record.get(UNSENT_FINALIZATIONS, [])
    if not isinstance(history, list) or not all(_movable(entry) is None for entry in history):
        raise ValueError(f"未送信の最終化の履歴を読めない: {path}")
    state = record.get("integration")
    current = []
    if isinstance(state, dict) and state.get("phase") == "finalized":
        # pyfltr: allow-comment 割当の変更で履歴へ写した今回の最終化は、写した時の割当とともに今回の側で照合する。
        copied = [entry for entry in history if _same_finalization(entry, state)]
        current = [dict(state, wis=sorted({*record["wis"], *(wi for entry in copied for wi in entry.get("wis", []))}))]
    entries = [
        entry
        for entry in history
        if not any(_same_finalization(entry, state) for state in current)
        and not lane_records.is_ancestor(work, entry["integrated_head"], base)
    ]
    if not current and not entries:
        raise ValueError(f"今回の統合が最終化されていない: {path}")
    return [*entries, *current]


def _worktree_identity(path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    """共通Gitディレクトリと、作業ツリー固有のGitディレクトリを返す。  pyfltr: allow-comment"""
    common_dir, git_dir = lane_records.git(
        path, "rev-parse", "--path-format=absolute", "--git-common-dir", "--absolute-git-dir"
    ).splitlines()
    admin = pathlib.Path(git_dir).resolve()
    if path != admin and pathlib.Path(lane_records.git(path, "rev-parse", "--show-toplevel")).resolve() != path:
        raise ValueError(f"作業ツリーのルートかGitディレクトリを指定する: {path}")
    return pathlib.Path(common_dir).resolve(), admin


def _same_worktree(left: pathlib.Path, right: pathlib.Path) -> bool:
    try:
        left, right = left.resolve(), right.resolve()
        return left == right or _worktree_identity(left) == _worktree_identity(right)
    except OSError, ValueError, subprocess.TimeoutExpired:
        return False


def _finalized(
    work: pathlib.Path, path: pathlib.Path, state: dict[str, Any], assigned: set[str], branch: str, candidate: str
) -> tuple[list[str], set[str]]:
    saved = state.get("input")
    if not isinstance(saved, dict):
        raise ValueError(f"最終化記録に統合入力（input）が無い: {path}")
    if saved["branch"] != branch or not _same_worktree(pathlib.Path(saved["target"]), work):
        raise ValueError("今回のGit統合の宛先が公開先と一致しない")
    head = state["integrated_head"]
    if not _OID.fullmatch(head) or not lane_records.is_ancestor(work, head, candidate):
        raise ValueError(f"候補OIDは最終化した統合結果を含まない: {path}")
    processed = lane_integration_input.processed_wis(saved["manifest"])
    if len(processed) != len(set(processed)) or not set(processed) <= assigned:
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


def _merged_rows(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """各最終化のmanifestの行を合わせる。いずれかの最終化で処置した行を優先する。  pyfltr: allow-comment"""
    rows: dict[str, Any] = {}
    for entry in entries:
        for row in entry["input"]["manifest"]["wis"]:
            if row["commands"] or row["name"] not in rows:
                rows[row["name"]] = row
    return rows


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


def _integrated_for(path: pathlib.Path, head: str, files: dict[pathlib.Path, bytes]) -> tuple[pathlib.Path, bytes] | None:
    """未送信の最終化の履歴について、その統合結果を報告した最新の統合報告を返す。  pyfltr: allow-comment"""
    found = {}
    for report in lane_report.reports_directory(path).glob(f"{path.stem}-*-integrated.json"):
        parsed = lane_report.parse_report_name(report)
        if parsed is None or parsed[0] != path.stem:
            continue
        data = files.setdefault(report, report.read_bytes())
        if lane_report.LaneReport.model_validate_json(data).integrated_head == head:
            found[parsed[1]] = report, data
    return found[max(found)] if found else None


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
    skip: set[str] | frozenset[str] = frozenset(),
) -> list[str]:
    """統合報告の延期WIを、同じ最終化の範囲と最新の観測再開記録で照合して返す。

    `skip`は、より新しい最終化で処置・延期を照合済みのWIで、古い最終化の報告からは照合しない。
    pyfltr: allow-comment
    """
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
        if wi in skip:
            continue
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
    assigned: set[str],
    head: str,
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
        if wi not in assigned or not trailers[wi] <= sent | foreign:
            raise ValueError(f"公開対象の修正が当回の割当に帰属しない: {wi}")
        fixes.append(wi)
    if fixes:
        attributed = {oid for wi in (*group, *fixes) for oid in trailers.get(wi, set())}
        if unknown := sent - attributed - foreign:
            span = f"{base}..{head}"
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


def _movable(entry: Any) -> str | None:
    """最終化記録を未送信の履歴として照合に使えるかを確かめ、使えない理由を返す。  pyfltr: allow-comment"""
    saved = entry.get("input") if isinstance(entry, dict) else None
    manifest = saved.get("manifest") if isinstance(saved, dict) else None
    if (
        not isinstance(saved, dict)
        or not isinstance(manifest, dict)
        or not isinstance(manifest.get("wis"), list)
        or not all(isinstance(row, dict) and isinstance(row.get("commands"), list) for row in manifest["wis"])
        or not isinstance(saved.get("target"), str)
        or not isinstance(saved.get("branch"), str)
        or not isinstance(saved.get("no_merge"), bool)
        or not _OID.fullmatch(str(entry.get("integrated_head")))
        or not (saved["no_merge"] or _OID.fullmatch(str(entry.get("verified_base"))))
    ):
        return "前回の最終化記録を読めない"
    if not isinstance(entry.get("wis", []), list):
        return "前回の最終化記録の割当を読めない"
    return None


def retain_unsent_finalization(
    record: dict[str, Any],
    *,
    target: pathlib.Path | None = None,
    branch: str | None = None,
    remaining_wis: Sequence[str] | None = None,
    selected: bool = False,
) -> bool:
    """選定原本のないレーンの未送信の最終化記録を、置き換える前に所有登録の履歴へ移す。

    最終化記録は送信する範囲の証明に使うため、未送信のまま次の統合や割当の変更で失わないよう、
    `UNSENT_FINALIZATIONS`へ移して公開前検査の照合に残す。送信済みか、割当の変更が証明に使うWIを
    外さない場合は移さない。移せない（記録が読めない、今回の宛先の統合先・branchが前回と異なる、
    `selected`で選定原本のある割当へ切り替え、公開前検査が履歴を読まなくなる）場合だけ、
    前回分の送信を求めて拒否する。移した場合に`True`を返す。所有登録の保存は呼び出し側が行う。

    pyfltr: allow-comment
    """
    state = record.get("integration")
    if record.get("selection_file") is not None or not state or state.get("phase") != "finalized":
        return False
    saved = state.get("input") or {}
    rows = (saved.get("manifest") or {}).get("wis") or []
    if remaining_wis is not None and all(row.get("name") in remaining_wis for row in rows):
        return False
    problem = _movable(state)
    if problem is None and (
        (target is not None and not _same_worktree(pathlib.Path(saved["target"]), target))
        or (branch is not None and saved["branch"] != branch)
    ):
        problem = f"今回の宛先（{target} {branch}）が前回の統合先（{saved['target']} {saved['branch']}）と異なる"
    if problem is None and selected:
        problem = "選定原本のある割当へ切り替えると、公開前検査が前回分を照合できない"
    work = pathlib.Path(saved.get("target") or record["repo"])
    branch, head = saved.get("branch") or record["base_branch"], str(state.get("integrated_head"))
    unsent = unpublished_reason(work, branch, head)
    if unsent is None:
        return False
    if problem is not None:
        raise ActionableError(
            f"{record['lane']}の前回の統合先 {work} {branch} {head} の送信を確認できない: {unsent}。"
            f"前回の最終化記録を未送信の履歴へ移せない: {problem}",
            next_action=(
                "前回分を先に送信して追跡refを更新するか、前回と同じ統合先・branchのまま選定原本を指定せずに再実行する。"
                "所有登録の前回の最終化記録（integration）を手で書き換えない"
            ),
        )
    history = record.setdefault(UNSENT_FINALIZATIONS, [])
    published = published_head(work, saved["branch"])
    # pyfltr: allow-comment 送信済みになった履歴は公開前検査が照合しないため、移す時に除く。
    history[:] = [
        entry
        for entry in history
        if published is None or not lane_records.is_ancestor(work, entry["integrated_head"], published)
    ]
    if not any(_same_finalization(entry, state) for entry in history):
        entry = {key: state[key] for key in ("input", "integrated_head", "verified_base") if key in state}
        entry["processed_wis"] = lane_integration_input.processed_wis(saved["manifest"])
        entry["wis"] = sorted(record.get("wis", []))
        history.append(entry)
    return True


def published_head(work: pathlib.Path, branch: str) -> str | None:
    """統合先branchの取得済み追跡refの先端を返す。追跡refが無ければNoneを返す。  pyfltr: allow-comment"""
    result = git_command.run(
        ["rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}^{{commit}}"], work, capture_output=True, check=False
    )
    return (result.stdout.decode("utf-8").strip() or None) if result.returncode == 0 else None


def unpublished_reason(work: pathlib.Path, branch: str, head: str) -> str | None:
    """統合先branchの取得済み追跡refが統合結果を含むと確かめられない理由を返す。送信済みならNone。  pyfltr: allow-comment"""
    try:
        repository = git_remote.resolve_repo_identifier(str(work))
        if not repository:
            return "公開先を確認できない"
        tracking = _check_origin(work, repository, branch)
        published = lane_records.git(work, "rev-parse", "--verify", tracking)
        if not lane_records.is_ancestor(work, head, published):
            return f"{tracking}が前回の統合結果を含まない"
    except ValueError as error:
        return str(error)
    return None


def unsent_reason(record: dict[str, Any]) -> str | None:
    """所有登録が持つ最終化済み統合（履歴を含む）のうち未送信のものがあれば、その理由を返す。  pyfltr: allow-comment"""
    entries: list[dict[str, Any]] = []
    state = record.get("integration")
    if isinstance(state, dict) and state.get("phase") == "finalized":
        entries.append(state)
    history = record.get(UNSENT_FINALIZATIONS)
    if isinstance(history, list):
        entries.extend(entry for entry in history if isinstance(entry, dict))
    for entry in entries:
        raw_input = entry.get("input")
        saved: dict[str, Any] = raw_input if isinstance(raw_input, dict) else {}
        head = entry.get("integrated_head")
        if not isinstance(head, str) or not _OID.fullmatch(head):
            continue
        work = pathlib.Path(saved.get("target") or record["repo"])
        branch = str(saved.get("branch") or record["base_branch"])
        if reason := unpublished_reason(work, branch, head):
            return reason
    return None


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
    returned: dict[str, set[str]] = {}
    partial_continues: set[str] = set()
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
    # pyfltr: allow-comment 置き換えた未送信の最終化も同じ所有登録の寄与とし、各最終化を同じ条件で照合して合わせる。
    entries = {path: _finalizations(work, path, record, args.base) for path, record in records.items()}
    assigned = {
        path: {*record["wis"], *(wi for entry in entries[path] for wi in entry.get("wis", []))}
        for path, record in records.items()
    }
    finalized: dict[pathlib.Path, tuple[list[str], set[str]]] = {}
    spans: dict[pathlib.Path, list[tuple[list[str], set[str]]]] = {path: [] for path in records}
    intervals = {}
    contributions = {}
    for path, states in entries.items():
        processed_all: list[str] = []
        commits_all: set[str] = set()
        contribution_all: set[str] = set()
        for state in states:
            processed, commits = _finalized(work, path, state, assigned[path], args.branch, args.candidate)
            spans[path].append((processed, commits))
            processed_all.extend(wi for wi in processed if wi not in processed_all)
            commits_all |= commits
            if commits:
                intervals[state["verified_base"], state["integrated_head"]] = commits
            contribution_all |= commits & outgoing
            if state["input"]["no_merge"]:
                # pyfltr: allow-comment 参加レーンの承認先端は修正の帰属だけを示す。集約全体の証明には加えない。
                span = f"{args.base}..{state['input']['reviewed_head']}"
                contribution_all |= set(lane_records.git(work, "rev-list", span).splitlines())
        finalized[path] = processed_all, commits_all
        contributions[path] = contribution_all
    for path, record in records.items():
        processed, commits = finalized[path]
        state = entries[path][-1]
        rows = _merged_rows(entries[path])
        if carried := _carried_wis(work, path, processed, state["integrated_head"], args.base, trailers, files):
            processed = [wi for wi in processed if wi not in carried]
            excluded.update(carried)
        sent = commits & outgoing
        if returned_no_commit := lane_publication_dependencies.returned_without_commits(rows, processed, trailers, sent):
            processed = [wi for wi in processed if wi not in returned_no_commit]
            excluded.update(returned_no_commit)
        for wi, deps in lane_publication_dependencies.returned_to_inbox(rows, processed).items():
            returned.setdefault(wi, set()).update(deps)
        group = list(processed)
        contribution = contributions[path]
        # pyfltr: allow-comment 自分の寄与を包む代表の範囲は除き、集約した他レーンの寄与を修正の出所の候補から外す。
        foreign = set().union(*(other for key, other in contributions.items() if key != path and not contribution <= other))
        for entry in entries[path] if commits else ():
            if entry["input"]["no_merge"]:
                continue
            # pyfltr: allow-comment 参加レーンが代表の未公開commitから分岐しても、代表の第1親の系列は他レーンに数えない。
            span = f"{entry['verified_base']}..{entry['integrated_head']}"
            foreign -= set(lane_records.git(work, "rev-list", "--first-parent", span).splitlines())

        # pyfltr: allow-comment 未送信の前回分の延期は、その最終化の統合報告で新しい方から照合する。
        def earlier_deferred(
            skip: set[str],
            *,
            path: pathlib.Path = path,
            rows: dict[str, Any] = rows,
            commits: set[str] = contribution & outgoing,
        ) -> list[list[str]]:
            found: list[list[str]] = []
            for entry in reversed(entries[path][:-1]):
                head = entry["integrated_head"]
                wis = _deferred_wis(
                    path,
                    head,
                    rows,
                    assigned[path],
                    _integrated_for(path, head, files),
                    commits,
                    trailers,
                    notes,
                    revision,
                    repository,
                    skip=skip,
                )
                found.append(wis)
                skip = {*skip, *wis}
            return found

        proof = proofs.get(record["lane"])
        if proof is not None:
            # pyfltr: allow-comment 送信前に続けて統合したCI修正は、処置も延期もない最終化をまとめて1つの修正とする。
            earlier = earlier_deferred(set(processed))
            first = len(entries[path]) - 1
            while first and not spans[path][first - 1][0] and not earlier[len(entries[path]) - 1 - first]:
                first -= 1
            sent = set().union(*(oids for _, oids in spans[path][first:])) & outgoing
            processed = spans[path][-1][0]
            group.extend(wi for wis in earlier for wi in wis if wi not in group)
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
            prior = lane_ci_fix_evidence.ci_fixes(
                work, proof, files, own, trailers, entries[path][first]["verified_base"], intervals
            )
            for name, commit in prior.items():
                if previous.setdefault(name, commit) != commit:
                    raise ValueError(f"前便の延期記録が競合する: {name}")
            targets = {name for fix in proof.fixes for name in fix.wis}
            current = {row["name"]: row for row in state["input"]["manifest"]["wis"]}
            for name in targets:
                if name not in current or current[name]["commands"] or name not in record["wis"]:
                    raise ValueError(f"CI修正が当回の未処置の割当に帰属しない: {name}")
            repaired.update(targets)
            repairs[path] = targets
            group.extend(name for name in rows if name in targets and name not in group)
        elif contribution and (
            not processed or any(trailers.get(wi, set()) & contribution for wi in rows.keys() - set(processed))
        ):
            reports[path] = evidence = _latest_integrated(path)
            deferred = _deferred_wis(
                path,
                state["integrated_head"],
                rows,
                assigned[path],
                evidence,
                contribution & outgoing,
                trailers,
                notes,
                revision,
                repository,
            )
            deferred += [wi for wis in earlier_deferred({*processed, *deferred}) for wi in wis]
            group.extend(wi for wi in deferred if wi not in processed)
            partial = [
                wi
                for wi, row in rows.items()
                if row.get("partial_continue") is True
                and wi in assigned[path]
                and not row["commands"]
                and wi not in group
                and trailers.get(wi, set()) & contribution
            ]
            partial_continues.update(partial)
            group.extend(partial)
            fixes = _correction_wis(
                work, assigned[path], state["integrated_head"], rows, group, contribution, trailers, args.base, foreign
            )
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
        work,
        repository,
        args.base,
        publication,
        set(trailers),
        corrections,
        previous,
        repaired,
        notes,
        revision,
        parts,
        files,
        returned,
        partial_continues,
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
    observations: list[dict[str, Any]] = [
        part.model_dump(include={"consumer", "prior", "remaining", "observation_only"}) for part in parts.values()
    ]
    observations.extend({"wi": wi, "observation_only": sorted(deps)} for wi, deps in sorted(returned.items()) if deps)
    return {
        "repository": repository,
        "ref": sent_ref,
        **({"integration_ref": ref, "destination_observed": observed} if args.destination is not None else {}),
        "base": args.base,
        "candidate": args.candidate,
        "wis": publication,
        "prerequisites": requirements,
        **({"carried_over": sorted(excluded)} if excluded else {}),
        **({"observations": observations} if observations else {}),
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
        "review（独立コンテキストレビュー結果。レビュー開始時点は修正レーンのverified_base（送信前に修正を続けて統合したら、最初の修正の統合のverified_base）、レビューHEADはhead）、fixes（修正ごとのcommit・causeの完全OID、jobsの文字列配列、clause（条項1など）、wisの配列を持つオブジェクトの配列）。"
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
    parser.add_argument(
        "--work-dir",
        type=pathlib.Path,
        metavar="DIR",
        required=True,
        help="公開先branchの作業ツリー。統合先とは同じリポジトリの同じ作業ツリーか照合する。"
        "サブモジュールでは作業ツリーとGitディレクトリのどちらも指定できる。",
    )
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
