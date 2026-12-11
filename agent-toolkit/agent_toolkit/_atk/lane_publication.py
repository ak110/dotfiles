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

from agent_toolkit._atk import lane_integration_input, lane_records, lane_report
from agent_toolkit._atk.outcome import report_failure
from agent_toolkit._atk.wi import entries
from agent_toolkit._atk.wi.constants import WI_STATE_ADOPTED
from agent_toolkit._atk.wi.entry_text import parse_frontmatter
from agent_toolkit._common.markdown_headings import top_level_atx_headings
from agent_toolkit._git import command as git_command
from agent_toolkit._git import remote as git_remote
from agent_toolkit._plan import locations

_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _read_wi(notes: pathlib.Path, revision: str, wi: str) -> tuple[dict[str, object], str, str | None, str, str]:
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


def _check_dependencies(work: pathlib.Path, repository: str, base: str, candidate: str, names: list[str]) -> list[str]:
    notes = locations.private_notes_root()
    revision = lane_records.git(notes, "rev-parse", "HEAD")
    visiting: set[str] = set()
    checked: set[str] = set()
    selected = set(names)
    trailers = lane_records.git(work, "log", "--format=%(trailers:key=WI,valueonly)", f"{base}..{candidate}")
    included = set(trailers.splitlines()) - {""}
    if included - selected:
        raise ValueError(f"公開差分に別のWIが含まれる: {', '.join(sorted(included - selected))}")

    def visit(wi: str) -> None:
        if wi in visiting:
            raise ValueError(f"先行WIに循環がある: {wi}")
        if wi in checked:
            return
        visiting.add(wi)
        data, repo, kind, status, text = _read_wi(notes, revision, wi)
        if kind is None:
            raise ValueError(f"WIの種別を確認できない: {wi}")
        if wi in selected and repo != repository:
            raise ValueError(f"公開対象のWIの対象リポジトリが異なる: {wi}")
        if status not in {"adopted", "rejected"} and not (status == "processing" and wi in selected and wi in included):
            raise ValueError(f"WIが終了済みまたは今回の候補に含まれることを確認できない: {wi}")
        dependencies = data.get("depends_on", [])
        schedule = data.get("schedule")
        if "depends_on" not in data and isinstance(schedule, dict) and schedule.get("dependency"):
            raise ValueError(f"旧形式の先行条件を公開前に確定できない: {wi}")
        if not isinstance(dependencies, list) or not all(isinstance(name, str) for name in dependencies):
            raise ValueError(f"WIの先行集合が不正: {wi}")
        for name in dependencies:
            visit(name)
        if wi not in selected and kind == "awi" and status == "adopted":
            commits = _adopted_commits(wi, text)
            if repo == repository:
                for oid in commits:
                    if not re.fullmatch(r"[0-9a-f]{7,64}", oid) or not lane_records.is_ancestor(work, oid, base):
                        raise ValueError(f"先行WIの反映を公開先の基点で確認できない: {wi} ({oid})")
        visiting.remove(wi)
        checked.add(wi)

    for wi in names:
        visit(wi)
    if lane_records.git(notes, "rev-parse", "HEAD") != revision:
        raise ValueError("照合中にprivate-notesの先端が変わった")
    return sorted(checked - selected)


def _finalized(
    work: pathlib.Path, path: pathlib.Path, record: dict[str, Any], branch: str, candidate: str, outgoing: set[str]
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
    if not processed or len(processed) != len(set(processed)) or not set(processed) <= set(record["wis"]):
        raise ValueError(f"当回のWI集合を所有登録から確定できない: {path}")
    no_merge = saved["no_merge"] is True
    contribution = saved["reviewed_head"] if no_merge else head
    if no_merge and not lane_records.is_ancestor(work, contribution, head):
        raise ValueError(f"マージなし最終化の成果は統合済みではない: {path}")
    if contribution not in outgoing:
        raise ValueError(f"実送信範囲に当回の変更がない所有登録: {path} ({', '.join(processed)})")
    if no_merge:
        return processed, set()
    base = state["verified_base"]
    if not _OID.fullmatch(base) or not lane_records.is_ancestor(work, base, head):
        raise ValueError(f"統合時の検証済み基点と統合結果を照合できない: {path}")
    return processed, set(lane_records.git(work, "rev-list", f"{base}..{head}").splitlines())


def _check_origin(work: pathlib.Path, repository: str, branch: str) -> None:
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


def check(args: argparse.Namespace) -> dict[str, Any]:
    work = args.work_dir.resolve(strict=True)
    paths = [raw.resolve(strict=True) for raw in args.record]
    records = {path: lane_report.read_record(path) for path in paths}
    if len(records) != len(paths):
        raise ValueError("同じ所有登録を重ねて指定できない")
    repository = args.repository
    _check_origin(work, repository, args.branch)
    ref = f"refs/heads/{args.branch}"
    tracking = f"refs/remotes/origin/{args.branch}"
    if lane_records.git(work, "symbolic-ref", "HEAD") != ref:
        raise ValueError(f"公開先branchの作業ツリーを指定する: {ref}")
    if not _OID.fullmatch(args.candidate) or lane_records.git(work, "rev-parse", ref) != args.candidate:
        raise ValueError("公開先branchの先端が検収候補と一致しない")
    if not _OID.fullmatch(args.base) or lane_records.git(work, "rev-parse", "--verify", tracking) != args.base:
        raise ValueError("公開先の基点が取得済み追跡refと一致しない")
    if args.base == args.candidate or not lane_records.is_ancestor(work, args.base, args.candidate):
        raise ValueError("候補は公開先の基点から進んだ統合結果ではない")

    processed: list[str] = []
    covered: set[str] = set()
    outgoing = set(lane_records.git(work, "rev-list", f"{args.base}..{args.candidate}").splitlines())
    for path, record in records.items():
        group, commits = _finalized(work, path, record, args.branch, args.candidate, outgoing)
        processed.extend(group)
        covered.update(commits)
    if len(processed) != len(set(processed)) or len(args.wi) != len(processed) or set(processed) != set(args.wi):
        raise ValueError("公開対象のWI集合が今回の統合の処置集合と一致しない")
    if unseen := outgoing - covered:
        raise ValueError(f"実送信範囲に最終化を証明できないcommitがある: {', '.join(sorted(unseen))}")
    requirements = _check_dependencies(work, repository, args.base, args.candidate, processed)
    _check_origin(work, repository, args.branch)
    if (
        any(value != lane_report.read_record(path) for path, value in records.items())
        or lane_records.git(work, "rev-parse", ref) != args.candidate
        or lane_records.git(work, "rev-parse", "--verify", tracking) != args.base
    ):
        raise ValueError("照合中に所有登録か公開先・追跡refの先端が変わった")
    return {
        "repository": repository,
        "ref": ref,
        "base": args.base,
        "candidate": args.candidate,
        "wis": processed,
        "prerequisites": requirements,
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
    parser.add_argument("--work-dir", type=pathlib.Path, metavar="DIR", required=True, help="公開先branchの作業ツリー")
    parser.add_argument("--repository", required=True, help="認可を確認した公開先リポジトリの正規化済み識別子")
    parser.add_argument("--branch", required=True, help="今回の公開先branch")
    parser.add_argument("--base", required=True, help="取得済み公開先の追跡refが示す基点の完全OID")
    parser.add_argument("--candidate", required=True, help="固定する公開候補の完全OID")
    parser.add_argument("--wi", action="append", required=True, help="今回の公開対象のWI。全件を反復指定する")
    try:
        result = check(parser.parse_args(argv))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError) as error:
        report_failure(
            f"公開候補を渡せない: {error}",
            next_action="公開先・候補・先行の原本を確かめ、選定原本のある割当はpick-wi-checkを使う",
        )
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
