"""スーパーバイザーが原則1時間ごとに起動する監査役の起動・回収・受領。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import subprocess
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from agent_toolkit._atk import launch_admission_port, place
from agent_toolkit._atk.loop import audit_requests, periodic, scheduled_release, supervisor_payg
from agent_toolkit._atk.loop.supervisor_records import (
    AUDIT_DIRECTORY,
    AUDIT_INTERVAL_SECONDS,
    AUDIT_LABEL,
    AUDIT_LAST,
    AUDIT_NOTHING,
    AUDIT_REQUESTS_SAVED,
    AUDIT_ROLE,
    AUDIT_TIMEOUT_SECONDS,
    FINISHING_REASON,
    AuditArguments,
    Operations,
    SessionInfo,
    State,
)
from agent_toolkit._atk.loop.supervisor_streaks import FailureStreaks
from agent_toolkit._atk.loop_state import place_status
from agent_toolkit._common import claude_quota_guard, quota_failure
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt, redact_secrets

AUDIT_QUERY = "audit_query"
AUDIT_QUERY_LABEL = "監査役の起動照会"
AUDIT_MODEL_TYPE = "review"
"""監査役の役割文書（`process-loop-audit.subagent.md`）の`model_type`。従量課金の接続の有無をこの工程で判定する。

pyfltr: allow-comment
"""


def _execution_exhausted(now: float) -> bool:
    """新規レーンの候補がすべて今は起動できず、従量課金でも始められないと確かめたときだけ真を返す。  pyfltr: allow-comment

    起動が試す順と候補ごとの可否は、起動と同じ判定（`launch_admission.evaluate`）の結果をそのまま使う。
    """
    del now
    launch_admission = launch_admission_port.admissions()

    try:
        admissions = launch_admission.evaluate("execute")
        # 従量課金の巡も起動と同じ順で判定に含まれる。  pyfltr: allow-comment
        return bool(admissions) and launch_admission.next_candidate(admissions) is None
    except OSError, ValueError, RuntimeError:
        return False


def local_key() -> str:
    here = place.current()
    return f"{here}[{here.system}]"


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
    """監査役の起動と結果の受領。`Supervisor`が継承する。  pyfltr: allow-comment"""

    directory: pathlib.Path
    ops: Operations
    state: State
    box: pathlib.Path | None
    _orchestrator_seen: tuple[str, SessionInfo] | None = None
    """この点検で照会したオーケストレーターと結果。点検の始めに消し、同じ点検の照会を1回にする。  pyfltr: allow-comment"""

    if TYPE_CHECKING:

        def _save(self) -> None: ...

        def _periodic_done(self) -> dict[str, float]: ...

        def _write_contract(self) -> pathlib.Path: ...

        def _claim_early_end(self, session_id: str) -> tuple[int, Mapping[str, Any]] | None: ...

        def _discard(self, session_id: str) -> None: ...

    def _due_jobs(self, now: float) -> list[periodic.Due]:
        """期日を過ぎたオーケストレーターの仕事。判定は`periodic.due_jobs`が持つ。  pyfltr: allow-comment"""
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
        try:
            remotes = self.ops.audit_remotes()
        except OSError, ValueError, RuntimeError, subprocess.SubprocessError:
            remotes = []
        for remote in remotes:
            if remote.state != place_status.RUNNING or not remote.system:
                continue
            key = f"{remote.name}[{remote.system}]"
            if key == local:
                continue
            places[key] = remote.host
            audit = remote.audit or {}
            age = audit.get("age")
            if (
                audit.get("status") in ("running", "success")
                and isinstance(age, (int, float))
                and 0 <= age < AUDIT_INTERVAL_SECONDS
                and isinstance(audit.get("places"), list)
                and local in audit["places"]
            ):
                st.audit_deferred_to = key
                st.audit_retry_at = now + min(600, AUDIT_INTERVAL_SECONDS - age)
                self._save()
                return False
        st.audit_deferred_to = None
        st.audit_retry_at = 0
        st.audit_places = places
        return True

    def _audit(self, now: float) -> None:
        """監査役を原則1時間ごとに独立した会話で起動し、turnの終了か打ち切りで破棄する。

        同時には1つだけ起動する。前回の監査の起動から間隔が過ぎても、その後にオーケストレーターを起こしておらず、
        届けるべき項目（それだけでは起こさない伝言のない監査結果を除く）も残っていなければ省く（点検する新しい行動がないため）。
        起こしの配送が失敗し続けて項目が残る間は、止まっている状態を見つけるために起動する。監査役はスーパーバイザーが起動し、結果はスーパーバイザーがオーケストレーターへ渡す。
        オーケストレーターに起動と受領を任せると、都合の悪い指摘を起動しないか、受け取っても処置せずに済ませられるためである。
        監査役の起動・停止の失敗はオーケストレーターの運転を止めないので、記録して次の点検へ回す。  pyfltr: allow-comment
        """
        st = self.state
        self._reap_audits(now)
        if st.audit_session is not None:
            assert st.audit_started_at is not None
            if st.audit_ended or now - st.audit_started_at >= AUDIT_TIMEOUT_SECONDS:
                if not st.audit_ended:
                    # 待機記録が畳まれて終了の行を読めなかったときも、実際の状態を理由に残す。  # pyfltr: allow-comment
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
                or st.usage_limit_until is not None
                or st.launch_wait_until is not None
                or st.periodic_origin is None
            ):
                return
            since = st.audit_started_at if st.audit_started_at is not None else st.periodic_origin
            # 定期の仕事が単独で起こす期限を過ぎたまま届かないときも、伝言の積残と同じく監査する。  # pyfltr: allow-comment
            undelivered = (
                bool(st.wake_attempts)
                or any(not item.get("quiet") for item in st.pending)
                or any(item.standalone for item in self._due_jobs(now))
            )
            if now - since < AUDIT_INTERVAL_SECONDS or (st.last_wake_at < since and not undelivered):
                return
            # 解除待ちの間は監査役も同じ上限で失敗するため、解除の後の点検で起動する。  # pyfltr: allow-comment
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
        key = f"audit:{st.audit_attempt}"
        try:
            # 引数は受付に記録が無い時だけ送るため、その時点の判定を渡す。  # pyfltr: allow-comment
            payg = supervisor_payg.usable(st, now, AUDIT_MODEL_TYPE)
            # 終了待ちに入る前の要求が受付に届いていなければ、起動せずに失敗とする。  # pyfltr: allow-comment
            launch = self.ops.start(key, self._audit_arguments(payg)) if st.drain is None else self.ops.launch_status(key)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(
                "WARNING process-loop: "
                f"監査役の起動（{key}）を受け付けさせられない: {redact_secrets(str(error))}。次の点検で同じ起動を照会し直す",
                flush=True,
            )
            self._failure_continues(now, AUDIT_QUERY, AUDIT_QUERY_LABEL, type(error).__name__, str(error), show_reason=False)
            return
        self._failure_ended(AUDIT_QUERY)
        if launch.state == "started" and launch.session_id:
            st.audit_session = launch.session_id
            st.audit_started_at = now
            if (early := self._claim_early_end(launch.session_id)) is not None:
                self._receive_audit(*early, now)
        elif launch.state in {"pending", "full"}:
            # 満員で断られた起動は次の点検で頼み直すので、待った時間では見限らない。  # pyfltr: allow-comment
            return
        else:
            if launch.state != "failed":
                st.audit_abandoned[key] = now
                st.audit_abandoned_places[key] = st.audit_places
            self._record_audit_failure(now, f"{launch.state}: {launch.detail}" if launch.detail else launch.state)
            print(
                "WARNING process-loop: "
                f"監査役を起動できない（{launch.state}）: {redact_secrets(launch.detail)}。次の間隔で起動し直す",
                flush=True,
            )
        st.audit_attempt += 1
        st.audit_launching = False
        self._save()

    def _orchestrator_info(self) -> SessionInfo:
        """オーケストレーターの照会結果。同じ点検で照会済みならそれを返す。  pyfltr: allow-comment

        監査役の判定と点検の本体が同じ時点の状態を読み、照会を1点検に1回へ保つ。
        """
        orchestrator = self.state.orchestrator
        assert orchestrator is not None
        seen = self._orchestrator_seen
        if seen is None or seen[0] != orchestrator:
            seen = (orchestrator, self.ops.info(orchestrator))
            self._orchestrator_seen = seen
        return seen[1]

    def _reap_audits(self, now: float) -> None:
        """見限った起動から後で現れた監査役を破棄する。監査役は常に1つにする。

        起動の記録が確定しないまま打ち切りの時間を過ぎた鍵は照会をやめる（その頃には監査役のturnも打ち切りの対象である）。
        pyfltr: allow-comment
        """
        st = self.state
        if not st.audit_abandoned:
            return
        kept: dict[str, float] = {}
        for key, since in st.audit_abandoned.items():
            try:
                # 記録が無い鍵の照会は新しい起動になり、現れた会話は破棄するため従量課金を使わない。  # pyfltr: allow-comment
                launch = (
                    self.ops.start(key, self._audit_arguments(places=st.audit_abandoned_places.get(key, {})))
                    if st.drain is None
                    else self.ops.launch_status(key)
                )
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                print(
                    "WARNING process-loop: "
                    f"見限った監査役の起動（{key}）を照会できない: {redact_secrets(str(error))}。次の点検で照会し直す",
                    flush=True,
                )
                self._failure_continues(
                    now, AUDIT_QUERY, AUDIT_QUERY_LABEL, type(error).__name__, str(error), show_reason=False
                )
                kept[key] = since
                continue
            self._failure_ended(AUDIT_QUERY)
            if launch.state == "started" and launch.session_id:
                print(f"見限った起動（{key}）の監査役{launch.session_id}が現れたため破棄する", flush=True)
                self._discard(launch.session_id)
            elif launch.state not in {"failed", "full"} and now - since < AUDIT_TIMEOUT_SECONDS:
                kept[key] = since
        st.audit_abandoned = kept
        st.audit_abandoned_places = {key: v for key, v in st.audit_abandoned_places.items() if key in kept}
        self._save()

    def _audit_arguments(self, payg: list[str] | None = None, *, places: dict[str, str] | None = None) -> AuditArguments:
        """監査役の起動引数。`payg`は利用上限で外れ、従量課金の接続だけを試すengine。  pyfltr: allow-comment"""
        directory = self.directory / AUDIT_DIRECTORY
        directory.mkdir(exist_ok=True)
        last = directory / AUDIT_LAST
        arguments: AuditArguments = {
            "cwd": str(directory),
            "mode": "task",
            "subagent_md_path": AUDIT_ROLE,
            "whole_contract_path": str(self._write_contract()),
            "label": AUDIT_LABEL,
            "claude_quota_override": FINISHING_REASON,
            "extra_params": {
                "スーパーバイザーの記録": str(self.directory),
                "前回の監査結果": str(last) if last.is_file() else "なし",
            },
        }
        targets = self.state.audit_places if places is None else places
        if targets:
            arguments["extra_params"]["点検する場所"] = json.dumps(targets, ensure_ascii=False, sort_keys=True)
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
        """監査役の返却を次の監査役へ残し、伝言があればオーケストレーターへ渡す項目にする。  pyfltr: allow-comment

        次の監査役が前回の指摘の処置を確かめられるよう、直近の返却だけを`audit/last.md`へ上書きで残す。
        別の場所のオーケストレーターへの依頼は共有の受付へ保存し、その伝言のIDを返却の後に添える。
        """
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
        checked = next(
            (line.partition(":")[2].strip().split(",") for line in text.splitlines() if line.startswith("点検できた場所:")), []
        )
        st.audit_places = {key: host for key, host in st.audit_places.items() if key in {name.strip() for name in checked}}
        st.audit_succeeded_at = now
        st.audit_failure_count = 0
        st.audit_last_failure_at = None
        st.audit_last_failure_reason = None
        if saved := audit_requests.deliver(self.box, text):
            text = "\n".join([text.rstrip(), "", AUDIT_REQUESTS_SAVED, *saved, ""])
        atomic_write(self.directory / AUDIT_DIRECTORY / AUDIT_LAST, text)
        # 結果はオーケストレーターの会話に残し、process-loop画面の会話の表示に時系列で出す。  # pyfltr: allow-comment
        # 監査のための別の記録は溜めない。  # pyfltr: allow-comment
        # 伝言のない結果は、それだけでは起こさずに次の起こしへ添える。  # pyfltr: allow-comment
        quiet = any(line.strip() == AUDIT_NOTHING for line in text.splitlines())
        st.pending.append({"id": f"audit-{seq}", "audit": text.strip(), "quiet": quiet})
