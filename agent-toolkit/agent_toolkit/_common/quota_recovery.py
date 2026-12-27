"""利用枠で断られた後に、その枠が戻ったかを決める唯一の判定。

製品ごとのコードは、拒否の記録と枠の観測をここの形へ直すだけにし、回復の条件を持たない。
入口ごとに条件を持っていた間は、1か所で直してもほかの入口に同じ見落としが残り、4日間で同じ型の直しが10件続いた。
pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import dataclasses
import enum
import math
from collections.abc import Callable

from agent_toolkit._common import usage_observation


class Answer(enum.Enum):
    RECOVERED = "戻った"
    EXHAUSTED = "まだ"
    UNKNOWN = "分からない"


class Expiry(enum.Enum):
    """解除時刻を過ぎた枠の扱い。観測を取り直せるか、枠が何を示すかで違う。 pyfltr: allow-comment(判断の理由)"""

    UNUSED = enum.auto()
    UNKNOWN = enum.auto()
    DROPPED = enum.auto()
    RECOVERED = enum.auto()
    RECOVERED_IF_SEEN_AFTER_REFUSAL = enum.auto()


@dataclasses.dataclass(frozen=True)
class Refusal:
    """`at`がないのは、観測が必ず拒否の後に取り直した応答である入口に限る。
    `limit_type`は、断られた枠が分かり、その枠だけで決められる時に限って渡す。
    `limit_seen`は、断られた時かその後に、上限への到達を観測したかを返す。
    pyfltr: allow-comment(判断の理由)
    """

    engine: str
    at: float | None = None
    connection: str | None = None
    limit_type: str | None = None
    account: str | None = None
    contract: str | None = None
    limit_seen: Callable[[], bool] | None = None


@dataclasses.dataclass(frozen=True)
class Window:
    kind: str | None
    used_percent: float | None
    resets_at: float | None
    observed_at: float
    rejected: bool = False
    expiry: Expiry = Expiry.UNKNOWN


@dataclasses.dataclass(frozen=True)
class Observation:
    """`allowed`がないことは拒否を意味しない。 pyfltr: allow-comment(外部制約)"""

    engine: str
    windows: tuple[Window, ...] = ()
    allowed: bool | None = None
    connection: str | None = None
    account: str | None = None
    contract: str | None = None


@dataclasses.dataclass(frozen=True)
class Rules:
    """`required_kind`は、観測にないと答えを出せない枠である。ほかの枠は、観測にある時だけ空きを求める。
    `None`は、断られた枠を特定できず、観測にある枠の全部を長さによらず見る入口に使う。
    pyfltr: allow-comment(判断の理由)
    """

    required_kind: str | None = "seven_day"
    recovered_below: float = 100.0
    needs_permission: bool = False
    max_age_seconds: float | None = None
    unseen_limit_seconds: float = 0.0
    recheck_seconds: float = usage_observation.FRESH_SECONDS


@dataclasses.dataclass(frozen=True)
class Verdict:
    """`check_at`より前は、枠を取り直しても答えは変わらないとみなす。 pyfltr: allow-comment(判断の理由)"""

    answer: Answer
    check_at: float | None = None

    @property
    def recovered(self) -> bool:
        return self.answer is Answer.RECOVERED


_KIND_BY_SECONDS = {5 * 3600: "five_hour", 7 * 86400: "seven_day"}


def kind_of(duration_seconds: object) -> str | None:
    return _KIND_BY_SECONDS.get(int(length)) if (length := _number(duration_seconds)) is not None else None


def window(
    kind: str | None, used_percent: object, resets_at: object, observed_at: object, expiry: Expiry, *, rejected: object = False
) -> Window:
    return Window(kind, _number(used_percent), _number(resets_at), _number(observed_at) or 0.0, bool(rejected), expiry)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def judge(refusal: Refusal, observation: Observation, rules: Rules, *, now: float) -> Verdict:
    required = refusal.limit_type or rules.required_kind
    windows = [
        window
        for window in observation.windows
        if (refusal.limit_type is None or window.kind == refusal.limit_type)
        and not (window.expiry is Expiry.DROPPED and _ended(window, now))
    ]
    if not windows or (required is not None and all(window.kind != required for window in windows)):
        return Verdict(Answer.UNKNOWN, now)
    check_at = min(window.observed_at for window in windows) + rules.recheck_seconds
    if any(
        expected is not None and expected != seen
        for expected, seen in (
            (refusal.engine, observation.engine),
            (refusal.connection, observation.connection),
            (refusal.account, observation.account),
            (refusal.contract, observation.contract),
        )
    ):
        return Verdict(Answer.UNKNOWN, check_at)
    answers = {_window_answer(window, refusal, rules, now) for window in windows}
    if observation.allowed is False or Answer.EXHAUSTED in answers:
        return Verdict(Answer.EXHAUSTED, check_at)
    if Answer.UNKNOWN in answers or (rules.needs_permission and observation.allowed is None):
        return Verdict(Answer.UNKNOWN, check_at)
    # 観測に出ない拒否（残高や、観測にない枠など）は、枠が空いて見えても続く。 pyfltr: allow-comment(外部制約)
    if (
        rules.unseen_limit_seconds
        and refusal.at is not None
        and now - refusal.at < rules.unseen_limit_seconds
        and not (refusal.limit_seen is not None and refusal.limit_seen())
    ):
        return Verdict(Answer.UNKNOWN, refusal.at + rules.unseen_limit_seconds)
    return Verdict(Answer.RECOVERED)


def _ended(window: Window, now: float) -> bool:
    return window.resets_at is not None and window.resets_at <= now


def _window_answer(window: Window, refusal: Refusal, rules: Rules, now: float) -> Answer:
    ended = _ended(window, now)
    if ended and window.expiry is Expiry.RECOVERED:
        return Answer.RECOVERED
    if refusal.at is not None and window.observed_at <= refusal.at:
        return Answer.UNKNOWN
    if rules.max_age_seconds is not None and not 0 <= now - window.observed_at <= rules.max_age_seconds:
        return Answer.UNKNOWN
    if ended and window.expiry is Expiry.RECOVERED_IF_SEEN_AFTER_REFUSAL:
        return Answer.RECOVERED
    if window.expiry is Expiry.UNKNOWN and (ended or window.resets_at is None):
        return Answer.UNKNOWN
    if rules.required_kind is not None and window.kind is None:
        return Answer.UNKNOWN
    if window.rejected:
        return Answer.EXHAUSTED
    if window.used_percent is None or window.used_percent < 0:
        return Answer.UNKNOWN
    return Answer.EXHAUSTED if window.used_percent >= rules.recovered_below else Answer.RECOVERED
