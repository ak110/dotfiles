from __future__ import annotations

import datetime
import difflib
import hashlib
import json
import pathlib
import re
import subprocess
from collections.abc import Iterable, Mapping
from typing import Any, Literal, NotRequired, TypedDict

from agent_toolkit._atk import session_record_format
from agent_toolkit._atk.wi import entries, filters, frontmatter, sections, uwi_thread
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
    candidates: list[_Candidate]
    pending: list[dict[str, Any]]


def _excerpt(text: str) -> str:
    """完了の報告は末尾に残件を書くことが多いため、長い本文は中央を省く。  pyfltr: allow-comment"""
    if len(text) <= _TEXT_LIMIT:
        return text
    half = _TEXT_LIMIT // 2
    return f"{text[:half]}\n（中略: {len(text) - half * 2}字）\n{text[-half:]}"


def _question_text(event: Mapping[str, Any]) -> str:
    """問い合わせの呼び出しから質問の文を取り出し、形が合わなければ入力をそのまま返す。  pyfltr: allow-comment"""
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
            # timelineの本文は先頭だけの抜粋のため、全文を持つ会話の側があればそちらを使う。  pyfltr: allow-comment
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
    return {
        path.name
        for path, _, text, state, kind in rows
        if filters.merge_branch_of_text(kind, text) is None and filters.closed_matches(text, state, kind, since, until)
    }


def _thread(text: str) -> uwi_thread.Thread | None:
    body = uwi_thread.body_of(text)
    thread = uwi_thread.parse_or_none(body)
    if thread is None and uwi_thread.is_thread(body):
        raise uwi_thread.ThreadFormatError("UWIの投稿を解析できない")
    return thread


def _changes(
    text: str, parents: list[str], wi: str, source: str, answers: dict[tuple[str, str], _WICandidate]
) -> Iterable[_WICandidate]:
    parsed = frontmatter.parse_frontmatter(text)
    metadata, body = parsed or ({}, text)
    if metadata.get("type") != "awi" and (thread := _thread(text)) is not None:
        existing = {post.id for text_before in parents if (prior := _thread(text_before)) for post in prior.posts}
        # 同じ期間に訂正した回答は、差し替え前の投稿を候補に残さない。  pyfltr: allow-comment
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


def _wi_entries(notes: pathlib.Path, head: str, previous: str | None, since: str, gaps: list[str]) -> Iterable[_WICandidate]:
    # マージ前に別ブランチで追加・移動された記入欄も、当時のcommitの本文から取得する。  pyfltr: allow-comment
    if previous:
        revisions = git.output(["rev-list", "--parents", "--reverse", "--topo-order", head, f"^{previous}"], notes).splitlines()
    else:
        # `--since-as-filter`はGit 2.37以降のため、対応下限のGit 2.34でも使えるcommit日時で限定する。  pyfltr: allow-comment
        start = int(datetime.datetime.fromisoformat(since).timestamp())
        listed = git.output(["rev-list", "--parents", "--reverse", "--topo-order", "--timestamp", head], notes).splitlines()
        revisions = [revision for stamp, revision in (line.split(" ", 1) for line in listed) if int(stamp) >= start]
    answers: dict[tuple[str, str], _WICandidate] = {}
    for line in revisions:
        revision, *parents = line.split()
        paths = git.output(
            ["diff-tree", "--root", "-m", "--no-commit-id", "--diff-filter=AMR", "--name-only", "-r", "-z", revision],
            notes,
        )
        for path in sorted(set(paths.split("\0"))):
            wi = pathlib.PurePosixPath(path).name
            if DATED_NAME.fullmatch(wi) is None or path.startswith("attachments/"):
                continue
            result = git.run(["show", f"{revision}:{path}"], notes, capture_output=True, text=True, check=False)
            if result.returncode != 0:
                raise subprocess.CalledProcessError(result.returncode, result.args, stderr=result.stderr)
            previous_texts = []
            for parent in parents:
                prior = git.run(["show", f"{parent}:{path}"], notes, capture_output=True, text=True, check=False)
                previous_texts.append(prior.stdout if prior.returncode == 0 else "")
            try:
                yield from _changes(result.stdout, previous_texts, wi, f"{revision}:{path}", answers)
            except uwi_thread.ThreadFormatError:
                gaps.append(f"UWIの投稿を解析できなかった: {revision}:{path}")
    yield from answers.values()


def candidates(
    notes: pathlib.Path, prepared: Iterable[Mapping[str, Any]], saved: list[review_quality.QualityBatch], since: str
) -> Candidates:
    head: str | None = git.output(["rev-parse", "HEAD"], notes).strip()
    previous = _reviewed_revision(saved, notes, head)
    items, gaps = _candidates_from_records(prepared)
    known = {evidence for batch in saved for row in batch.decisions if row.status != "unknown" for evidence in row.evidence}
    try:
        items.extend(_wi_entries(notes, head, previous, since, gaps))
    except OSError, subprocess.SubprocessError, ValueError:
        gaps.append("AWIコメント・UWI回答のGit差分を取得できなかった")
        head = None
    distinct = {item["id"]: item for item in reversed(items) if item["id"] not in known}
    latest: dict[str, review_quality.Decision] = {}
    for batch in saved:
        for row in batch.decisions:
            if row.id not in latest or latest[row.id].at < row.at:
                latest[row.id] = row
    return {
        "notes_revision": head,
        "previous_notes_revision": previous,
        "gaps": gaps,
        "candidates": list(distinct.values()),
        "pending": [row.model_dump(mode="json") for row in latest.values() if row.status == "unknown"],
    }


def committed_report(notes: pathlib.Path, batch_id: str, notes_revision: str | None) -> bool:
    return any(
        batch.id == batch_id and batch.notes_revision == notes_revision and bool(batch.observations) for batch in reports(notes)
    )
