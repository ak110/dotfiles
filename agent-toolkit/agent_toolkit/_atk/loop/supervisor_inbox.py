"""スーパーバイザーが待機記録・受付箱から配送する項目を取り込む処理。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import shutil
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from agent_toolkit._atk.loop.supervisor_audit import Audits
from agent_toolkit._common import runtime_inserted, session_registry_state
from agent_toolkit._common.atomic_file import atomic_write


class Inbox(Audits):
    """配送する項目の取り込み。`Supervisor`が継承する。  pyfltr: allow-comment"""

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

    def _ingest(self) -> None:
        """待機記録の新しい行とユーザーの伝言を項目として状態へ写す。写した後に受付のファイルを移す。

        待機記録はrootの木の全ての待機が案内した行を持つ。項目にするのはスーパーバイザー宛てのturn終了と
        担当の`atk agents notify`の通知（委譲元の判断が要る事項に限る契約）で、他の担当宛ての行はその担当が
        受け取り済みであり、API再試行の案内など他の行は起こす契機に含めない。読み位置は全行で進める。  pyfltr: allow-comment
        """
        st = self.state
        known = {item["id"] for item in st.pending}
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
        inbox = sorted((self.directory / "inbox").glob("*.json")) if (self.directory / "inbox").is_dir() else []
        for path in inbox:
            if f"msg-{path.stem}" not in known and f"release-{path.stem}" not in known:
                self._ingest_message(path)
        if not entries and not inbox:
            return
        self._save()
        sent = self.directory / "inbox" / "sent"
        for path in inbox:
            sent.mkdir(parents=True, exist_ok=True)
            shutil.move(path, sent / path.name)

    def _ingest_message(self, path: pathlib.Path) -> None:
        """受付箱の1件を項目にする。取り消しと置き換えは、未配達の対象を配達せずに取り下げる。  pyfltr: allow-comment

        配達済みの対象の取り消しは定型の知らせの項目にし、続けて守る指示の契約の節は知らせが届いた時に直す。
        """
        st = self.state
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            raw = None
        if not isinstance(raw, dict) or not isinstance(raw.get("text") or raw.get("release"), str):
            st.pending.append({"id": f"msg-{path.stem}", "text": f"（読めない伝言 {path.name}）"})
            return
        target = raw.get("release") or raw.get("replaces")
        withdrawn = next((item for item in st.pending if isinstance(target, str) and item["id"] == target), None)
        if withdrawn is not None:
            st.pending.remove(withdrawn)
        if "release" in raw:
            # 取り下げた置き換えが指していた配達済みの指示も、ユーザーは取り消している。  # pyfltr: allow-comment
            released = target if withdrawn is None else withdrawn.get("replaces")
            if released is not None:
                st.pending.append({"id": f"release-{path.stem}", "release": released})
            return
        item: dict[str, Any] = {"id": f"msg-{path.stem}", "text": str(raw["text"])}
        for key in ("note", "said_at"):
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


def _turn_end(entry: Mapping[str, Any]) -> bool:
    """turn終了を案内した行か。通知・API再試行など終了でない行と、行の無い旧版のrunの印は除く。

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
