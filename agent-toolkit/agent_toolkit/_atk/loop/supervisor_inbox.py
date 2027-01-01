from __future__ import annotations

import json
import pathlib
import sqlite3
import subprocess
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import filelock

from agent_toolkit._atk.loop import agent_names, intake_status, message_box, retention, update_digest, user_awis
from agent_toolkit._atk.loop.supervisor_audit import Audits
from agent_toolkit._atk.loop.supervisor_lines import read_body
from agent_toolkit._atk.loop.supervisor_records import PendingItem
from agent_toolkit._atk.wi import provisional, uwi_answers
from agent_toolkit._common import agents_db, delivery_diagnostic, quota_failure, runtime_inserted, uwi_watch
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._common.session_state import read_state
from agent_toolkit._git import command as git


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

    def _keeps_judgment(self, session: object) -> bool:
        """ランナーの担当は交代の後もIDが同じで、控えると前の会話の判定を後任に使ってしまう。
        pyfltr: allow-comment(判断の理由)
        """
        return isinstance(session, str) and session in self.orchestrator_sessions() and not agents_db.is_agent_id(session)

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
            judged = row.get(quota_failure.JOURNAL_KEY)
            if self._keeps_judgment(session) and isinstance(judged, Mapping) and _turn_end(entry):
                st.quota_seen[str(session)] = dict(judged)
            if session is not None and session == st.audit_session:
                if _turn_end(entry):
                    self._receive_audit(entry["seq"], row, now)
            elif (
                (row.get("undelivered_reply") if session in own else not _turn_end(entry))
                and entry.get("recipient") == st.supervisor_id
                and _notice(entry)
            ):
                item = {
                    "id": f"notice-{self._entry_name(entry['seq'])}",
                    "session": session,
                    "notice": True,
                    "body": self._keep_body(entry["seq"], row.get("notice_path")),
                }
                _add_agent_info(item)
                _capture_improvements(item, notices=item["body"])
                st.pending.append(item)
            elif session not in own and entry.get("recipient") == st.supervisor_id and _turn_end(entry):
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
                _add_agent_info(item)
                _capture_improvements(item, item["body"], notices)
                st.pending.append(item)
            st.ingested = entry["seq"]
        claimed = self._poll_box(now)
        finished, answered, keys = self._settled_uwis()
        for target_repo, filenames in sorted(answered.items()):
            for filename in filenames:
                key = next((key for key in keys if key.partition("#")[0] == filename), filename)
                prev = uwi_answers.last_delegate_handler(self.box, filename) if self.box is not None else None
                self._add_uwi(
                    user_awis.Post(
                        filename,
                        target_repo,
                        key,
                        held=self.box is not None and uwi_answers.held_by_delegate(self.box, filename),
                        choice_only=self.box is not None and uwi_answers.only_choices_pending(self.box, filename),
                        prev_host=prev.host if prev is not None else None,
                        prev_session=prev.session if prev is not None else None,
                    )
                )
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
        box = self.box
        awaiting = [name for name in uwi_watch.awaiting(state) if not uwi_answers.handled_elsewhere(box, name)]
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

    def _poll_box(self, now: float) -> bool:
        if self.box is None or not message_box.available(self.box):
            return False
        if self._box_polled_at is not None and now - self._box_polled_at < MESSAGE_POLL_SECONDS:
            return False
        self._box_polled_at = now
        leaving = self.state.drain is not None or (self.directory / "stop.json").exists()
        claimed = self._claim_messages(self.box, now, leaving=leaving)
        if claimed is None:
            return False
        try:
            flushed = self._flush_deferred_uwi_posts(self.box, now, leaving=leaving)
            return self._find_user_changes(self.box, now, leaving=leaving) or flushed or claimed
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            print(
                "WARNING process-loop: "
                f"ユーザーが書いたAWIを確かめられなかった（次の点検で確かめ直す）: {redact_secrets(str(error))}",
                flush=True,
            )
            return claimed

    def _find_user_changes(self, box: pathlib.Path, now: float, *, leaving: bool) -> bool:
        """止まる場所は、答える前に止まりうるため、AWIを受け取らずに見た位置も進めない（続ける時に拾う）。
        初めて動く場所では、前からあるAWIへ一斉に答えないよう、今の位置から始める。 pyfltr: allow-comment(判断の理由)
        """
        st = self.state
        head = user_awis.head(box)
        changed = False
        seen = st.awis_seen
        if head != seen and not leaving:
            changes = user_awis.find(box, seen, head) if seen is not None and self._known(box, seen) else None
            for found in changes.awis if changes is not None else ():
                item: PendingItem = {
                    "id": f"awi-{pathlib.PurePath(found.name).stem}",
                    "awi": found.name,
                    "target_repo": found.repo or "",
                }
                if found.commented:
                    item["id"] += f"-{head[:8]}"
                    item["commented"] = True
                prev = uwi_answers.last_delegate_handler_for_wi(box, found.name)
                if prev is not None:
                    item["prev_host"] = prev.host
                    item["prev_session"] = prev.session
                st.pending.append(item)
            st.awis_seen = head
            changed = True
            if changes is not None:
                self._offer_posts(changes, now)
        policies = {path: list(policy) for path, policy in provisional.user_instructions(box).items()}
        if policies == st.user_policies:
            return changed
        if (before := st.user_policies) is not None:
            rows = {
                "増えた": policies.keys() - before.keys(),
                "変わった": {path for path in policies.keys() & before.keys() if policies[path] != before[path]},
                "外れた": before.keys() - policies.keys(),
            }
            names = {label: sorted(pathlib.PurePath(path).name for path in paths) for label, paths in rows.items()}
            st.pending.append({"id": f"policies-{head[:8]}", "policies": names})
        st.user_policies = policies
        return True

    def _offer_posts(self, changes: user_awis.Changes, now: float) -> None:
        st = self.state
        recorded = read_state(st.supervisor_id)
        posts = [post for post in changes.posts if not uwi_answers.delivered(recorded, post.key)]
        for post in posts:
            self._add_uwi(post)
        for post in changes.deferred:
            if uwi_answers.delivered(recorded, post.key):
                continue
            if any(entry.get("key") == post.key for entry in st.deferred_uwi_posts):
                continue
            st.deferred_uwi_posts.append(
                {
                    "name": post.name,
                    "repo": post.repo,
                    "key": post.key,
                    "held": post.held,
                    "choice_only": post.choice_only,
                    "prev_host": post.prev_host,
                    "prev_session": post.prev_session,
                    "due_at": now + 300.0,
                }
            )
        if posts:
            # 届けた印を先に付けると、保存の前に落ちた時に知らせを失う。 pyfltr: allow-comment(判断の理由)
            self._save()
        closed = [name for name in changes.closed if uwi_answers.tracked(recorded, name)]
        if changes.closed:
            closed_set = set(changes.closed)
            st.deferred_uwi_posts = [entry for entry in st.deferred_uwi_posts if entry.get("name") not in closed_set]
        if posts or closed:
            uwi_answers.forget(st.supervisor_id, closed, {}, [post.key for post in posts])

    def _flush_deferred_uwi_posts(self, box: pathlib.Path, now: float, *, leaving: bool) -> bool:
        st = self.state
        if leaving or not st.deferred_uwi_posts:
            return False
        remaining: list[dict[str, Any]] = []
        ready: list[user_awis.Post] = []
        recorded = read_state(st.supervisor_id)
        changed = False
        for entry in st.deferred_uwi_posts:
            if float(entry.get("due_at", 0.0)) > now:
                remaining.append(entry)
                continue
            changed = True
            name, key = str(entry["name"]), str(entry["key"])
            if uwi_answers.delivered(recorded, key) or not user_awis.still_unclaimed(box, name, key):
                continue
            ready.append(
                user_awis.Post(
                    name,
                    str(entry["repo"]),
                    key,
                    bool(entry.get("held")),
                    bool(entry.get("choice_only")),
                    prev_host=entry.get("prev_host"),
                    prev_session=entry.get("prev_session"),
                )
            )
        st.deferred_uwi_posts = remaining
        for post in ready:
            self._add_uwi(post)
        if ready:
            self._save()
            uwi_answers.forget(st.supervisor_id, [], {}, [post.key for post in ready])
        return changed

    def _add_uwi(self, post: user_awis.Post) -> None:
        ident = f"uwi-{post.key}"
        if any(item["id"] == ident for item in self.state.pending):
            return
        item: PendingItem = {"id": ident, "uwi_answered": post.name, "target_repo": post.repo}
        if post.choice_only:
            item["choice_only"] = True
        if post.held:
            item["held"] = True
        if post.prev_host:
            item["prev_host"] = post.prev_host
        if post.prev_session:
            item["prev_session"] = post.prev_session
        self.state.pending.append(item)

    @staticmethod
    def _known(box: pathlib.Path, commit: str) -> bool:
        return git.query(["cat-file", "-e", f"{commit}^{{commit}}"], box, absent=(128,)) is not None

    def _drop_settled_awis(self) -> None:
        if self.box is None:
            return
        held = self.state.held_wake_items()
        self.state.pending = [
            item
            for item in self.state.pending
            if "awi" not in item
            or item["id"] in held
            or user_awis.waiting(self.box, item["awi"], commented=item.get("commented", False))
        ]

    def _claim_messages(self, box: pathlib.Path, now: float, *, leaving: bool) -> bool | None:
        st = self.state
        try:
            view = message_box.claim(box, st.supervisor_id, now=now, draining=leaving)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, filelock.Timeout) as error:
            print(
                "WARNING process-loop: "
                f"共有の受付の伝言を確かめられなかった（次の点検で確かめ直す）: {redact_secrets(str(error))}",
                flush=True,
            )
            return None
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
        if raw.get("keep"):
            item["keep"] = True
        if revokes:
            item["revokes"] = revokes
            if shown is not None:
                item["replaces"] = shown
            conditions = ((view.record(target) or {}).get("until") for target in revokes)
            if "until" not in item and (until := next(filter(None, conditions), None)):
                item["until"] = until
        st.pending.append(item)

    def _drop_superseded(self) -> None:
        held = self.state.held_wake_items()
        self.state.pending = [item for item in self.state.pending if not item.get("superseded") or item["id"] in held]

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


def _add_agent_info(item: PendingItem) -> None:
    try:
        row = agents_db.read(str(item.get("session")))
    except OSError, sqlite3.Error:
        return
    if row is not None and row.get("label"):
        item["agent_name"] = agent_names.name(row)
        if (
            item.get("status") == "completed"
            and not {"notices", "diagnostic", "next_action"}.intersection(item)
            and row.get("turn_seq") == 1
            and update_digest.is_check(row.get("prompt"))
            and (read_body(item.get("body")) or "").splitlines() == update_digest.CLEAN_RESULT.splitlines()
        ):
            item["quiet"] = True


def _capture_improvements(item: PendingItem, result: str | None = None, notices: str | None = None) -> None:
    session = item.get("session")
    found: list[tuple[str, str]] = []
    for body in (result, notices):
        if body is None:
            continue
        try:
            text = pathlib.Path(body).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = (
            runtime_inserted.notice_improvements(session, text)
            if body == notices
            else runtime_inserted.reported_improvement_lines(text)
        )
        found.extend((line, body) for line in lines)
    if not found:
        return
    try:
        item["improvement_ids"] = intake_status.capture_unsorted(str(session), found)
    except (OSError, ValueError, filelock.Timeout) as error:
        print(
            f"WARNING process-loop: 改善点を受付へ保存できない: {type(error).__name__}: {redact_secrets(str(error))}",
            flush=True,
        )
        item["unsaved_improvements"] = len({line for line, _ in found})


def _notice(entry: Mapping[str, Any]) -> bool:
    return any(isinstance(key, str) and key.startswith("notice:") for key in entry.get("keys") or ())


MESSAGE_POLL_SECONDS = 60.0


def _turn_end(entry: Mapping[str, Any]) -> bool:
    return any(isinstance(key, str) and key.startswith("end:") for key in entry.get("keys") or ())
