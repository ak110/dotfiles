from __future__ import annotations

import dataclasses
import re

RATE_LIMIT_NEXT_ACTION = (
    "GitHubのAPIの利用制限で照会を断られている（認証の誤りではない）。"
    "`gh api -i user`を1回だけ実行し、応答のヘッダーの`X-Ratelimit-Remaining`（残り）と`X-Ratelimit-Reset`（解ける時刻。UNIX時刻）を見て、"
    "解けた後に同じ引数で再実行する（`gh api rate_limit`は、断られている枠と違う値を返すことがある）。"
    "残りがあるのに断られる時は、短い時間に照会が集中したための制限なので、数分空ける"
)

_MAX_CONSECUTIVE = 3
_FIRST_PAUSE = 60.0
_MAX_PAUSE = 300.0
_RATE_LIMIT = re.compile(r"API rate limit exceeded|exceeded a secondary rate limit", re.IGNORECASE)


def is_rate_limited(detail: str) -> bool:
    return _RATE_LIMIT.search(detail) is not None


@dataclasses.dataclass
class QueryFailures:
    """続けて失敗したCIの照会を数え、待機を続けるかと次までの間隔を決める。

    利用制限は時間がたてば解けるため、回数では打ち切らない。
    制限の間も照会を重ねると制限が延びうるため、間隔を倍に広げる。 pyfltr: allow-comment(外部制約)
    """

    others: int = 0
    limited: int = 0

    @property
    def count(self) -> int:
        return self.others + self.limited

    def add(self, detail: str) -> None:
        if is_rate_limited(detail):
            self.limited += 1
            self.others = 0
        else:
            self.others += 1
            self.limited = 0

    def clear(self) -> None:
        self.others = self.limited = 0

    def gives_up(self, remaining: float) -> bool:
        return remaining <= 0 if self.limited else self.others >= _MAX_CONSECUTIVE

    def pause(self, interval: float, remaining: float) -> float:
        if not self.limited:
            return interval
        return min(max(interval, min(_FIRST_PAUSE * 2 ** (self.limited - 1), _MAX_PAUSE)), max(remaining, 0.0))
