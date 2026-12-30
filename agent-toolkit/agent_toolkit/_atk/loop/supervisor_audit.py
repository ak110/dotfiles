from __future__ import annotations

import datetime
import json
import pathlib
import re
import subprocess
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from agent_toolkit._atk import launch_admission_port, place
from agent_toolkit._atk.loop import audit_requests, periodic, scheduled_release, supervisor_payg
from agent_toolkit._atk.loop.failure_kinds import AUDIT_QUERY
from agent_toolkit._atk.loop.supervisor_records import (
    AUDIT_DIRECTORY,
    AUDIT_HISTORY,
    AUDIT_INTERVAL_SECONDS,
    AUDIT_LABEL,
    AUDIT_LAST,
    AUDIT_NOTHING,
    AUDIT_REQUESTS_SAVED,
    AUDIT_ROLE,
    AUDIT_TIMEOUT_SECONDS,
    FINISHING_REASON,
    LAUNCH_TIMEOUT_SECONDS,
    AuditArguments,
    Launch,
    Operations,
    SessionInfo,
    State,
)
from agent_toolkit._atk.loop.supervisor_streaks import FailureStreaks
from agent_toolkit._atk.loop_state import place_status
from agent_toolkit._common import claude_quota_guard, process_tree, quota_failure, runtime_inserted
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt, redact_secrets

AUDIT_MODEL_TYPE = "review"
_REMOTE_RECHECK_SECONDS = 300
_TURN_SECONDS = 600
_SAME_START_SECONDS = 120

_REPORT_FIELD = re.compile(r"(?![-|\s])([^:：（(]+)(?:（[^）]*）|\([^)]*\))?[:：]")
_NEXT_AUDIT_FIELDS = frozenset({"点検できた場所", "次回比べる値", "前回の指摘の処置", "点検できなかった範囲"})
"""返却の形（`skills/delegate/roles/process-loop-audit.subagent.md`「出力」）と、そろえて変える。 pyfltr: allow-comment(連動先)"""


def _execution_exhausted(now: float) -> bool:
    del now
    launch_admission = launch_admission_port.admissions()

    try:
        admissions = launch_admission.evaluate("execute")
        return bool(admissions) and launch_admission.next_candidate(admissions) is None
    except OSError, ValueError, RuntimeError:
        return False


def local_key() -> str:
    here = place.current()
    return f"{here}[{here.system}]"


def _silenced(previous: list[str], remotes: list[place_status.RemoteState], failed: bool) -> list[str]:
    if failed:
        return list(previous)
    unanswered = {remote.host for remote in remotes if remote.state == place_status.UNANSWERED}
    return [host for host in previous if host in unanswered]


def _goes_first(one: tuple[str, float | None], other: tuple[str, float | None]) -> bool:
    """前の監査が古い場所から先に始める。ほぼ同時に始めた時は、照会の遅れで両方の判断が食い違うため、名前の順にする。
    pyfltr: allow-comment(判断の理由)
    """
    (name, started), (other_name, other_started) = one, other
    gap = (other_started or 0) - (started or 0)
    return name < other_name if abs(gap) < _SAME_START_SECONDS else gap > 0


def _remote_text(remote: place_status.RemoteState) -> str:
    text = str(remote)
    audit = remote.audit
    if remote.state == place_status.RUNNING and audit:
        age = audit.get("age")
        age_text = f"{int(age)}秒前" if isinstance(age, (int, float)) else "開始時刻不明"
        text += f"（監査 {audit.get('status')} {age_text}、対象 {','.join(map(str, audit.get('places') or [])) or 'なし'}）"
    return text


def _paced(now: float) -> bool:
    try:
        window, _ = claude_quota_guard.observed(now=now)
        if claude_quota_guard.stale(window, now=now):
            return False
        block = launch_admission_port.admissions().claude_new_work_block()
        return block is not None and block.cause == "pace"
    except OSError, ValueError, RuntimeError:
        return False


class Audits(FailureStreaks):
    directory: pathlib.Path
    ops: Operations
    state: State
    box: pathlib.Path | None
    _orchestrator_seen: tuple[str, SessionInfo] | None = None

    if TYPE_CHECKING:

        def _save(self) -> None: ...

        def _periodic_done(self) -> dict[str, float]: ...

        def _claim_early_end(self, session_id: str) -> tuple[int, Mapping[str, Any]] | None: ...

    def _due_jobs(self, now: float) -> list[periodic.Due]:
        st = self.state
        due = periodic.due_jobs(
            self._periodic_done(),
            st.periodic_sent,
            st.periodic_origin,
            (attempt["periodic"] for attempt in st.wake_attempts.values()),
            now,
            pressed=lambda: self.ops.quota_pressed(now),
            publishing=self.ops.publishing_place,
            draining=st.drain is not None,
        )
        return [item for item in due if not item.job.command]

    def _plan_audit(self, now: float) -> bool:
        st = self.state
        if now < st.audit_retry_at:
            return False
        local = local_key()
        places = {local: ""}
        failure = ""
        try:
            remotes = self.ops.audit_remotes()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            remotes = []
            failure = type(error).__name__
        running: list[str] = []
        latest: tuple[str, float] | None = None
        earlier: list[str] = []
        for remote in remotes:
            if remote.state != place_status.RUNNING or not remote.system:
                continue
            key = f"{remote.name}[{remote.system}]"
            if key == local:
                continue
            places[key] = remote.host
            running.append(remote.host)
            audit = remote.audit or {}
            age = audit.get("age")
            started = now - age if isinstance(age, (int, float)) else None
            if _goes_first((key, started), (local, st.audit_started_at)):
                earlier.append(key)
            if (
                started is not None
                and started <= now
                and (latest is None or started > latest[1])
                and audit.get("status") in ("running", "success")
                and isinstance(audit.get("places"), list)
                and local in audit["places"]
            ):
                latest = (key, started)
        turn = AUDIT_INTERVAL_SECONDS + _TURN_SECONDS * len(earlier)
        own_turn = (st.audit_started_at or 0) + turn
        observed = "、".join(map(_remote_text, remotes)) or (f"照会できない（{failure}）" if failure else "別の場所なし")
        if latest is not None and now < latest[1] + turn:
            key, started = latest
            return self._postpone_audit(
                min(now + _TURN_SECONDS, started + turn), f"{observed}。{key}の監査に任せて見送る", running, deferred_to=key
            )
        if earlier and now < own_turn:
            return self._postpone_audit(
                own_turn, f"{observed}。直前にこの場所が監査したため、{'、'.join(earlier)}が先に始めるのを待つ", running
            )
        # 稼働中だった相手の一時的な無応答で監査が重なるため、1回だけ照会し直す。 pyfltr: allow-comment(判断の理由)
        # 照会し直しが遅れた時の無応答は、新しい1回として扱う。 pyfltr: allow-comment(判断の理由)
        rechecked = st.audit_rechecking if now - st.audit_retry_at <= 2 * _REMOTE_RECHECK_SECONDS else []
        silent = _silenced(st.audit_running_hosts, remotes, bool(failure))
        if [host for host in silent if host not in rechecked]:
            # 相手も同じ時刻に照会し直しうるため、直前に監査した場所は相手より後にする。 pyfltr: allow-comment(判断の理由)
            retry_at = max(now + _REMOTE_RECHECK_SECONDS, own_turn + _TURN_SECONDS)
            return self._postpone_audit(
                retry_at,
                f"{observed}。直前に稼働中だった{'、'.join(silent)}が答えないため、{int(retry_at - now)}秒後に照会し直す",
                st.audit_running_hosts,
                rechecking=silent,
            )
        print(f"process-loop: 監査役の起動の判断: {observed}。監査役を起動する（点検する場所 {', '.join(places)}）", flush=True)
        st.audit_deferred_to = None
        st.audit_retry_at = 0
        st.audit_running_hosts = running
        st.audit_rechecking = []
        st.audit_places = places
        return True

    def _postpone_audit(
        self,
        retry_at: float,
        reason: str,
        running: list[str],
        *,
        deferred_to: str | None = None,
        rechecking: list[str] | None = None,
    ) -> bool:
        st = self.state
        st.audit_deferred_to = deferred_to
        st.audit_retry_at = retry_at
        st.audit_running_hosts = running
        st.audit_rechecking = rechecking or []
        print(f"process-loop: 監査役の起動の判断: {reason}", flush=True)
        self._save()
        return False

    def _audit(self, now: float) -> None:
        """監査役はスーパーバイザーが起動し、結果はスーパーバイザーがオーケストレーターへ渡す。
        オーケストレーターに起動と受領を任せると、都合の悪い指摘を起動しないか、受け取っても処置せずに済ませ
        られるためである。 pyfltr: allow-comment(判断の理由)
        """
        st = self.state
        if st.audit_session is not None:
            assert st.audit_started_at is not None
            if st.audit_ended or now - st.audit_started_at >= AUDIT_TIMEOUT_SECONDS:
                if not st.audit_ended:
                    status = self.ops.info(st.audit_session).status
                    print(
                        "WARNING process-loop: "
                        f"監査役{st.audit_session}の終了を{AUDIT_TIMEOUT_SECONDS}秒受け取れないため破棄する"
                        f"（照会した状態: {status or '不明'}）",
                        flush=True,
                    )
                    self._record_audit_failure(now, f"timeout: {AUDIT_TIMEOUT_SECONDS}秒応答なし（状態 {status or '不明'}）")
                self.ops.stop(st.audit_session)
                st.audit_session = None
                st.audit_ended = False
                self._save()
            return
        if not st.audit_launching:
            if (
                st.orchestrator is None
                or st.drain is not None
                or st.launch_wait_engines is not None
                or st.periodic_origin is None
            ):
                return
            since = st.audit_started_at if st.audit_started_at is not None else st.periodic_origin
            undelivered = (
                bool(st.wake_attempts)
                or any(not item.get("quiet") for item in st.pending)
                or any(item.standalone for item in self._due_jobs(now))
            )
            if now - since < AUDIT_INTERVAL_SECONDS or (st.last_wake_at < since and not undelivered):
                return
            quota = self._orchestrator_info().quota
            if quota is not None and quota.kind == quota_failure.USAGE_LIMIT:
                return
            if (
                now - since < 2 * AUDIT_INTERVAL_SECONDS
                and not undelivered
                and st.last_periodic_at is not None
                and st.last_periodic_at >= since
                and (st.last_decision_at is None or st.last_decision_at < since)
                and (_execution_exhausted(now) or _paced(now))
            ):
                return
            if not self._plan_audit(now):
                return
            st.audit_started_at = now
            st.audit_launching = True
            self._save()
        if st.audit_refused_full and st.drain is not None:
            # 満員で断られた起動は受付に残らず、終了待ちの間は頼み直さない。 pyfltr: allow-comment(判断の理由)
            st.audit_launching = st.audit_refused_full = False
            self._save()
            return
        if st.audit_refused_full:
            # 応答を失っても、受け付けられた起動を満員と読まないよう、頼む前に印を下ろす。 pyfltr: allow-comment(判断の理由)
            st.audit_refused_full = False
            self._save()
        key = f"audit:{st.audit_attempt}"
        try:
            payg = supervisor_payg.usable(self.ops.connection_stops(now), AUDIT_MODEL_TYPE)
            launch = self.ops.start(key, self._audit_arguments(payg)) if st.drain is None else self.ops.launch_status(key)
            reason = f"起動を{LAUNCH_TIMEOUT_SECONDS}秒以内に引き受けるプロセスがなかった"
            if (
                launch.state == "pending"
                and now - (st.audit_started_at or now) >= LAUNCH_TIMEOUT_SECONDS
                and self.ops.withdraw(key, reason)
            ):
                launch = Launch("failed", detail=reason)
        except (OSError, ValueError, subprocess.SubprocessError, process_tree.ReclaimError) as error:
            print(
                "WARNING process-loop: "
                f"監査役の起動（{key}）を受け付けさせられない: {redact_secrets(str(error))}。次の点検で同じ起動を照会し直す",
                flush=True,
            )
            self._failure_continues(now, AUDIT_QUERY, type(error).__name__, str(error))
            return
        self._failure_ended(AUDIT_QUERY)
        st.audit_refused_full = launch.state == "full"
        if launch.state == "started" and launch.session_id:
            st.audit_session = launch.session_id
            st.audit_started_at = now
            if (early := self._claim_early_end(launch.session_id)) is not None:
                self._receive_audit(*early, now)
        elif launch.state == "full":
            # 満員の間を含めると、受け付けられた直後に、引き受けが遅いと誤って取り下げる。 pyfltr: allow-comment(判断の理由)
            st.audit_started_at = now
            self._save()
            return
        elif launch.state == "pending":
            return
        else:
            self._record_audit_failure(now, f"failed: {launch.detail}" if launch.detail else "failed")
            print(
                f"WARNING process-loop: 監査役を起動できない: {redact_secrets(launch.detail)}。次の間隔で起動し直す",
                flush=True,
            )
        st.audit_attempt += 1
        st.audit_launching = False
        self._save()

    def _orchestrator_info(self) -> SessionInfo:
        orchestrator = self.state.orchestrator
        assert orchestrator is not None
        seen = self._orchestrator_seen
        if seen is None or seen[0] != orchestrator:
            seen = (orchestrator, self.ops.info(orchestrator))
            self._orchestrator_seen = seen
        return seen[1]

    def _audit_arguments(self, payg: list[str] | None = None) -> AuditArguments:
        directory = self.directory / AUDIT_DIRECTORY
        directory.mkdir(exist_ok=True)
        last = directory / AUDIT_LAST
        arguments: AuditArguments = {
            "cwd": str(directory),
            "role": AUDIT_ROLE,
            "label": AUDIT_LABEL,
            "claude_quota_override": FINISHING_REASON,
            "params": {
                "スーパーバイザーの記録": str(self.directory),
                "前回の監査結果": str(last) if last.is_file() else "なし",
            },
        }
        if targets := self.state.audit_places:
            arguments["params"]["点検する場所"] = json.dumps(targets, ensure_ascii=False, sort_keys=True)
        if history := scheduled_release.history(self.directory):
            atomic_write(directory / "releases.txt", "\n".join(history))
        if payg:
            arguments["payg_only_engines"] = payg
        return arguments

    def _record_audit_failure(self, now: float, reason: str) -> None:
        st = self.state
        st.audit_failure_count += 1
        st.audit_last_failure_at = now
        compact = diagnostic_excerpt(reason, collapse_whitespace=True, prefix_chars=200).strip()
        st.audit_last_failure_reason = compact or "理由不明"

    def _receive_audit(self, seq: int, row: Mapping[str, Any], now: float) -> None:
        st = self.state
        st.audit_ended = True
        source = row.get("agent_message_path")
        try:
            text = pathlib.Path(str(source)).read_text(encoding="utf-8", errors="replace") if source else ""
        except OSError:
            text = ""
        if row.get("status") != "completed" or not text:
            status = row.get("status")
            error = row.get("error")
            detail = f"状態 {status}" if status is not None else "状態 不明"
            if isinstance(error, Mapping):
                summary = error.get("message") or error.get("detail") or error.get("resultContract") or str(error)
                detail = f"{detail}: {summary}"
            elif error:
                detail = f"{detail}: {error}"
            else:
                detail = f"{detail}: 結果を返さずに終了"
            self._record_audit_failure(now, detail)
            print(
                f"WARNING process-loop: 監査役{st.audit_session}が結果を返さずに終わった（状態 {status}）。"
                f"セッションを破棄して次の間隔で起動し直す。原因はatk agents logs {st.audit_session}で確かめる",
                flush=True,
            )
            return
        checked: set[str] = set()
        for line in text.splitlines():
            if (field := _REPORT_FIELD.match(line)) and field[1].strip() == "点検できた場所":
                checked = {name.strip() for name in line[field.end() :].split(",")}
                break
        st.audit_places = {key: host for key, host in st.audit_places.items() if key in checked}
        st.audit_succeeded_at = now
        st.audit_failure_count = 0
        st.audit_last_failure_at = None
        st.audit_last_failure_reason = None
        if saved := audit_requests.deliver(self.box, text):
            text = "\n".join([text.rstrip(), "", AUDIT_REQUESTS_SAVED, *saved, ""])
        directory = self.directory / AUDIT_DIRECTORY
        atomic_write(directory / AUDIT_LAST, text)
        history = directory / AUDIT_HISTORY
        history.mkdir(exist_ok=True)
        stamp = datetime.datetime.fromtimestamp(now).astimezone().strftime("%Y%m%d-%H%M%S")
        atomic_write(history / f"{stamp}.md", text)
        quiet = any(line.strip() == AUDIT_NOTHING for line in text.splitlines())
        st.pending.append({"id": f"audit-{seq}", "audit": self._orchestrator_part(text), "quiet": quiet})

    def _orchestrator_part(self, text: str) -> str:
        """届いた本文はオーケストレーターの会話が続く間、要求のたびに読み直されるため、次の監査役だけが使う欄を除く。
        pyfltr: allow-comment(判断の理由)
        """
        kept: list[str] = []
        omitted = False
        for line in text.splitlines():
            if (field := _REPORT_FIELD.match(line)) is not None:
                omitted = field[1].strip() in _NEXT_AUDIT_FIELDS
            if not omitted or runtime_inserted.IMPROVEMENT_MARKER in line:
                kept.append(line)
        last = self.directory / AUDIT_DIRECTORY / AUDIT_LAST
        return "\n".join(kept).strip() + f"\n次の監査役向けの控えを含む全文（次の監査まで残る）: {last}"
