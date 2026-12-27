import contextlib
import contextvars
import os
import pathlib
import re
import subprocess
import sys
import typing
from collections.abc import Callable, Generator, Iterable
from typing import TextIO

lazy from agent_toolkit._common import diagnostic_redaction

NEXT_ACTION_PREFIX = "次の操作: "

WARNING_PREFIX = "警告: "

GENERIC_ACTION = "理由に示した所を直して、同じ操作を実行し直す"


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
    code: str | None = None

    def __init__(self, reason: str, *, next_action: str) -> None:

        next_action_line(next_action)
        super().__init__(reason)
        self.reason = reason
        self.next_action = next_action

    @property
    def message(self) -> str:
        return with_next_action(self.reason, self.next_action)


class LaunchInputError(ActionableError):
    pass


def exception_guidance(error: BaseException) -> str:
    action = f"。{NEXT_ACTION_PREFIX}{error.next_action}" if isinstance(error, ActionableError) else ""
    return (diagnostic_redaction.exception_excerpt(error) or type(error).__name__) + action


def for_error(error: BaseException, *, known: str | None = None, hint: str | None = None) -> str:
    carried: BaseException | None = error
    while carried is not None:
        own = getattr(carried, "next_action", None)
        if isinstance(own, str) and own.strip():
            return own
        carried = carried.__cause__
    if known is not None:
        return known
    action = _action_by_kind(error)
    return action if hint is None else f"{action}。{hint}"


def _action_by_kind(error: BaseException) -> str:
    if isinstance(error, subprocess.CalledProcessError):
        output = error.stderr or error.output or b""
        text = output.decode("utf-8", "replace") if isinstance(output, bytes) else str(output)
        excerpt = diagnostic_redaction.diagnostic_excerpt(text, tail_lines=5, tail_chars=600)
        command = _command_name(error.cmd)
        if excerpt:
            return f"`{command}`の次の出力が示す所を直して、同じ操作を実行し直す（終了{error.returncode}）: {excerpt}"
        return f"`{command}`を単独で実行し、失敗の理由（終了{error.returncode}）を直して、同じ操作を実行し直す"
    if isinstance(error, subprocess.TimeoutExpired):
        return f"`{_command_name(error.cmd)}`が待つ相手（通信先かロック）を確かめて、同じ操作を実行し直す"
    if isinstance(error, (ConnectionError, TimeoutError)):
        return "通信先への接続を確かめて、同じ操作を実行し直す"
    if isinstance(error, OSError):
        target = f"`{os.fspath(error.filename)}`" if isinstance(error.filename, str | os.PathLike) else "理由に示したファイル"
        return f"{target}の有無と、読み書きの権限・空き容量を確かめて、同じ操作を実行し直す"
    return GENERIC_ACTION


def _command_name(command: object) -> str:
    words = command.split() if isinstance(command, str) else [str(word) for word in typing.cast(Iterable[object], command)]
    if not words:
        return "外のコマンド"
    subcommand = next((word for word in words[1:2] if not word.startswith("-") and re.fullmatch(r"[a-z][a-z-]*", word)), "")
    return f"{pathlib.PurePath(words[0]).name} {subcommand}".rstrip()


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


def report_unprefixed_failure(reason: str, *, next_action: str, preview_reason: str | None = None) -> None:
    report(reason, next_action=next_action)
    record_failure(reason if preview_reason is None else preview_reason, next_action=next_action)
