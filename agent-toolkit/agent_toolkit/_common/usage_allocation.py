from __future__ import annotations

import math
import sqlite3
import time
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Annotated, Literal

import pydantic

from agent_toolkit._common import diagnostic_redaction, usage_forecast, usage_observation, usage_permissions

type Identifier = Annotated[str, pydantic.StringConstraints(min_length=1, strip_whitespace=True)]
type Amount = Annotated[pydantic.FiniteFloat, pydantic.Field(ge=0)]
type Engine = Literal["claude", "codex", "agy"]
type Stage = Literal["orchestrate", "execute", "review", "review_fast", "chores", "chores_fast", "write"]


class _Record(pydantic.BaseModel):
    # 以前の版が保存した、撤去した欄は読み捨てる。  pyfltr: allow-comment
    model_config = pydantic.ConfigDict(frozen=True, extra="ignore", strict=True, revalidate_instances="always")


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

    担当は温存するかだけを選び、アカウントと週窓は保存するコマンドが今の観測から埋める。
    温存をやめる時刻は持たない。時刻で解けると、週枠が上限のまま見直しより先に起動前の自動消費が走るためである。
    週窓の切り替わり（解除予定の変化）と、温存を含まない新しい判断の保存で解ける。
    """

    account: Identifier
    window_end: pydantic.FiniteFloat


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


NO_REVIEW_TIME = 4_102_444_800.0
"""見直す時刻を指定しない判断の`next_review_at`。以前の版も読めるよう、欄を省かず遠い時刻を保存する。  pyfltr: allow-comment"""


class Decision(_Record):
    reason: Identifier
    next_review_at: pydantic.FiniteFloat = pydantic.Field(
        default=NO_REVIEW_TIME,
        description="材料が変わらなくても見直したい時刻（Unix秒）。締切など決まった時刻がある時だけ指定する",
    )
    candidates: tuple[Candidate, ...] = ()
    reset_hold: ResetHold | None = pydantic.Field(
        default=None,
        # pyfltr: allow-comment 温存が無い時は欄を出力せず、この欄を知らない旧世代も保存済みの判断を読めるようにする。
        exclude_if=lambda value: value is None,
    )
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


class SavedDecision(_Record):
    revisions: Revisions
    revision: pydantic.PositiveInt
    updated_at: pydantic.FiniteFloat
    decision: Decision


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


_PACE_POINTS = 15.0
"""週以上の枠の使用率が、経過に見合う値から判断の時よりこれだけずれたら見直す。  pyfltr: allow-comment

2026-12-22から24日の記録へ当てると、使っている週の枠1つで1日に0〜1回になる。5ポイントでは2〜3回だった。
"""


class WindowMaterial(_Record):
    resets_at: pydantic.FiniteFloat | None = None
    """週以上の枠の解除予定。未使用の枠は観測のたびに先へ動くため`None`にする。  pyfltr: allow-comment"""
    exhausted: bool = False
    pace: pydantic.FiniteFloat | None = None
    """使用率から、枠の経過の割合を引いた値（ポイント）。  pyfltr: allow-comment"""

    def differs(self, now: WindowMaterial) -> bool:
        if self.exhausted != now.exhausted:
            return True
        if self.resets_at is None or now.resets_at is None:
            return self.resets_at is not now.resets_at
        if not usage_forecast.same_window(self.resets_at, now.resets_at):
            return True
        return self.pace is not None and now.pace is not None and abs(now.pace - self.pace) >= _PACE_POINTS


class Materials(_Record):
    """見直しを始めるかを決める値。通常の利用で動き続ける値は含めない。  pyfltr: allow-comment

    観測できなかった項目は`None`にし、比べる時に飛ばす。
    """

    at: pydantic.FiniteFloat
    facts: dict[str, str | None] = {}
    windows: dict[str, WindowMaterial] = {}

    def changes(self, now: Materials) -> tuple[str, ...]:
        """この材料で判断した後に変わった項目の名前を返す。  pyfltr: allow-comment"""
        facts = [
            name
            for name, value in now.facts.items()
            if value is not None and (old := self.facts.get(name)) is not None and old != value
        ]
        windows = [
            name
            for name, window in now.windows.items()
            if (window.exhausted if (before := self.windows.get(name)) is None else before.differs(window))
        ]
        return (*facts, *windows)

    def over(self, previous: Materials | None) -> Materials:
        """観測できなかった項目を、前の値で補う。  pyfltr: allow-comment"""
        if previous is None:
            return self
        seen = {name: value for name, value in self.facts.items() if value is not None}
        return Materials(at=self.at, facts=previous.facts | seen, windows=previous.windows | self.windows)


def failure_excerpt(reason: str) -> str:
    """見直しの失敗の理由を、通知と画面に出せる形（秘匿値を伏せた200字まで）にする。  pyfltr: allow-comment"""
    return diagnostic_redaction.diagnostic_excerpt(reason, prefix_chars=_FAILURE_REASON_CHARS, collapse_whitespace=True)


class ReviewFailure(_Record):
    at: float
    reason: str
    session_id: str | None = None


class ReviewState(_Record):
    materials: Materials | None = None
    """最後に始めた見直しか、最後に保存した判断が読んだ材料。同じ材料では見直しを始めない。  pyfltr: allow-comment"""
    process: str | None = None
    failure: ReviewFailure | None = None
    read_id: str | None = None
    """最後の判断の温存を決めた読み取り。同じ読み取りからの保存し直しを、別の判断と区別する。  pyfltr: allow-comment

    以前の版は`allocation_state`の知らない欄を拒むため、以前の版が読まないこの表に置く。
    """

    def observed(self, alive: Callable[[str], bool]) -> ReviewState:
        """プロセスが途中で止まった見直しを、失敗として返す。  pyfltr: allow-comment"""
        if self.process is None or alive(self.process):
            return self
        at = self.materials.at if self.materials is not None else 0.0
        failure = ReviewFailure(at=at, reason="見直しのプロセスが途中で止まった")
        return self.model_copy(update={"process": None, "failure": failure})

    def due(self, saved: SavedDecision | None, current: Materials) -> bool:
        if self.materials is None:
            return True
        if saved is not None and self.materials.at < saved.decision.next_review_at <= current.at:
            return True
        return bool(self.materials.changes(current))


class _State(_Record):
    snapshot: Snapshot = Snapshot()


_TABLE = """CREATE TABLE IF NOT EXISTS allocation_state (
    environment TEXT PRIMARY KEY NOT NULL,
    state TEXT NOT NULL
)"""


_REVIEW_TABLE = """CREATE TABLE IF NOT EXISTS allocation_review (
    environment TEXT PRIMARY KEY NOT NULL,
    state TEXT NOT NULL
)"""
_FAILURE_REASON_CHARS = 200


def _read(db: sqlite3.Connection, environment: str) -> _State:
    row = db.execute("SELECT state FROM allocation_state WHERE environment=?", (environment,)).fetchone()
    return _State.model_validate_json(row[0]) if row is not None else _State()


def _write(db: sqlite3.Connection, environment: str, snapshot: Snapshot) -> None:
    state = _State(snapshot=snapshot)
    db.execute("INSERT OR REPLACE INTO allocation_state VALUES (?, ?)", (environment, state.model_dump_json()))


def _read_review(db: sqlite3.Connection, environment: str) -> ReviewState:
    row = db.execute("SELECT state FROM allocation_review WHERE environment=?", (environment,)).fetchone()
    return ReviewState.model_validate_json(row[0]) if row is not None else ReviewState()


def _write_review(db: sqlite3.Connection, environment: str, review: ReviewState) -> None:
    db.execute("INSERT OR REPLACE INTO allocation_review VALUES (?, ?)", (environment, review.model_dump_json()))


class Store:
    def __init__(self, root: Path, environment: str, *, clock: Callable[[], float] = time.time) -> None:
        if not environment or environment != environment.strip():
            raise ValueError("対象環境の識別子を指定する")
        self._root = root
        self._environment = environment
        self._clock = clock

    def _now(self) -> float:
        now = self._clock()
        if not math.isfinite(now):
            raise ValueError("確認時刻を有限値で指定する")
        return now

    def snapshot(self) -> Snapshot:
        with usage_observation.allocation_database(self._root, write=False) as db:
            if db is not None and db.execute("SELECT 1 FROM sqlite_schema WHERE name='allocation_state'").fetchone():
                return _read(db, self._environment).snapshot
        return Snapshot()

    def review_state(self) -> ReviewState:
        with usage_observation.allocation_database(self._root, write=False) as db:
            if db is not None and db.execute("SELECT 1 FROM sqlite_schema WHERE name='allocation_review'").fetchone():
                return _read_review(db, self._environment)
        return ReviewState()

    @contextmanager
    def _writing(self) -> Generator[sqlite3.Connection]:
        with usage_observation.allocation_database(self._root, write=True) as db:
            assert db is not None
            db.execute(_TABLE)
            db.execute(_REVIEW_TABLE)
            yield db

    def begin_review(self, current: Materials, process: str, alive: Callable[[str], bool]) -> ReviewState | None:
        """見直しが動いておらず、材料が変わっていれば、この材料で始めたと記録し、前の記録を返す。始めなければNoneを返す。

        途中で止まっても、同じ材料では始め直さない。満員で始められなかった時だけ、前の記録を`withdraw_review`へ渡して戻す。

        pyfltr: allow-comment
        """
        with self._writing() as db:
            review = _read_review(db, self._environment).observed(alive)
            if review.process is not None:
                return None
            if not review.due(_read(db, self._environment).snapshot.last_decision, current):
                return None
            started = review.model_copy(update={"materials": current.over(review.materials), "process": process})
            _write_review(db, self._environment, started)
            return review

    def withdraw_review(self, process: str, previous: ReviewState) -> None:
        """満員で断られた見直しを始めなかったことにし、材料が変わらなくても次の契機で頼み直せるようにする。

        pyfltr: allow-comment
        """
        with self._writing() as db:
            if _read_review(db, self._environment).process == process:
                _write_review(db, self._environment, previous)

    def finish_review(self, process: str, failure: str | None, session_id: str | None = None) -> None:
        with self._writing() as db:
            review = _read_review(db, self._environment)
            if review.process != process:
                return
            failed = (
                ReviewFailure(at=self._now(), reason=failure_excerpt(failure), session_id=session_id)
                if failure is not None
                else None
            )
            _write_review(db, self._environment, review.model_copy(update={"process": None, "failure": failed}))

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
            current = _read(db, self._environment).snapshot
            rows = list(current.observations)
            for index, row in enumerate(rows):
                if (row.engine, row.account) != (observation.engine, observation.account):
                    continue
                if row.observed_at >= observation.observed_at:
                    return
                rows[index] = observation
                break
            else:
                rows.append(observation)
            _write(db, self._environment, current.model_copy(update={"observations": tuple(rows)}))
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
        with self._writing() as db:
            current = _read(db, self._environment).snapshot
            if current.revisions.permission != expected or (result := transition(current)) is None:
                return False
            cutover, permissions = result
            if (cutover, permissions) == (current.cutover, current.permissions):
                return True
            snapshot = Snapshot(
                work_revision=current.work_revision,
                cutover=cutover,
                revisions=Revisions(permission=expected + 1),
                permissions=permissions,
                observations=current.observations,
                last_decision=current.last_decision,
            )
            _write(db, self._environment, snapshot)
            return True

    def record_work(self, revision: str) -> None:
        with self._writing() as db:
            current = _read(db, self._environment).snapshot
            if current.work_revision != revision:
                _write(db, self._environment, current.model_copy(update={"work_revision": revision}))

    def commit(
        self,
        decision: Decision,
        *,
        base: int | None = None,
        read_id: str | None = None,
        materials: Materials | None = None,
    ) -> SavedDecision:
        """判断を保存する。判断の間に材料が変わっていても断らず、次の見直しの契機に残す。  pyfltr: allow-comment

        `base`は判断の材料を読んだ時の版、`read_id`はその読み取りの識別子、`materials`はその材料。
        読んだ後に別の読み取りからの判断が保存されていたら、リセット権を温存するかは、後の判断を残す。
        """
        decision = Decision.model_validate(decision)
        with self._writing() as db:
            snapshot = _read(db, self._environment).snapshot
            last = snapshot.last_decision
            review = _read_review(db, self._environment)
            if (
                last is not None
                and base is not None
                and last.revision != base
                and (read_id is None or review.read_id != read_id)
            ):
                decision = decision.model_copy(update={"reset_hold": last.decision.reset_hold})
                read_id = review.read_id
            saved = SavedDecision(
                revisions=snapshot.revisions,
                revision=last.revision + 1 if last is not None else 1,
                updated_at=self._now(),
                decision=decision,
            )
            _write(db, self._environment, snapshot.model_copy(update={"last_decision": saved}))
            if materials is not None:
                review = review.model_copy(update={"materials": materials.over(review.materials)})
            _write_review(db, self._environment, review.model_copy(update={"read_id": read_id}))
            return saved
