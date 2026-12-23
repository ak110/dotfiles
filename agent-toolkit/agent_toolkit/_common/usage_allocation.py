from __future__ import annotations

import json
import math
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Annotated, Any, Literal

import pydantic

from agent_toolkit._common import diagnostic_redaction, usage_forecast, usage_observation, usage_permissions

type Identifier = Annotated[str, pydantic.StringConstraints(min_length=1, strip_whitespace=True)]
type Amount = Annotated[pydantic.FiniteFloat, pydantic.Field(ge=0)]
type Engine = Literal["claude", "codex", "agy"]
type Stage = Literal["orchestrate", "execute", "review", "review_fast", "chores", "chores_fast", "write"]


class _Record(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(frozen=True, extra="forbid", strict=True, revalidate_instances="always")


class Permission(_Record):
    account: usage_permissions.Permissions
    connection_refs: tuple[Identifier, ...] = ()
    codex_auto_reset: bool = False

    @pydantic.field_validator("account")
    @classmethod
    def _validate_budget(cls, account: usage_permissions.Permissions) -> usage_permissions.Permissions:
        budget = account.payg.weekly_budget_usd if account.payg is not None else None
        if budget is not None and (isinstance(budget, bool) or not math.isfinite(budget) or budget < 0):
            raise ValueError("週予算は0以上の有限値またはunlimitedを指定する")
        return account


class ResetRight(_Record):
    kind: Identifier
    reference: Identifier | None = None
    expires_at: pydantic.FiniteFloat | None = None
    targets: tuple[Identifier, ...] | None = None


class Observation(_Record):
    engine: Engine
    account: Identifier
    observed_at: pydantic.FiniteFloat
    contract: str | None = None
    seat: str | None = None
    windows: tuple[usage_observation.QuotaWindow, ...] | None = None
    models: tuple[Identifier, ...] | None = None
    reset_rights: tuple[ResetRight, ...] | None = None
    reset_count: pydantic.NonNegativeInt | None = None
    spent_usd: Amount | None = None
    pending_usd: Amount | None = None

    @pydantic.field_validator("windows")
    @classmethod
    def _validate_windows(
        cls, windows: tuple[usage_observation.QuotaWindow, ...] | None, info: pydantic.ValidationInfo
    ) -> tuple[usage_observation.QuotaWindow, ...] | None:
        for window in windows or ():
            if window.engine != info.data.get("engine") or window.account != info.data.get("account"):
                raise ValueError("観測窓の製品・アカウントが一致しない")
            if window.used_percent is not None and not 0 <= window.used_percent <= 100:
                raise ValueError("利用率は0〜100または未取得を指定する")
            for stamp in (window.observed_at, window.resets_at, window.duration_seconds):
                if stamp is not None and not math.isfinite(stamp):
                    raise ValueError("時刻・時間は有限値で指定する")
        return windows

    def limits(self) -> dict[str, Any]:
        """変わると見直し中の配分を保存できない値（契約・枠と期限・上限への到達・リセット権）を返す。  pyfltr: allow-comment

        使用率と支出は担当が動く間に変わり続けるため、含めない。
        """
        return self._values({"models": True, "spent_usd": True, "pending_usd": True}, {"severity", "is_active"})

    def conditions(self) -> dict[str, Any]:
        """変わると保存済みの判断を使えなくなる値を返す。読み直した時刻と使用率は含めない。  pyfltr: allow-comment"""
        return self._values({}, set())

    def _values(self, fields: dict[str, bool], windows: set[str]) -> dict[str, Any]:
        exclude = {
            "observed_at": True,
            **fields,
            "windows": {"__all__": {"observed_at", "used_percent", "resets_at", *windows}},
        }
        values = self.model_dump(mode="json", exclude=exclude)
        values["resets"] = [
            usage_forecast.window_mark(window.resets_at, window.used_percent, rejected=window.rejected)
            for window in self.windows or ()
        ]
        return values


class ModelObservation(Observation):
    connection: Identifier
    rejected_models: tuple[Identifier, ...]


class Candidate(_Record):
    stage: Stage
    engine: Engine
    model: Identifier
    effort: Identifier | None = None
    payment: usage_permissions.Payment
    fast: bool | None = pydantic.Field(
        default=None,
        description=(
            "Codexだけに指定できる速度の判断。trueは上乗せの費用に見合う納期短縮がある場合に高速を使い、falseは通常にする。"
            "省略すると対象Businessの同額期間内は高速、期間終了後・対象外・不明は通常にする。"
        ),
    )
    account: Identifier | None = None


class ResetHold(_Record):
    """Codexのリセット権を温存する判断。同じアカウントの同じ週窓の間、上限に届いても自動では使わない。  pyfltr: allow-comment

    温存をやめる時刻は持たない。時刻で解けると、週枠が上限のまま見直しより先に起動前の自動消費が走るためである。
    週窓の切り替わり（解除予定の変化）と、温存を含まない新しい判断の保存で解ける。
    """

    account: Identifier
    window_end: pydantic.FiniteFloat = pydantic.Field(description="温存する週窓の定期回復の予定時刻（resetsAt、Unix秒）")


class LimitPolicy(_Record):
    engine: Literal["claude", "codex"]
    wait: Literal["never", "five-hour", "always"] = pydantic.Field(
        description=(
            "利用上限に達した時に回復を待つ範囲。neverは待たずにcontinue_withの順で続け、five-hourは5時間枠の上限だけ回復を待ち、"
            "alwaysはどの上限でも待つ。待つ上限では、許可済みの別の接続（従量課金を含む）があっても移らない。"
            "待たない上限で続ける先がなければ、Claudeは回復を待ち、Codexは失敗にする。"
        ),
    )
    continue_with: Literal["connection", "candidate"] | None = pydantic.Field(
        default=None,
        # pyfltr: allow-comment 指定が無い時は欄を出力せず、この欄を知らない旧世代も保存済みの判断を読めるようにする。
        exclude_if=lambda value: value is None,
        description=(
            "待たない上限で先に試す続け方。connectionは同じ会話を別の許可済み接続（従量課金は週予算の内）で続け、"
            "candidateは工程の別の製品の候補へ作業を引き継ぐ。先の続け方が使えなければもう一方を試す。"
            "省略するとClaudeはconnection、Codexはcandidateを先に試す。waitがalwaysの時は指定しない。"
        ),
    )
    reserve_percent: Annotated[int, pydantic.Field(ge=0, le=100)] | None = pydantic.Field(
        default=None,
        description=(
            "ユーザーの手動利用のために、委譲のサブスクリプション利用で使い残す週の利用枠の割合（%）。"
            "Codexは週の経過に合わせて減らし、使用率が100から引いた値に届いたら委譲の新規起動を止める。"
            "nullは取り置かず枯渇まで使う。Codexの自動リセットを許可したアカウントでは取り置かない。"
            "Claudeでは使わない（値によらず週の利用枠を取り置かず、ペース保護も入切しない。保存済みの値も読めるが判定に使わない）。"
        ),
    )

    @pydantic.model_validator(mode="after")
    def _validate_continuation(self) -> LimitPolicy:
        if self.continue_with is not None and self.wait == "always":
            raise ValueError("すべての上限で待つ（wait=always）時はcontinue_withを指定しない")
        return self


class Decision(_Record):
    reason: Identifier
    next_review_at: pydantic.FiniteFloat = pydantic.Field(description="次の見直しのUnix時刻（秒）。現在より後、30分以内")
    candidates: tuple[Candidate, ...] = ()
    basis: Identifier | None = None
    reset_hold: ResetHold | None = pydantic.Field(
        default=None,
        # pyfltr: allow-comment 温存が無い時は欄を出力せず、この欄を知らない旧世代も保存済みの判断を読めるようにする。
        exclude_if=lambda value: value is None,
        description=(
            "Codexのリセット権の温存。省略すると、自動使用を許可したアカウントは週次の上限に届いた時に使う。"
            "温存はwindow_endで特定した今の週の期間の間だけ効く。判断の前提は役割文書allocation-reviewの手順3にある。"
        ),
    )
    concurrency: pydantic.PositiveInt | None = None
    reserve_reason: Identifier | None = None
    limits: tuple[LimitPolicy, ...] = pydantic.Field(
        default=(),
        description="製品ごとの上限での待機と週の利用枠の取り置き。製品は1つにつき1件で、省略した製品は初回方針を使う。",
    )

    @pydantic.field_validator("limits")
    @classmethod
    def _validate_limits(cls, limits: tuple[LimitPolicy, ...]) -> tuple[LimitPolicy, ...]:
        engines = [policy.engine for policy in limits]
        if len(engines) != len(set(engines)):
            raise ValueError("上限の方針は製品ごとに1件だけ指定する")
        return limits


class Revisions(_Record):
    permission: pydantic.NonNegativeInt = 0
    observation: pydantic.NonNegativeInt = 0


class SavedDecision(_Record):
    revisions: Revisions
    revision: pydantic.PositiveInt
    updated_at: pydantic.FiniteFloat
    decision: Decision
    checked_until: pydantic.FiniteFloat | None = None
    resources: Identifier | None = None

    @property
    def check_at(self) -> float:
        return self.checked_until or self.decision.next_review_at


class Cutover(_Record):
    schema_version: Literal[1] = 1
    source_revision: Identifier
    generation: pydantic.PositiveInt
    members: tuple[Identifier, ...]
    temporary_until: pydantic.FiniteFloat | None = None
    baseline_permissions: tuple[Permission, ...] = ()
    initial_models: tuple[tuple[Stage, Identifier], ...] = ()


class Snapshot(_Record):
    work_revision: Identifier | None = None
    cutover: Cutover | None = None
    revisions: Revisions = Revisions()
    permissions: tuple[Permission, ...] = ()
    observations: tuple[Observation, ...] = ()
    last_decision: SavedDecision | None = None

    @property
    def current(self) -> SavedDecision | None:
        if self.last_decision is not None and self.last_decision.revisions == self.revisions:
            return self.last_decision
        return None


class Claim(_Record):
    environment: Identifier
    token: Identifier
    revisions: Revisions
    expires_at: pydantic.FiniteFloat
    basis: Identifier | None = None
    resources: Identifier | None = None
    reused: tuple[tuple[Engine, Identifier], ...] = ()

    def covers(self, now: float, basis: str | None) -> bool:
        return now < self.expires_at and (basis is None or self.basis is None or basis == self.basis)


def _same_limits(before: Iterable[Observation], after: Iterable[Observation]) -> bool:
    return [row.limits() for row in before] == [row.limits() for row in after]


def _same_conditions(before: Iterable[Observation], after: Iterable[Observation]) -> bool:
    return [row.conditions() for row in before] == [row.conditions() for row in after]


def failure_excerpt(reason: str) -> str:
    """見直しの失敗の理由を、通知と画面に出せる形（秘匿値を伏せた200字まで）にする。  pyfltr: allow-comment"""
    return diagnostic_redaction.diagnostic_excerpt(reason, prefix_chars=_FAILURE_REASON_CHARS, collapse_whitespace=True)


class AutomaticReview(_Record):
    started_at: float | None = None
    retry_after: float | None = None
    process: str | None = None
    failures: int = 0
    failure_reason: str | None = None
    stopped_on: str | None = None
    revision: int = 0
    checked_until: float | None = None

    def resolved(self, snapshot: Snapshot, inputs: str) -> AutomaticReview:
        saved = snapshot.last_decision
        if (saved and (saved.revision != self.revision or saved.checked_until != self.checked_until)) or (
            self.stopped_on and self.stopped_on != inputs
        ):
            return AutomaticReview(started_at=self.started_at, process=self.process, retry_after=self.retry_after)
        return self

    def finished(self, snapshot: Snapshot, inputs: str, reason: str, now: float) -> AutomaticReview:
        saved = snapshot.last_decision
        if saved and (saved.revision != self.revision or saved.checked_until != self.checked_until):
            return AutomaticReview(started_at=self.started_at, revision=saved.revision, checked_until=saved.checked_until)
        return AutomaticReview(
            started_at=self.started_at,
            failures=self.failures + 1,
            retry_after=now + 1800,
            failure_reason=reason,
            revision=self.revision,
            checked_until=self.checked_until,
            stopped_on=inputs if self.failures >= 2 else None,
        )


class ReviewFailure(_Record):
    at: float
    reason: str
    session_id: str | None = None


class _State(_Record):
    snapshot: Snapshot = Snapshot()
    claim: Claim | None = None


_TABLE = """CREATE TABLE IF NOT EXISTS allocation_state (
    environment TEXT PRIMARY KEY NOT NULL,
    state TEXT NOT NULL
)"""


# 欄を足すと旧版が`automatic_review`を読めなくなるため、各回の理由は別の表に残す。  pyfltr: allow-comment
_FAILURES_TABLE = """CREATE TABLE IF NOT EXISTS review_failures (
    environment TEXT NOT NULL,
    at REAL NOT NULL,
    reason TEXT NOT NULL,
    session_id TEXT
)"""
_FAILURES_KEPT = 3
_FAILURE_REASON_CHARS = 200


def _without_retired_reset_plan(raw: str) -> str:
    """旧版が保存した使う計画（`reset_review`）を捨てる。  pyfltr: allow-comment

    使う計画は判断が無い時の動作（期限の早い権利を上限で使う）を狭めるだけだったため、捨てると判断が無い時の動作になる。
    捨てずに読むと未知の欄として拒まれ、保存済みの判断を読めなくなる。
    """
    if '"reset_review"' not in raw:
        return raw
    state = json.loads(raw)
    decision = ((state.get("snapshot") or {}).get("last_decision") or {}).get("decision")
    if isinstance(decision, dict):
        decision.pop("reset_review", None)
    return json.dumps(state)


def _read(db: sqlite3.Connection, environment: str) -> _State:
    row = db.execute("SELECT state FROM allocation_state WHERE environment=?", (environment,)).fetchone()
    return _State.model_validate_json(_without_retired_reset_plan(row[0])) if row is not None else _State()


def _write(db: sqlite3.Connection, environment: str, snapshot: Snapshot, claim: Claim | None) -> None:
    state = _State(snapshot=snapshot, claim=claim)
    db.execute("INSERT OR REPLACE INTO allocation_state VALUES (?, ?)", (environment, state.model_dump_json()))


class Store:
    def __init__(self, root: Path, environment: str, *, clock: Callable[[], float] = time.time) -> None:
        if not environment or environment != environment.strip():
            raise ValueError("対象環境の識別子を指定する")
        self._root = root
        self._environment = environment
        self._clock = clock

    def now(self) -> float:
        """店の時計の現在時刻。再試行の時期の判定を、店の記録と同じ時計で行うために使う。  pyfltr: allow-comment"""
        return self._now()

    def _now(self) -> float:
        now = self._clock()
        if not math.isfinite(now):
            raise ValueError("確認時刻を有限値で指定する")
        return now

    def _state(self) -> _State:
        with usage_observation.allocation_database(self._root, write=False) as db:
            if (
                db is not None
                and db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='allocation_state'").fetchone()
            ):
                return _read(db, self._environment)
        return _State()

    def snapshot(self) -> Snapshot:
        return self._state().snapshot

    def due(self, *, basis: str | None = None) -> bool:
        state = self._state()
        now = self._now()
        if state.claim is not None and state.claim.covers(now, basis):
            return False
        previous = state.snapshot.current
        return previous is None or previous.check_at <= now or (basis is not None and previous.decision.basis != basis)

    def automatic_review(self) -> AutomaticReview:
        with usage_observation.allocation_database(self._root, write=False) as db:
            if db is not None and db.execute("SELECT 1 FROM sqlite_schema WHERE name='automatic_review'").fetchone():
                return self._automatic(db)
        return AutomaticReview()

    def _automatic(self, db: sqlite3.Connection) -> AutomaticReview:
        row = db.execute("SELECT state FROM automatic_review WHERE environment=?", (self._environment,)).fetchone()
        return AutomaticReview.model_validate_json(row[0]) if row else AutomaticReview()

    def _save_automatic(self, db: sqlite3.Connection, review: AutomaticReview) -> None:
        db.execute("INSERT OR REPLACE INTO automatic_review VALUES (?, ?)", (self._environment, review.model_dump_json()))

    def _finish(
        self,
        db: sqlite3.Connection,
        review: AutomaticReview,
        inputs: str,
        reason: str,
        at: float,
        session_id: str | None = None,
    ) -> AutomaticReview:
        safe = failure_excerpt(reason)
        finished = review.finished(_read(db, self._environment).snapshot, inputs, safe, at)
        self._save_automatic(db, finished)
        db.execute(_FAILURES_TABLE)
        if finished.failures > review.failures:
            db.execute("INSERT INTO review_failures VALUES (?, ?, ?, ?)", (self._environment, at, safe, session_id))
        kept = _FAILURES_KEPT if finished.failures else 0
        db.execute(
            "DELETE FROM review_failures WHERE environment=? AND rowid NOT IN"
            " (SELECT rowid FROM review_failures WHERE environment=? ORDER BY rowid DESC LIMIT ?)",
            (self._environment, self._environment, kept),
        )
        return finished

    def review_failures(self) -> tuple[ReviewFailure, ...]:
        """直近の見直しの失敗を古い順に返す。  pyfltr: allow-comment"""
        with usage_observation.allocation_database(self._root, write=False) as db:
            if db is None or not db.execute("SELECT 1 FROM sqlite_schema WHERE name='review_failures'").fetchone():
                return ()
            rows = db.execute(
                "SELECT at, reason, session_id FROM review_failures WHERE environment=? ORDER BY rowid", (self._environment,)
            ).fetchall()
        return tuple(ReviewFailure(at=at, reason=reason, session_id=session_id) for at, reason, session_id in rows)

    def begin_review(self, inputs: str, process: str, alive: Callable[[str], bool], expected: Snapshot) -> bool:
        with usage_observation.allocation_database(self._root, write=True) as db:
            assert db is not None
            db.execute(_TABLE)
            db.execute("CREATE TABLE IF NOT EXISTS automatic_review(environment TEXT PRIMARY KEY, state TEXT NOT NULL)")
            state = _read(db, self._environment)
            review = self._automatic(db)
            if review.process:
                if alive(review.process):
                    return False
                review = self._finish(
                    db, review, inputs, "判断を保存する前に見直しのプロセスが終了", review.started_at or self._now()
                )
            now = self._now()
            review = review.resolved(state.snapshot, inputs)
            if (
                review.stopped_on
                or (review.retry_after is not None and now < review.retry_after)
                or (review.started_at is not None and now < review.started_at + 1800)
                or state.snapshot != expected
                or (state.claim and state.claim.expires_at > now)
            ):
                return False
            saved = state.snapshot.last_decision
            self._save_automatic(
                db,
                AutomaticReview(
                    started_at=now,
                    process=process,
                    failures=review.failures,
                    failure_reason=review.failure_reason,
                    revision=saved.revision if saved else 0,
                    checked_until=saved.checked_until if saved else None,
                ),
            )
            return True

    def finish_review(self, process: str, inputs: str, reason: str, session_id: str | None = None) -> None:
        with usage_observation.allocation_database(self._root, write=True) as db:
            assert db is not None
            review = self._automatic(db)
            if review.process == process:
                self._finish(db, review, inputs, reason, self._now(), session_id)

    def record_inputs(
        self,
        expected: Revisions,
        *,
        permissions: tuple[Permission, ...],
        observations: tuple[Observation, ...],
    ) -> bool:
        """前提の供給側が、読取時の版と一致する場合にだけ置き換える。pyfltr: allow-comment"""
        with usage_observation.allocation_database(self._root, write=True) as db:
            assert db is not None
            db.execute(_TABLE)
            state = _read(db, self._environment)
            current = state.snapshot
            if current.revisions != expected or (current.cutover is not None and permissions != current.permissions):
                return False
            changed_permissions = permissions != current.permissions
            changed_observations = not _same_conditions(current.observations, observations)
            if changed_permissions or observations != current.observations:
                snapshot = Snapshot(
                    work_revision=current.work_revision,
                    cutover=current.cutover,
                    revisions=Revisions(
                        permission=expected.permission + changed_permissions,
                        observation=expected.observation + changed_observations,
                    ),
                    permissions=permissions,
                    observations=observations,
                    last_decision=current.last_decision,
                )
                kept = not changed_permissions and _same_limits(current.observations, observations)
                _write(db, self._environment, snapshot, state.claim if kept else None)
            return True

    def record_observation(self, observation: Observation, *, commit_guard: Callable[[], AbstractContextManager[bool]]) -> None:
        if not 0 <= self._now() - observation.observed_at <= usage_observation.FRESH_SECONDS:
            return
        if any(
            (row.engine, row.account) == (observation.engine, observation.account)
            and row.observed_at >= observation.observed_at
            for row in self.snapshot().observations
        ):
            return
        with usage_observation.allocation_database(self._root, write=True, best_effort=True) as db:
            if db is None or not 0 <= self._now() - observation.observed_at <= usage_observation.FRESH_SECONDS:
                return
            db.execute(_TABLE)
            state = _read(db, self._environment)
            current = state.snapshot
            rows = list(current.observations)
            changed = True
            for index, row in enumerate(rows):
                if (row.engine, row.account) != (observation.engine, observation.account):
                    continue
                if row.observed_at >= observation.observed_at:
                    return
                changed = row.conditions() != observation.conditions()
                rows[index] = observation
                break
            else:
                rows.append(observation)
            revisions = current.revisions.model_copy(update={"observation": current.revisions.observation + changed})
            snapshot = current.model_copy(update={"observations": tuple(rows), "revisions": revisions})
            kept = not changed or _same_limits(current.observations, rows)
            _write(db, self._environment, snapshot, state.claim if kept else None)
            # 接続の世代交代と確定を直列化する。外側の自動COMMITまで保留しない。  pyfltr: allow-comment
            with commit_guard() as current_generation:
                if current_generation:
                    db.commit()
                else:
                    db.rollback()

    def update_permissions(
        self,
        expected: int,
        transition: Callable[[Snapshot], tuple[Cutover, tuple[Permission, ...]] | None],
    ) -> bool:
        with usage_observation.allocation_database(self._root, write=True) as db:
            assert db is not None
            db.execute(_TABLE)
            current = _read(db, self._environment).snapshot
            if current.revisions.permission != expected or (result := transition(current)) is None:
                return False
            cutover, permissions = result
            if (cutover, permissions) == (current.cutover, current.permissions):
                return True
            snapshot = Snapshot(
                work_revision=current.work_revision,
                cutover=cutover,
                revisions=Revisions(permission=expected + 1, observation=current.revisions.observation),
                permissions=permissions,
                observations=current.observations,
                last_decision=current.last_decision,
            )
            _write(db, self._environment, snapshot, None)
            return True

    def record_work(self, revision: str) -> None:
        with usage_observation.allocation_database(self._root, write=True) as db:
            assert db is not None
            db.execute(_TABLE)
            current = _read(db, self._environment).snapshot
            if current.work_revision == revision:
                return
            revisions = current.revisions.model_copy(update={"observation": current.revisions.observation + 1})
            snapshot = current.model_copy(update={"work_revision": revision, "revisions": revisions})
            _write(db, self._environment, snapshot, None)

    def claim(
        self,
        *,
        ttl: float,
        basis: str | None = None,
        expected: Revisions | None = None,
        earlier_check_at: float | None = None,
        resources: str | None = None,
    ) -> Claim | None:
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("所有時間は正の有限値で指定する")
        if earlier_check_at is not None and not math.isfinite(earlier_check_at):
            raise ValueError("見直し時刻は有限値で指定する")
        with usage_observation.allocation_database(self._root, write=True) as db:
            assert db is not None
            db.execute(_TABLE)
            state = _read(db, self._environment)
            now = self._now()
            snapshot = state.snapshot
            if expected is not None and snapshot.revisions != expected:
                return None
            previous = snapshot.current
            if (
                previous
                and previous.resources == resources
                and (basis is None or previous.decision.basis == basis)
                and (earlier_check_at is None or previous.check_at <= earlier_check_at)
            ):
                if now < previous.check_at:
                    return None
                if basis is not None:
                    # 点検時刻だけを進め、速度やリセットの判断期限は延ばさない。 pyfltr: allow-comment
                    checked = previous.model_copy(update={"checked_until": now + 1800})
                    _write(db, self._environment, snapshot.model_copy(update={"last_decision": checked}), None)
                    return None
            if state.claim and state.claim.covers(now, basis):
                return None
            expires_at = now + ttl
            if not now < expires_at < math.inf:
                raise ValueError("所有期限を現在より後の有限値で指定する")
            claim = Claim(
                environment=self._environment,
                token=uuid.uuid4().hex,
                revisions=snapshot.revisions,
                expires_at=expires_at,
                basis=basis,
                resources=resources,
            )
            _write(db, self._environment, snapshot, claim)
            return claim

    def bind_reused(self, claim: Claim, reused: tuple[tuple[Engine, str], ...]) -> Claim:
        with usage_observation.allocation_database(self._root, write=True) as db:
            assert db is not None
            state = _read(db, self._environment)
            if claim != state.claim or self._now() >= claim.expires_at:
                raise ValueError("見直しの所有者か期限が変わりました。配分を取り直してください")
            bound = claim.model_copy(update={"reused": reused})
            _write(db, self._environment, state.snapshot, bound)
            return bound

    def owns(self, claim: Claim) -> bool:
        return claim == self._state().claim and self._now() < claim.expires_at

    def release(self, claim: Claim) -> None:
        """判断材料が変わって保存できない所有を手放し、同じ担当が取り直せるようにする。  pyfltr: allow-comment"""
        with usage_observation.allocation_database(self._root, write=True) as db:
            assert db is not None
            db.execute(_TABLE)
            state = _read(db, self._environment)
            if state.claim == claim:
                _write(db, self._environment, state.snapshot, None)

    def commit(self, claim: Claim, decision: Decision) -> bool:
        if claim.environment != self._environment:
            return False
        decision = Decision.model_validate(decision)
        with usage_observation.allocation_database(self._root, write=True) as db:
            assert db is not None
            db.execute(_TABLE)
            state = _read(db, self._environment)
            snapshot = state.snapshot
            now = self._now()
            if claim != state.claim or now >= claim.expires_at:
                return False
            if decision.next_review_at <= now:
                raise ValueError("次回見直し時刻は保存時刻より後を指定する")
            current = SavedDecision(
                revisions=snapshot.revisions,
                revision=snapshot.last_decision.revision + 1 if snapshot.last_decision else 1,
                updated_at=now,
                decision=decision,
                resources=claim.resources,
            )
            _write(db, self._environment, snapshot.model_copy(update={"last_decision": current}), None)
            return True
