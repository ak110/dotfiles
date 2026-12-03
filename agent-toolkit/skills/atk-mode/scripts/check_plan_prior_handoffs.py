from __future__ import annotations

import collections
import itertools
import json
import pathlib
import re
from collections.abc import Mapping, Sequence

from agent_toolkit._git import command as git_command
from agent_toolkit._plan import bundle_kinds, locations


def _git(notes: pathlib.Path, *args: str) -> tuple[int, bytes]:
    result = git_command.run(args, notes, capture_output=True, recover_stale_lock=False)
    return result.returncode, result.stdout


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"先行計画の引き継ぎ記録に同じキーがある: {key}")
        result[key] = value
    return result


def _saved_plan(
    notes: pathlib.Path,
    lane: str,
    reference: object,
    priors: Sequence[pathlib.Path],
) -> tuple[int, str]:
    if not isinstance(reference, dict):
        raise ValueError("先行計画の保存参照がない")
    relative, revision = reference.get("plan"), reference.get("revision")
    if not isinstance(relative, str) or not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("先行計画の保存先と完全なcommit OIDを指定する")
    path = pathlib.PurePosixPath(relative)
    lane_suffix = re.escape(lane.removeprefix("lane-"))
    if (
        len(path.parts) != 4
        or path.as_posix() != relative
        or path.parts[0] not in locations.PLAN_DIRECTORIES
        or not re.fullmatch(r"[0-9]{4}/(?:0[1-9]|1[012])", "/".join(path.parts[1:3]))
        or not re.fullmatch(rf"[0-9]{{2}}-[0-9]{{4}}_process-wi_レーン{lane_suffix}(?:-[0-9a-f]{{4}})?\.md", path.name)
    ):
        raise ValueError(f"選定レーンの先行計画の保存先ではない: {relative}")
    code, created = _git(notes, "log", "--full-history", "--diff-filter=A", "--format=%H", "HEAD", "--", relative)
    if code or created.splitlines() != [revision.encode("ascii")]:
        raise ValueError(f"先行計画を作成した保存版と一致しない: {revision}:{relative}")
    code, saved = _git(notes, "show", f"{revision}:{relative}")
    if code:
        raise ValueError(f"先行計画の保存版を確認できない: {revision}:{relative}")
    source = notes.joinpath(*path.parts).resolve()
    matches = [index for index, prior in enumerate(priors) if prior.resolve() == source]
    if len(matches) != 1 or priors[matches[0]].read_bytes().replace(b"\r\n", b"\n") != saved.replace(b"\r\n", b"\n"):
        raise ValueError(f"先行計画の入力を保存版と一意に照合できない: {revision}:{relative}")
    return matches[0], revision


def _approval_rows(main: pathlib.Path, lane: str) -> list[dict[str, object]]:
    source = main.with_name(bundle_kinds.PRIOR_HANDOFF_REVIEW.name_for(main.stem))
    if source.is_symlink() or not source.is_file():
        raise ValueError(f"独立検収の原本がない: {source}")
    data = json.loads(source.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
    if not isinstance(data, dict) or data.get("lane") != lane:
        raise ValueError(f"独立検収の原本のレーンが一致しない: {source}")
    reviewer, rows = data.get("reviewer"), data.get("handoffs")
    if not isinstance(reviewer, str) or not reviewer.strip() or not isinstance(rows, list):
        raise ValueError(f"独立検収の担当と判定を確認できない: {source}")
    if not all(isinstance(row, dict) for row in rows):
        raise ValueError(f"独立検収の原本の判定行を読めない: {source}")
    return rows


def _confirm_review(row: dict[str, object], approvals: Sequence[dict[str, object]]) -> str:
    wi = row.get("wi")
    matches = [
        approval for approval in approvals if all(approval.get(field) == row.get(field) for field in ("wi", "before", "after"))
    ]
    if (
        not isinstance(wi, str)
        or len(matches) != 1
        or matches[0].get("scope") != "plan-handoff"
        or matches[0].get("decision") != "approved"
    ):
        raise ValueError(f"独立検収の原本で対象の引継ぎの承認を確認できない: {wi}")
    return wi


def resolved_wis(
    plan_paths: Sequence[pathlib.Path],
    priors: Sequence[pathlib.Path],
    occurrences: Mapping[str, list[int]],
    current_names: set[str],
    lane: str,
    private_notes: pathlib.Path | str | None,
) -> tuple[set[str], list[str]]:
    errors: list[str] = []
    notes = locations.private_notes_root(private_notes)
    edges: dict[str, set[tuple[int, int]]] = collections.defaultdict(set)
    for main in (*priors, *plan_paths):
        record = main.with_name(bundle_kinds.PRIOR_HANDOFFS.name_for(main.stem))
        if not record.exists():
            continue
        try:
            data = json.loads(record.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
            if not isinstance(data, dict) or data.get("lane") != lane:
                raise ValueError(f"先行計画の引き継ぎ記録のレーンが一致しない: {lane}")
            approvals = data.get("handoffs")
            if not isinstance(approvals, list) or not approvals:
                raise ValueError("検収済みの引継ぎを指定する")
            review = _approval_rows(main, lane)
            for row in approvals:
                if not isinstance(row, dict):
                    raise ValueError("引継ぎの行を読めない")
                wi = _confirm_review(row, review)
                before, before_rev = _saved_plan(notes, lane, row.get("before"), priors)
                after, after_rev = _saved_plan(notes, lane, row.get("after"), priors)
                indices = occurrences.get(wi, [])
                if (
                    (before, after) not in itertools.pairwise(indices)
                    or before >= after
                    or before_rev == after_rev
                    or _git(notes, "merge-base", "--is-ancestor", before_rev, after_rev)[0]
                ):
                    raise ValueError(f"先行計画のWIまたは引継ぎの先後関係が一致しない: {wi}")
                if (before, after) in edges[wi]:
                    raise ValueError(f"同じ引継ぎを重ねて記録している: {wi}")
                edges[wi].add((before, after))
        except (OSError, ValueError) as error:
            errors.append(f"先行計画の引継ぎを照合できない: {record}: {error}")
    if errors:
        return set(), errors
    resolved = {
        wi for wi, pairs in edges.items() if wi not in current_names and pairs == set(itertools.pairwise(occurrences[wi]))
    }
    return resolved, []
