from __future__ import annotations

import datetime
import difflib
import hashlib
import json
import pathlib
import re
import subprocess
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any, Literal, NotRequired, TypedDict

from agent_toolkit._atk import session_record_format
from agent_toolkit._atk.wi import bundle_origins, entries, filters, frontmatter, sections, uwi_thread
from agent_toolkit._common import json_lines, review_quality, session_review, skill_modes
from agent_toolkit._common.rejection import Check
from agent_toolkit._common.wi_layout import DATED_NAME
from agent_toolkit._git import command as git

ATTACHMENT = "process-loop-quality.json"
_UNFINISHED = re.compile(r"未解消|未完了|未実施|残工程|残って|残る|まだ[^。\n]*していない|not yet|remaining work", re.I)
_QUESTION = re.compile(
    r"[?？]|(?:教えて|指定して|選んで|答えて|回答して|指示して)(?:ください|下さい)|(?:どちら|どれ)にしますか"
)

_TEXT_LIMIT = 4000
_ZERO_OID = "0" * 40
_WI_REF = re.compile(r"(?<![A-Za-z0-9_])(\d{8}-\d{6}-\d{3}\.md)(?![A-Za-z0-9_])")
EXCLUDED_CORRECTIVE_SOURCES = frozenset({"surplus-improvement", "session-review", "periodic-operations", "alert-monitor"})


def reports(notes: pathlib.Path) -> list[review_quality.QualityBatch]:
    head = git.output(["rev-parse", "HEAD"], notes).strip()
    paths = git.output(["ls-tree", "-r", "--name-only", "-z", head, "--", "attachments"], notes)
    found = []
    for name in paths.split("\0"):
        if not name.endswith(f"/{ATTACHMENT}"):
            continue
        wi = pathlib.PurePosixPath(name).parent.name + ".md"
        if not DATED_NAME.fullmatch(wi):
            continue
        path = f"{wi[:4]}/{wi[4:6]}/{wi}"
        result = git.run(["show", f"{head}:{path}"], notes, capture_output=True, text=True, check=False)
        parsed = frontmatter.parse_frontmatter(result.stdout) if result.returncode == 0 else None
        metadata = parsed[0] if parsed is not None else {}
        scope = metadata.get("scope")
        if (
            metadata.get("source") != "run-skill"
            or metadata.get("run_skill_report") != "true"
            or not isinstance(scope, str)
            or skill_modes.canonical_scope(scope) != skill_modes.canonical_scope(session_review.BATCH_SCOPE)
        ):
            continue
        batch = review_quality.QualityBatch.model_validate_json(git.output(["show", f"{head}:{name}"], notes))
        if batch.id != metadata.get("run_skill_run_id"):
            raise ValueError(Check.MISTAKE.explain(f"品質の添付の実行IDが、報告用UWIと一致しない: {wi}"))
        found.append(batch)
    return found


def _unclassified_id(parts: list[object]) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


class _Locator(TypedDict):
    record: str
    line: int | None


class _RecordCandidate(TypedDict):
    id: str
    kind: Literal[
        "user-intervention", "wi-user-response", "confirmation-request", "user-correction", "completion-review", "question-sent"
    ]
    location: _Locator
    evidence: str | None
    text: NotRequired[str]
    mentions_unfinished: NotRequired[bool]


class _WICandidate(TypedDict):
    id: str
    kind: Literal["awi-comment", "uwi-answer", "corrective-awi"]
    wi: str
    evidence: str
    text: str


type _Candidate = _RecordCandidate | _WICandidate


class Candidates(TypedDict):
    id: NotRequired[str]
    notes_revision: str | None
    previous_notes_revision: str | None
    gaps: list[str]
    filtered_out: NotRequired[dict[str, int]]
    carried_over_unknown: NotRequired[int]
    candidates: list[_Candidate]
    pending: list[dict[str, Any]]


def _excerpt(text: str) -> str:
    if len(text) <= _TEXT_LIMIT:
        return text
    half = _TEXT_LIMIT // 2
    return f"{text[:half]}\n（中略: {len(text) - half * 2}字）\n{text[-half:]}"


def _question_text(event: Mapping[str, Any]) -> str:
    raw = str(event.get("text") or "")
    try:
        return "\n\n".join(question.get("question") or question["title"] for question in json.loads(raw)["questions"]) or raw
    except ValueError, KeyError, TypeError, AttributeError:
        return raw


def _utterances(conversation: Iterable[Mapping[str, Any]]) -> dict[tuple[str, int | None], str]:
    return {
        (str(event.get("record")), event.get("line")): str(event.get("text") or "")
        for event in conversation
        if event.get("kind") == "utterance" and event.get("role") == "assistant"
    }


def _candidates_from_records(prepared: Iterable[Mapping[str, Any]]) -> tuple[list[_Candidate], list[str]]:
    items: list[_Candidate] = []
    gaps: list[str] = []
    for target in prepared:
        session = str(target.get("session_id") or "unknown")
        path = target.get("candidates_path")
        if not path:
            gaps.append(f"会話の候補を参照できない: {session}")
            continue
        source = pathlib.Path(path).parent / "bundle" / "review-index.jsonl"
        try:
            lines = json_lines.split_lines(source.read_text(encoding="utf-8"))
        except FileNotFoundError:
            gaps.append(f"会話の候補索引が無い: {session}")
            continue
        if target.get("partial_analysis"):
            gaps.append(f"会話の一部が取れていない: {session}")
        for raw in lines:
            row = json.loads(raw)
            kind = row.get("candidate_kind")
            if kind not in {"user-intervention", "wi-user-response", "confirmation-request", "user-correction"}:
                continue
            for location in row["locators"]:
                identity = _unclassified_id([kind, location["record"], location["line"]])
                evidence_path = row.get("evidence_path")
                items.append(
                    {
                        "id": identity,
                        "kind": kind,
                        "location": location,
                        "evidence": str(source.parent / evidence_path) if evidence_path else None,
                    }
                )
        final_source = source.with_name("timeline.jsonl")
        try:
            timeline = json_lines.split_lines(final_source.read_text(encoding="utf-8"))
        except FileNotFoundError:
            gaps.append(f"最終応答の索引が無い: {session}")
            continue
        conversation = source.with_name("conversation.jsonl")
        try:
            dialogue = [json.loads(raw) for raw in json_lines.split_lines(conversation.read_text(encoding="utf-8"))]
        except FileNotFoundError:
            gaps.append(f"問い合わせの送出を確認できない: {session}")
            dialogue = []
        utterances = _utterances(dialogue)
        last_finals: dict[str, _RecordCandidate] = {}
        for raw in timeline:
            event = json.loads(raw)
            if event.get("kind") != "final-result" and not (event.get("kind") == "assistant" and event.get("phase") == "final"):
                continue
            record = event.get("record")
            if not record:
                continue
            location: _Locator = {"record": record, "line": event.get("line")}
            body = utterances.get((record, location["line"])) or str(event.get("text") or "")
            item: _RecordCandidate = {
                "id": _unclassified_id(["completion-review", record, location["line"]]),
                "kind": "completion-review",
                "location": location,
                "evidence": str(final_source),
                "text": _excerpt(body),
                "mentions_unfinished": bool(_UNFINISHED.search(body)),
            }
            last_finals[record] = item
            if item["mentions_unfinished"]:
                items.append(item)
        items.extend(last_finals.values())
        for event in dialogue:
            text = str(event.get("text") or "")
            question_call = event.get("kind") == "tool-call" and session_record_format.is_question_tool(
                str(event.get("tool") or "")
            )
            question_text = (
                event.get("kind") == "utterance" and event.get("role") == "assistant" and _QUESTION.search(text) is not None
            )
            if not (question_call or question_text) or not event.get("record"):
                continue
            location = {"record": event["record"], "line": event.get("line")}
            items.append(
                {
                    "id": _unclassified_id(["question-sent", location["record"], event.get("call_id") or location["line"]]),
                    "kind": "question-sent",
                    "location": location,
                    "evidence": str(conversation),
                    "text": _excerpt(_question_text(event) if question_call else text),
                }
            )
    return items, gaps


def _reviewed_revision(batches: list[review_quality.QualityBatch], notes: pathlib.Path, head: str) -> str | None:
    for batch in sorted(
        batches,
        key=lambda row: max(
            (obs.until for obs in row.observations), default=datetime.datetime.min.replace(tzinfo=datetime.UTC)
        ),
        reverse=True,
    ):
        rev = batch.notes_revision
        if rev is None:
            continue
        result = git.run(["merge-base", "--is-ancestor", rev, head], notes, capture_output=True, check=False)
        if result.returncode == 0:
            return rev
        if result.returncode != 1:
            raise ValueError(Check.MISTAKE.explain("品質報告が記録したWIの観測位置を検証できない"))
    return None


def adoptions(notes: pathlib.Path, since: datetime.datetime, until: datetime.datetime) -> set[str]:
    rows = entries.iter_entries(
        notes, ["adopted"], None, "awi", indexed=True, archive_states=["adopted"], since=since, until=until
    )
    adopted = {
        path.name: (frontmatter.parse_frontmatter(text) or ({}, ""))[0]
        for path, _, text, state, kind in rows
        if filters.closed_matches(text, state, kind, since, until)
    }
    return frontmatter.counted_adoptions(adopted, bundle_origins.read(notes, adopted))


def _thread(text: str) -> uwi_thread.Thread | None:
    body = uwi_thread.body_of(text)
    thread = uwi_thread.parse_or_none(body)
    if thread is None and uwi_thread.is_thread(body):
        raise uwi_thread.ThreadFormatError("UWIの投稿を解析できない")
    return thread


def _corrective_exclusion_reason(metadata: Mapping[str, Any]) -> str | None:
    if frontmatter.is_observation(metadata):
        return "observes"
    if frontmatter.is_bundle(metadata):
        return "bundle"
    source = metadata.get("source")
    if isinstance(source, str) and source in EXCLUDED_CORRECTIVE_SOURCES:
        return f"source:{source}"
    return None


def _changes(
    text: str,
    parents: list[str],
    wi: str,
    source: str,
    answers: dict[tuple[str, str], _WICandidate],
    filtered_out: dict[str, str],
) -> Iterable[_WICandidate]:
    parsed = frontmatter.parse_frontmatter(text)
    metadata, body = parsed or ({}, text)
    if metadata.get("type") != "awi" and (thread := _thread(text)) is not None:
        existing = {post.id for text_before in parents if (prior := _thread(text_before)) for post in prior.posts}
        for removed in existing.difference(post.id for post in thread.posts):
            answers.pop((wi, removed), None)
        for post in thread.posts:
            if post.is_user and post.id not in existing:
                answers[wi, post.id] = {
                    "id": _unclassified_id(["uwi-answer", wi, post.id]),
                    "kind": "uwi-answer",
                    "wi": wi,
                    "evidence": f"{source}#{post.id}",
                    "text": post.body,
                }
        return
    before = parents[0] if parents else ""
    if metadata.get("type") == "awi" and metadata.get("kind") == "bug":
        old = frontmatter.parse_frontmatter(before)
        if not old or old[0].get("kind") != "bug":
            reason = _corrective_exclusion_reason(metadata)
            if reason is not None:
                if reason not in {"observes", "bundle"}:
                    filtered_out[wi] = f"corrective-awi:{reason}"
            else:
                yield {
                    "id": _unclassified_id(["corrective-awi", wi]),
                    "kind": "corrective-awi",
                    "wi": wi,
                    "evidence": source,
                    "text": body.strip().split("\n## ", 1)[0],
                }
    earlier = sections.h2_sections(before)
    current = sections.h2_sections(text)
    for section, kind in (("ユーザーコメント", "awi-comment"), ("回答", "uwi-answer")):
        content = current.get(section, "").strip()
        previous_lines = earlier.get(section, "").strip().splitlines()
        current_lines = content.splitlines()
        for operation, _, _, start, stop in difflib.SequenceMatcher(a=previous_lines, b=current_lines).get_opcodes():
            change = "\n".join(current_lines[start:stop]).strip()
            if operation not in {"insert", "replace"} or not change:
                continue
            yield {
                "id": _unclassified_id([kind, wi, change]),
                "kind": kind,
                "wi": wi,
                "evidence": f"{source}#{section}",
                "text": change,
            }


def _parse_raw_log(raw: bytes) -> list[tuple[str, list[str], dict[str, tuple[str, list[str | None]]]]]:
    tokens = raw.split(b"\x00")
    commits: list[tuple[str, list[str], dict[str, tuple[str, list[str | None]]]]] = []
    current_rev: str | None = None
    current_parents: list[str] = []
    current_paths: dict[str, tuple[str, list[str | None]]] = {}
    parent_index = 0
    index = 0
    total = len(tokens)
    while index < total:
        token = tokens[index].lstrip(b"\n")
        if token == b"commit" and index + 2 < total:
            rev = tokens[index + 1].decode("ascii")
            parents = tokens[index + 2].decode("ascii").split()
            index += 3
            if rev == current_rev:
                parent_index += 1
            else:
                if current_rev is not None:
                    commits.append((current_rev, current_parents, current_paths))
                current_rev = rev
                current_parents = parents
                current_paths = {}
                parent_index = 0
            continue
        if token.startswith(b":") and index + 1 < total and current_rev is not None:
            fields = token[1:].decode("ascii").split()
            path = tokens[index + 1].decode("utf-8", errors="surrogateescape")
            index += 2
            if len(fields) < 5:
                continue
            old_oid, new_oid = fields[2], fields[3]
            wi = pathlib.PurePosixPath(path).name
            if DATED_NAME.fullmatch(wi) is None or path.startswith("attachments/"):
                continue
            entry = current_paths.get(path)
            if entry is None:
                parent_oids: list[str | None] = [new_oid] * len(current_parents)
                entry = (new_oid, parent_oids)
                current_paths[path] = entry
            if parent_index < len(entry[1]):
                entry[1][parent_index] = None if old_oid == _ZERO_OID else old_oid
            continue
        index += 1
    if current_rev is not None:
        commits.append((current_rev, current_parents, current_paths))
    return commits


def _read_blobs(notes: pathlib.Path, oids: Iterable[str]) -> dict[str, str]:
    unique = list(dict.fromkeys(oid for oid in oids if oid and oid != _ZERO_OID))
    if not unique:
        return {}
    payload = ("\n".join(unique) + "\n").encode("ascii")
    result = git.run(
        ["cat-file", "--batch"],
        notes,
        input=payload,
        capture_output=True,
        text=False,
        check=True,
        timeout=120.0,
    )
    data = result.stdout
    blobs: dict[str, str] = {}
    position = 0
    length = len(data)
    while position < length:
        newline = data.find(b"\n", position)
        if newline == -1:
            break
        header = data[position:newline].decode("ascii").split()
        position = newline + 1
        if len(header) < 2 or header[1] == "missing":
            continue
        oid, size = header[0], int(header[2])
        content = data[position : position + size]
        position += size + 1
        blobs[oid] = content.decode("utf-8", errors="replace")
    return blobs


def _wi_entries(
    notes: pathlib.Path,
    head: str,
    previous: str | None,
    since: str,
    gaps: list[str],
    filtered_out: dict[str, str] | None = None,
) -> Iterable[_WICandidate]:
    limit = f"^{previous}" if previous else f"--since-as-filter={since}"
    result = git.run(
        [
            "log",
            "--reverse",
            "--topo-order",
            "--root",
            "--raw",
            "--no-abbrev",
            "--no-renames",
            "--diff-filter=AMR",
            "-m",
            "--format=commit%x00%H%x00%P",
            "-z",
            limit,
            head,
        ],
        notes,
        capture_output=True,
        text=False,
        check=True,
        timeout=120.0,
    )
    commits = _parse_raw_log(result.stdout)
    needed_oids: list[str] = []
    for _, _, paths in commits:
        for new_oid, parent_oids in paths.values():
            needed_oids.append(new_oid)
            needed_oids.extend(oid for oid in parent_oids if oid is not None)
    blobs = _read_blobs(notes, needed_oids)
    answers: dict[tuple[str, str], _WICandidate] = {}
    excluded_map = filtered_out if filtered_out is not None else {}
    for revision, _, paths in commits:
        for path in sorted(paths):
            wi = pathlib.PurePosixPath(path).name
            new_oid, parent_oids = paths[path]
            current_text = blobs.get(new_oid, "")
            previous_texts = [blobs.get(oid, "") if oid is not None else "" for oid in parent_oids]
            try:
                yield from _changes(current_text, previous_texts, wi, f"{revision}:{path}", answers, excluded_map)
            except uwi_thread.ThreadFormatError:
                gaps.append(f"UWIの投稿を解析できなかった: {revision}:{path}")
    yield from answers.values()


def _decision_exclusion_reason(
    notes: pathlib.Path, decision: review_quality.Decision, cache: dict[str, str | None]
) -> str | None:
    if decision.status != "unknown" or decision.wi is not None:
        return None
    for ref in decision.references:
        if "#" in ref:
            return None
        match = _WI_REF.search(ref)
        if match is None:
            continue
        wi = match.group(1)
        if wi not in cache:
            path = notes / wi[:4] / wi[4:6] / wi
            if path.is_file():
                parsed = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8"))
                metadata = parsed[0] if parsed is not None else {}
                cache[wi] = _corrective_exclusion_reason(metadata) if metadata.get("type") == "awi" else None
            else:
                cache[wi] = None
        if (reason := cache[wi]) is not None:
            return reason
    return None


def filter_saved_batches(
    notes: pathlib.Path,
    batches: list[review_quality.QualityBatch],
    *,
    since: datetime.datetime | None = None,
    until: datetime.datetime | None = None,
) -> tuple[list[review_quality.QualityBatch], dict[str, int]]:
    latest = review_quality.current_decisions(batches)
    cache: dict[str, str | None] = {}
    excluded_ids: dict[str, str] = {}
    counts: Counter[str] = Counter()
    for decision_id, row in latest.items():
        reason = _decision_exclusion_reason(notes, row, cache)
        if reason is None:
            continue
        excluded_ids[decision_id] = reason
        in_window = (since is None or row.observed_at >= since) and (until is None or row.observed_at <= until)
        if in_window and reason not in {"observes", "bundle"}:
            counts[f"corrective-awi:{reason}"] += 1
    if not excluded_ids:
        return batches, {}
    updated = [
        batch.model_copy(
            update={
                "decisions": tuple(
                    row.model_copy(update={"status": "excluded"}) if row.id in excluded_ids and row.status == "unknown" else row
                    for row in batch.decisions
                )
            }
        )
        for batch in batches
    ]
    return updated, dict(sorted(counts.items()))


def candidates(
    notes: pathlib.Path, prepared: Iterable[Mapping[str, Any]], saved: list[review_quality.QualityBatch], since: str
) -> Candidates:
    head: str | None = git.output(["rev-parse", "HEAD"], notes).strip()
    previous = _reviewed_revision(saved, notes, head)
    items, gaps = _candidates_from_records(prepared)
    known = {evidence for batch in saved for row in batch.decisions if row.status != "unknown" for evidence in row.evidence}
    filtered_map: dict[str, str] = {}
    try:
        items.extend(_wi_entries(notes, head, previous, since, gaps, filtered_map))
    except OSError, subprocess.SubprocessError, ValueError:
        gaps.append("AWIコメント・UWI回答のGit差分を取得できなかった")
        head = None
    distinct = {item["id"]: item for item in reversed(items) if item["id"] not in known}
    filtered_saved, _ = filter_saved_batches(notes, saved)
    latest = review_quality.current_decisions(filtered_saved)
    since_dt = datetime.datetime.fromisoformat(since) if since else None
    pending: list[dict[str, Any]] = []
    carried_over = 0
    for row in latest.values():
        if row.status != "unknown":
            continue
        if since_dt is not None and row.observed_at < since_dt:
            carried_over += 1
            continue
        pending.append(row.model_dump(mode="json"))
    filtered_counts = dict(sorted(Counter(filtered_map.values()).items()))
    return {
        "notes_revision": head,
        "previous_notes_revision": previous,
        "gaps": gaps,
        "filtered_out": filtered_counts,
        "carried_over_unknown": carried_over,
        "candidates": list(distinct.values()),
        "pending": pending,
    }


def committed_report(notes: pathlib.Path, batch_id: str, notes_revision: str | None) -> bool:
    return any(
        batch.id == batch_id and batch.notes_revision == notes_revision and bool(batch.observations) for batch in reports(notes)
    )
