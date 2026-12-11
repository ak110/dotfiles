"""スーパーバイザーが待機記録・private-notesの共有の受付から配送する項目を取り込む処理。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import subprocess
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import filelock

from agent_toolkit._atk.loop import message_box, retention
from agent_toolkit._atk.loop.supervisor_audit import Audits
from agent_toolkit._atk.wi import uwi_answers
from agent_toolkit._common import quota_failure, runtime_inserted, session_registry_state
from agent_toolkit._common.atomic_file import atomic_write


class Inbox(Audits):
    """配送する項目の取り込み。`Supervisor`が継承する。  pyfltr: allow-comment"""

    box: pathlib.Path | None
    """共有の受付を持つprivate-notes。Noneは伝言を扱わない。  pyfltr: allow-comment"""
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
        """待機記録の新しい行と、共有の受付で配達の印を取った伝言を、項目として状態へ写す。

        待機記録はrootの木のすべての待機が案内した行を持つ。項目にするのはスーパーバイザー宛てのturn終了と
        担当の`atk agents notify`の通知（委譲元の判断が要る事項に限る契約）で、他の担当宛ての行はその担当が
        受け取り済みであり、API再試行の案内など他の行は起こす契機に含めない。読み位置は全行で進める。  pyfltr: allow-comment
        """
        st = self.state
        {item["id"] for item in st.pending}
        own = self.orchestrator_sessions()
        entries = sorted(
            (entry for entry in self.ops.journal() if isinstance(entry.get("seq"), int) and entry["seq"] > st.ingested),
            key=lambda entry: entry["seq"],
        )
        if entries and entries[0]["seq"] > st.ingested + 1 and st.ingested:
            st.pending.append({"id": f"lost-{entries[0]['seq']}", "lost": entries[0]["seq"] - 1 - st.ingested})
        for entry in entries:
            raw = entry.get("row")
            row: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
            session = row.get("session_id")
            if session in own and isinstance(judged := row.get(quota_failure.JOURNAL_KEY), Mapping) and _turn_end(entry):
                # 結果を回収した後の照会には判定が残らないため、回収した待機が記録した判定を控える。  # pyfltr: allow-comment
                st.quota_seen[str(session)] = dict(judged)
            if session is not None and session == st.audit_session:
                if _turn_end(entry):
                    self._receive_audit(entry["seq"], row)
            elif (
                session not in own
                and session not in st.audit_discarded
                and entry.get("recipient") == st.supervisor_id
                and not _turn_end(entry)
                and _notice(entry)
            ):
                item = {
                    "id": f"notice-{entry['seq']}",
                    "session": session,
                    "notice": True,
                    "body": self._keep_body(entry["seq"], row.get("notice_path")),
                }
                if improvements := _improvement_count(item["body"]):
                    item["improvements"] = improvements
                st.pending.append(item)
            elif (
                session not in own
                and session not in st.audit_discarded
                and entry.get("recipient") == st.supervisor_id
                and _turn_end(entry)
            ):
                item = {
                    "id": f"end-{entry['seq']}",
                    "session": session,
                    "status": row.get("status"),
                    "body": self._keep_body(entry["seq"], row.get("agent_message_path")),
                }
                if isinstance(row.get("next_action"), str) and row["next_action"]:
                    item["next_action"] = row["next_action"]
                if notices := self._keep_body(entry["seq"], row.get("notice_path"), suffix="-notices"):
                    item["notices"] = notices
                if improvements := _improvement_count(item["body"], notices):
                    item["improvements"] = improvements
                st.pending.append(item)
            st.ingested = entry["seq"]
        claimed = self._claim_messages(now)
        finished, answered, pruned = self._settled_uwis()
        queued = self._queue_uwi_answers(answered)
        if entries or claimed or queued or pruned:
            self._save()
        # 起こしの項目を保存してから記録を外す。外す保存に失敗しても次の点検で判定し直し、  # pyfltr: allow-comment
        # 項目は重ねない。  # pyfltr: allow-comment
        if finished:
            uwi_answers.forget(st.supervisor_id, finished, answered)

    def _settled_uwis(self) -> tuple[list[str], dict[str, list[str]], bool]:
        """自分の会話IDが投入元として記録したUWIのうち、回答済みと終了済みのものと、項目にした記録を刈ったか。

        オーケストレーターが投入したUWIの投入元はスーパーバイザーの会話IDになり、その会話ではhookが働かないため、
        回答済みかを受付の取得（pull）の後の点検で確かめる。private-notesを扱わない時は確かめない。
        待機記録から外れたUWIは項目にした記録（`uwi_answers_queued`）からも外す。
        pyfltr: allow-comment
        """
        if self.box is None:
            return [], {}, False
        st = self.state
        awaiting = uwi_answers.awaiting(st.supervisor_id)
        kept = [name for name in st.uwi_answers_queued if name in awaiting]
        pruned = kept != st.uwi_answers_queued
        st.uwi_answers_queued = kept
        if not awaiting:
            return [], {}, pruned
        finished, answered = uwi_answers.find_settled(self.box, awaiting)
        return finished, answered, pruned

    def _queue_uwi_answers(self, answered: Mapping[str, list[str]]) -> bool:
        """回答済みのUWIを1件ずつ起こしの項目にする。一度項目にしたUWIは、待機記録から外れるまで重ねない。

        項目はスーパーバイザーの状態に残るため、オーケストレーターが交代しても後任へ届く。
        項目にした記録は項目と同じ保存で残るため、待機記録を外す保存が配送の後まで失敗し続けても二度届けない。
        pyfltr: allow-comment
        """
        st = self.state
        queued = False
        for target_repo, filenames in sorted(answered.items()):
            for filename in filenames:
                if filename in st.uwi_answers_queued:
                    continue
                st.pending.append({"id": f"uwi-{filename}", "uwi_answered": filename, "target_repo": target_repo})
                st.uwi_answers_queued.append(filename)
                queued = True
        return queued

    def _claim_early_end(self, session_id: str) -> tuple[int, Mapping[str, Any]] | None:
        """起動の結果が確定する前に取り込んだ`session_id`の行を担当の項目から除き、turn終了の行があれば返す。

        起動直後に終わった会話の行は、会話IDを照会で知るより先に待機記録へ載り、担当の終了として項目になる。
        2026-12-09、枠切れで数秒で失敗した監査役の終了をこの順序で取りこぼし、1時間後の時間切れと記録した。
        pyfltr: allow-comment
        """
        st = self.state
        st.pending = [item for item in st.pending if item.get("session") != session_id]
        for entry in self.ops.journal():
            seq, row = entry.get("seq"), entry.get("row")
            if not isinstance(seq, int) or seq > st.ingested or not isinstance(row, Mapping):
                continue
            if row.get("session_id") == session_id and _turn_end(entry):
                return seq, row
        return None

    def _discard(self, session_id: str) -> None:
        """見限った起動から後で現れた会話を止め、その会話の行を担当の項目として渡さない。  pyfltr: allow-comment"""
        st = self.state
        self._claim_early_end(session_id)
        st.audit_discarded = [*st.audit_discarded, session_id][-10:]
        self._save()
        self.ops.stop(session_id)

    def _claim_messages(self, now: float) -> bool:
        """共有の受付を`MESSAGE_POLL_SECONDS`ごとに取得し、最初の配達の印を自分が取った伝言を項目にする。

        印の判定が済んだ伝言は`messages_done`に残し、配達し直さない。
        印が保持期間より古い伝言は判定済みの記録から刈り込み、項目にしない（刈り込んだ後に配達し直さないため）。
        取得・pushに失敗したら表示して次の点検で確かめ直す。  pyfltr: allow-comment
        """
        st = self.state
        if self.box is None or not message_box.available(self.box):
            return False
        if self._box_polled_at is not None and now - self._box_polled_at < MESSAGE_POLL_SECONDS:
            return False
        self._box_polled_at = now
        try:
            view = message_box.claim(self.box, st.supervisor_id, now=now)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, filelock.Timeout) as error:
            print(f"共有の受付の伝言を確かめられなかった（次の点検で確かめ直す）: {error}", flush=True)
            return False
        if view is None:
            return False
        cutoff = now - retention.RETENTION_SECONDS
        done = set(st.messages_done)
        changed = False
        for stem in sorted(view.messages):
            mark = view.first.get(stem)
            if stem in done or mark is None:
                continue
            if mark.kind == message_box.DELIVERED and mark.owner == st.supervisor_id and _recent(mark, cutoff):
                self._ingest_message(stem, view)
            st.messages_done.append(stem)
            changed = True
        kept = [stem for stem in st.messages_done if stem in view.first and _recent(view.first[stem], cutoff)]
        if kept != st.messages_done:
            st.messages_done = kept
            changed = True
        return changed

    def _ingest_message(self, stem: str, view: message_box.View) -> None:
        """配達の印を取った1件を項目にする。取り消しと置き換えは、未配達の対象を配達せずに取り下げる。  pyfltr: allow-comment

        対象が取り下げの印で取り下げ済みなら、対象が置き換えていた配達済みの指示を引き継ぐ。
        配達済みの対象の取り消しは定型の知らせの項目にし、続けて守る指示の契約の節は知らせが届いたときに直す。
        """
        raw = view.messages.get(stem) or {}
        ident = message_box.ident_of(stem, raw)
        if not any(isinstance(raw.get(key), str) for key in ("text", "release", "note")):
            self.state.pending.append({"id": ident, "text": f"（読めない伝言 {stem}.json）"})
            return
        target = raw.get("release") or raw.get("replaces")
        inherited = None
        if isinstance(target, str) and view.withdrawn(target):
            replaced, keep = view.inherited(target)
            inherited = {"id": target, "replaces": replaced, "keep": keep}
        if self._message_change_waits(target):
            self.state.pending.append({"id": ident, "message_change": raw, "inherited": inherited})
        else:
            self._queue_message(ident, raw, inherited)

    def _message_change_waits(self, target: object) -> bool:
        if not isinstance(target, str):
            return False
        st = self.state
        return target in st.held_wake_items() or any(item["id"] == target and "message_change" in item for item in st.pending)

    def _release_message_changes(self) -> None:
        for item in list(self.state.pending):
            if "message_change" not in item:
                continue
            raw = item["message_change"]
            target = raw.get("release") or raw.get("replaces")
            if not self._message_change_waits(target):
                self.state.pending.remove(item)
                self._queue_message(item["id"], raw, item.get("inherited"))

    def _queue_message(self, ident: str, raw: Mapping[str, Any], inherited: dict[str, Any] | None) -> None:
        st = self.state
        target = raw.get("release") or raw.get("replaces")
        withdrawn = next((item for item in st.pending if isinstance(target, str) and item["id"] == target), None)
        if withdrawn is not None:
            st.pending.remove(withdrawn)
        else:
            withdrawn = inherited
        if "release" in raw:
            # 取り下げた置き換えが指していた配達済みの指示も、ユーザーは取り消している。  # pyfltr: allow-comment
            released = target if withdrawn is None else withdrawn.get("replaces")
            if released is not None:
                st.pending.append({"id": ident, "release": released})
            return
        item: dict[str, Any] = {"id": ident}
        for key in ("text", "note", "said_at"):
            if raw.get(key) is not None:
                item[key] = raw[key]
        if isinstance(target, str):
            # 未配達の対象は配達せずに取り下げたので、  # pyfltr: allow-comment
            # 新しい伝言はその対象が置き換えていた指示を引き継ぐ。  # pyfltr: allow-comment
            replaced = withdrawn.get("replaces") if withdrawn is not None else target
            if replaced is not None:
                item["replaces"] = replaced
            was_kept = (withdrawn or {}).get("keep") or any(row["id"] == target for row in st.kept)
            item["keep"] = bool(raw.get("keep") or was_kept)
        elif raw.get("keep"):
            item["keep"] = True
        st.pending.append(item)

    def _apply_kept(self, items: list[dict[str, Any]], now: float) -> None:
        """届いた伝言・知らせを、続けて守る指示の一覧へ反映する。  pyfltr: allow-comment"""
        st = self.state
        before = list(st.kept)
        for item in items:
            target = item.get("release") or item.get("replaces")
            index = next((i for i, row in enumerate(st.kept) if row["id"] == target), None)
            if index is not None:
                st.kept.pop(index)
            if item.get("keep") and "text" in item and all(row["id"] != item["id"] for row in st.kept):
                row = {"id": item["id"], "text": item["text"], "at": now}
                if item.get("said_at") is not None:
                    row["said_at"] = item["said_at"]
                st.kept.insert(len(st.kept) if index is None else index, row)
        if st.kept != before:
            self._write_contract()

    def _keep_body(self, seq: int, source: object, suffix: str = "") -> str | None:
        if not isinstance(source, str):
            return None
        target = self.directory / "events" / f"{seq}{suffix}.md"
        if not target.exists():
            try:
                text = pathlib.Path(source).read_text(encoding="utf-8", errors="replace")
            except OSError:
                return source
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(target, text)
        return str(target)


def _improvement_count(*bodies: str | None) -> int:
    """担当の返却と通知の行頭の`気付いた改善点:`の件数。受領turnの扱いを伝言で示すために数える。

    同じ項目の本文どうしで同じ行は1件に統合する（担当は同じ改善点を通知と最終返却に1回ずつ残すため）。  pyfltr: allow-comment
    """
    lines: list[str] = []
    for body in bodies:
        if body is None:
            continue
        try:
            text = pathlib.Path(body).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines += runtime_inserted.reported_improvement_lines(text)
    return len(dict.fromkeys(lines))


def _notice(entry: Mapping[str, Any]) -> bool:
    """担当の`atk agents notify`の通知を案内した行か。  pyfltr: allow-comment"""
    return any(isinstance(key, str) and key.startswith("notice:") for key in entry.get("keys") or ())


MESSAGE_POLL_SECONDS = 60.0
"""共有の受付を取得する間隔。点検（30秒ごと）のたびにremoteと通信しないため。  pyfltr: allow-comment"""


def _recent(mark: message_box.Mark, cutoff: float) -> bool:
    return mark.at is None or mark.at >= cutoff


def _turn_end(entry: Mapping[str, Any]) -> bool:
    """turn終了を案内した行か。通知・API再試行など終了でない行と、行のない旧版のrunの印は除く。

    現行の終了は`end:`の鍵を持つ（同じ配送の通知の鍵が並ぶことがある）。旧版の待機から写した行は
    `legacy-run:<run>:<session>`の鍵を持ち、終了の行だけが終了状態を持つ。  pyfltr: allow-comment
    """
    keys = [key for key in entry.get("keys") or () if isinstance(key, str)]
    if any(key.startswith("end:") for key in keys):
        return True
    raw = entry.get("row")
    row: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    legacy = any(key.startswith("legacy-run:") and key.endswith(f":{row.get('session_id')}") for key in keys)
    return legacy and row.get("status") in session_registry_state.TERMINAL_STATUSES
