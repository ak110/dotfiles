import contextlib
import contextvars
import sys
from collections.abc import Callable, Generator
from typing import TextIO

NEXT_ACTION_PREFIX = "次の操作: "

WARNING_PREFIX = "警告: "


def recover_from_failure(*, component: str, evidence: str, first_step: str, retry: str) -> str:
    return (
        f"{component}の証拠（{evidence}）を残し、{first_step}。{retry}。"
        "本題は続け、直せない不具合は`agent-toolkit:draft-wi/SKILL.md`「作業中の不具合の登録区分」に従い、"
        "影響と試した手段を報告してください。"
    )


def next_action_line(next_action: str) -> str:
    if not next_action.strip():
        raise ValueError("次の操作は空文字列以外で指定する必要がある")
    return f"{NEXT_ACTION_PREFIX}{next_action}"


def with_next_action(reason: str, next_action: str) -> str:
    return f"{reason}\n{next_action_line(next_action)}"


class ActionableError(ValueError):
    def __init__(self, reason: str, *, next_action: str) -> None:

        next_action_line(next_action)
        super().__init__(reason)
        self.reason = reason
        self.next_action = next_action

    @property
    def message(self) -> str:
        return with_next_action(self.reason, self.next_action)


def report(reason: str, *, next_action: str, stream: TextIO | None = None) -> None:
    print(with_next_action(reason, next_action), file=stream if stream is not None else sys.stderr)


_stderr_failure_record: contextvars.ContextVar[Callable[[str, str], None] | None] = contextvars.ContextVar(
    "_stderr_failure_record", default=None
)


@contextlib.contextmanager
def recording_stderr_failures(record: Callable[[str, str], None]) -> Generator[None]:
    token = _stderr_failure_record.set(record)
    try:
        yield
    finally:
        _stderr_failure_record.reset(token)


def record_failure(reason: str, *, next_action: str) -> None:
    record = _stderr_failure_record.get()
    if record is not None:
        record(reason, next_action)


def report_failure(reason: str, *, next_action: str, preview_reason: str | None = None) -> None:
    report(reason, next_action=next_action)
    record_failure(reason if preview_reason is None else preview_reason, next_action=next_action)
