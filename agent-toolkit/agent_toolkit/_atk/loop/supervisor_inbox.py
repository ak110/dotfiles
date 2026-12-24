from __future__ import annotations

import json
import pathlib
import subprocess
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import filelock

from agent_toolkit._atk.loop import intake_status, message_box, retention, supervisor_lines
from agent_toolkit._atk.loop.supervisor_audit import Audits
from agent_toolkit._atk.loop.supervisor_records import KeptInstruction, PendingItem
from agent_toolkit._atk.wi import uwi_answers
from agent_toolkit._common import delivery_diagnostic, quota_failure, runtime_inserted, uwi_watch
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._common.requirement_units import without_fenced_blocks
from agent_toolkit._common.session_state import read_state


class Inbox(Audits):
    box: pathlib.Path | None
    _box_polled_at: float | None

    if TYPE_CHECKING:

        def orchestrator_sessions(self) -> set[str]: ...

    def _read_request(self, name: str) -> dict[str, Any] | None:
        path = self.directory / name
        try:
            request = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except OSError, ValueError:
            request = None
        return request if isinstance(request, dict) else {}

    def _ingest(self, now: float) -> None:
        st = self.state
        own = self.orchestrator_sessions()
        entries = sorted(
            (entry for entry in self._journal() if isinstance(entry.get("seq"), int) and entry["seq"] > st.ingested),
            key=lambda entry: entry["seq"],
        )
        if entries and entries[0]["seq"] > st.ingested + 1 and st.ingested:
            st.pending.append(
                {"id": f"lost-{self._entry_name(entries[0]['seq'])}", "lost": entries[0]["seq"] - 1 - st.ingested}
            )
        item: PendingItem
        for entry in entries:
            raw = entry.get("row")
            row: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
            session = row.get("session_id")
            if session in own and isinstance(judged := row.get(quota_failure.JOURNAL_KEY), Mapping) and _turn_end(entry):
                st.quota_seen[str(session)] = dict(judged)
            if session is not None and session == st.audit_session:
                if _turn_end(entry):
                    self._receive_audit(entry["seq"], row, now)
            elif (
                (row.get("undelivered_reply") if session in own else not _turn_end(entry))
                and session not in st.audit_discarded
                and entry.get("recipient") == st.supervisor_id
                and _notice(entry)
            ):
                item = {
                    "id": f"notice-{self._entry_name(entry['seq'])}",
                    "session": session,
                    "notice": True,
                    "body": self._keep_body(entry["seq"], row.get("notice_path")),
                }
                if unsaved := _capture_improvements(session, notices=item["body"]):
                    item["unsaved_improvements"] = unsaved
                self._remember_reports(item["body"])
                st.pending.append(item)
            elif (
                session not in own
                and session not in st.audit_discarded
                and entry.get("recipient") == st.supervisor_id
                and _turn_end(entry)
            ):
                item = {
                    "id": f"end-{self._entry_name(entry['seq'])}",
                    "session": session,
                    "status": row.get("status"),
                    "body": self._keep_body(entry["seq"], row.get("agent_message_path")),
                }
                if isinstance(row.get("next_action"), str) and row["next_action"]:
                    item["next_action"] = row["next_action"]
                if isinstance(diagnostic := row.get(delivery_diagnostic.JOURNAL_KEY), Mapping) and diagnostic:
                    item["diagnostic"] = dict(diagnostic)
                if notices := self._keep_body(entry["seq"], row.get("notice_path"), suffix="-notices"):
                    item["notices"] = notices
                if unsaved := _capture_improvements(session, item["body"], notices):
                    item["unsaved_improvements"] = unsaved
                if item.keys() <= _REPEATABLE_KEYS and item["status"] == "completed" and self._repeats_report(item["body"]):
                    item["repeat"] = True
                self._remember_reports(notices)
                st.pending.append(item)
            st.ingested = entry["seq"]
        claimed = self._claim_messages(now)
        finished, answered, keys = self._settled_uwis()
        for target_repo, filenames in sorted(answered.items()):
            for filename in filenames:
                key = next((key for key in keys if key.partition("#")[0] == filename), filename)
                st.pending.append({"id": f"uwi-{key}", "uwi_answered": filename, "target_repo": target_repo})
        if entries or claimed or answered:
            self._save()
        if finished or keys:
            uwi_answers.forget(st.supervisor_id, finished, answered, keys)

    def _journal(self) -> list[Mapping[str, Any]]:
        st = self.state
        entries = list(self.ops.journal())
        last = max((entry["seq"] for entry in entries if isinstance(entry.get("seq"), int)), default=0)
        if last < st.ingested:
            st.ingested = 0
            st.journal_restarts += 1
        return entries

    def _entry_name(self, seq: int) -> str:
        restarts = self.state.journal_restarts
        return f"r{restarts}-{seq}" if restarts else str(seq)

    def _settled_uwis(self) -> tuple[list[str], dict[str, list[str]], list[str]]:
        if self.box is None:
            return [], {}, []
        state = read_state(self.state.supervisor_id)
        awaiting = uwi_watch.awaiting(state)
        return uwi_answers.find_settled(self.box, awaiting, state) if awaiting else ([], {}, [])

    def _claim_early_end(self, session_id: str) -> tuple[int, Mapping[str, Any]] | None:
        st = self.state
        st.pending = [item for item in st.pending if item.get("session") != session_id]
        for entry in self._journal():
            seq, row = entry.get("seq"), entry.get("row")
            if not isinstance(seq, int) or seq > st.ingested or not isinstance(row, Mapping):
                continue
            if row.get("session_id") == session_id and _turn_end(entry):
                return seq, row
        return None

    def _discard(self, session_id: str) -> None:
        st = self.state
        self._claim_early_end(session_id)
        st.audit_discarded = [*st.audit_discarded, session_id][-10:]
        self._save()
        self.ops.stop(session_id)

    def _claim_messages(self, now: float) -> bool:
        st = self.state
        if self.box is None or not message_box.available(self.box):
            return False
        if self._box_polled_at is not None and now - self._box_polled_at < MESSAGE_POLL_SECONDS:
            return False
        self._box_polled_at = now
        held = frozenset(str(row["id"]) for row in st.kept)
        leaving = st.drain is not None or (self.directory / "stop.json").exists()
        try:
            view = message_box.claim(self.box, st.supervisor_id, now=now, held=held, draining=leaving)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, filelock.Timeout) as error:
            print(
                "WARNING process-loop: "
                f"共有の受付の伝言を確かめられなかった（次の点検で確かめ直す）: {redact_secrets(str(error))}",
                flush=True,
            )
            return False
        if view is None:
            return False
        judgment = view.judge(st.messages_done, now - retention.RETENTION_SECONDS)
        for stem in judgment.deliver:
            self._ingest_message(stem, view)
        changed = bool(judgment.deliver) or judgment.done != st.messages_done
        st.messages_done = judgment.done
        return changed

    def _ingest_message(self, stem: str, view: message_box.View) -> None:
        """渡るのを待つ対象は届くかもしれないため、結果が決まるまで残し、届いていても一覧へ入れず、送り直さない。
        pyfltr: allow-comment(判断の理由)
        """
        st = self.state
        raw = view.messages.get(stem) or {}
        ident = message_box.ident_of(stem, raw)
        if not any(isinstance(raw.get(key), str) for key in ("text", "release", "note")):
            st.pending.append({"id": ident, "text": f"（読めない伝言 {stem}.json）"})
            return
        revokes = view.ancestors(stem)
        held = st.held_wake_items()
        waiting = {item["id"]: item for item in st.pending}
        shown: str | None = None
        for target in revokes:
            if target in waiting and target not in held:
                shown = waiting[target].get("replaces")
                break
            if view.received(target):
                shown = target
                break
        st.pending = [item for item in st.pending if item["id"] not in revokes or item["id"] in held]
        for item in st.pending:
            if item["id"] in revokes:
                item["superseded"] = True
        if "release" in raw:
            if shown is not None:
                cancellation: PendingItem = {"id": ident, "release": shown, "revokes": revokes}
                if raw.get("note"):
                    cancellation["note"] = raw["note"]
                st.pending.append(cancellation)
            return
        item: PendingItem = {"id": ident}
        for key in ("text", "note", "said_at", "until"):
            if raw.get(key) is not None:
                item[key] = raw[key]
        if view.broadcast(stem):
            item["keep"] = True
        if revokes:
            item["revokes"] = revokes
            if shown is not None:
                item["replaces"] = shown
            kept = {str(row["id"]): row for row in st.kept}
            conditions = ((view.record(target) or kept.get(target) or {}).get("until") for target in revokes)
            if "until" not in item and (until := next(filter(None, conditions), None)):
                item["until"] = until
        st.pending.append(item)

    def _drop_superseded(self) -> None:
        held = self.state.held_wake_items()
        self.state.pending = [item for item in self.state.pending if not item.get("superseded") or item["id"] in held]

    def _apply_kept(self, items: list[PendingItem], now: float) -> None:
        st = self.state
        before = list(st.kept)
        for item in items:
            revoked = {*item.get("revokes", ()), item.get("release"), item.get("replaces")}
            index = next((i for i, row in enumerate(st.kept) if row["id"] in revoked), len(st.kept))
            conditions = (row.get("until") for row in st.kept if row["id"] in revoked)
            replaced_until = next(filter(None, conditions), None)
            st.kept = [row for row in st.kept if row["id"] not in revoked]
            if (
                item.get("keep")
                and not item.get("superseded")
                and "text" in item
                and all(row["id"] != item["id"] for row in st.kept)
            ):
                row: KeptInstruction = {"id": item["id"], "text": item["text"], "at": now}
                if item.get("said_at") is not None:
                    row["said_at"] = item["said_at"]
                if until := item.get("until") or replaced_until:
                    row["until"] = until
                st.kept.insert(index, row)
        if st.kept != before:
            self._write_contract()

    def _remember_reports(self, body: str | None) -> None:
        for path in supervisor_lines.report_paths(supervisor_lines.read_body(body)):
            if path not in self.state.reported:
                self.state.reported = [*self.state.reported, path][-REPORTED_LIMIT:]

    def _repeats_report(self, body: str | None) -> bool:
        lines = [line for line in (supervisor_lines.read_body(body) or "").splitlines() if line.strip()]
        return (
            len(lines) == 2
            and lines[0].strip() in PHASE_HEADINGS
            and bool(paths := supervisor_lines.report_paths(lines[1]))
            and paths[0] in self.state.reported
        )

    def _keep_body(self, seq: int, source: object, suffix: str = "") -> str | None:
        if not isinstance(source, str):
            return None
        target = self.directory / "events" / f"{self._entry_name(seq)}{suffix}.md"
        if not target.exists():
            try:
                text = pathlib.Path(source).read_text(encoding="utf-8", errors="replace")
            except OSError:
                return source
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(target, text)
        return str(target)


def _notice_improvements(session: object, text: str) -> list[str]:
    prefix = f'<atk-auto source="agents-notify" kind="delivery" from="delegate:{session}">'
    if not isinstance(session, str) or not session or not text.startswith('<atk-auto source="agents-notify" '):
        return runtime_inserted.reported_improvement_lines(text)
    body = without_fenced_blocks(text.splitlines())
    lines: list[str] = []
    depth = 0
    start = 0
    for index, line in enumerate(body):
        if line.startswith("<atk-auto ") and line.endswith(">") and line.count(">") == 1:
            if not depth:
                start = index
            depth += 1
        elif line == "</atk-auto>" and depth:
            depth -= 1
            if not depth and body[start] == prefix:
                lines.extend(runtime_inserted.reported_improvement_lines("\n".join(body[start + 1 : index])))
    return lines


def _capture_improvements(session: object, result: str | None = None, notices: str | None = None) -> int:
    found: list[tuple[str, str]] = []
    for body in (result, notices):
        if body is None:
            continue
        try:
            text = pathlib.Path(body).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = _notice_improvements(session, text) if body == notices else runtime_inserted.reported_improvement_lines(text)
        found.extend((line, body) for line in lines)
    if not found:
        return 0
    try:
        intake_status.capture_unsorted(str(session), found)
    except (OSError, ValueError, filelock.Timeout) as error:
        print(
            f"WARNING process-loop: 改善点を受付へ保存できない: {type(error).__name__}: {redact_secrets(str(error))}",
            flush=True,
        )
        return len({line for line, _ in found})
    return 0


def _notice(entry: Mapping[str, Any]) -> bool:
    return any(isinstance(key, str) and key.startswith("notice:") for key in entry.get("keys") or ())


_REPEATABLE_KEYS = {"id", "session", "status", "body", "next_action"}
PHASE_HEADINGS = frozenset({"引き渡し完了", "統合完了"})
REPORTED_LIMIT = 50
MESSAGE_POLL_SECONDS = 60.0


def _turn_end(entry: Mapping[str, Any]) -> bool:
    return any(isinstance(key, str) and key.startswith("end:") for key in entry.get("keys") or ())
