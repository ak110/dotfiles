import logging
import subprocess
import time
from collections.abc import Awaitable, Callable
from types import ModuleType

from agent_toolkit._common import network_failures
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt

# pyfltr: allow-comment update-dotfilesの依存導入前は同じGit起動部をローカルの退避操作だけに使う。
_retry_functools: ModuleType | None
_retry_http: ModuleType | None
try:
    from pytilpack import functools as _pytilpack_functools
    from pytilpack import http as _pytilpack_http
except ModuleNotFoundError as error:
    if error.name != "pytilpack":
        raise
    _retry_functools = _retry_http = None
else:
    _retry_functools, _retry_http = _pytilpack_functools, _pytilpack_http

_LOG = logging.getLogger(__name__)
_MAX_DELAY = 30.0
_JITTER = 0.5


def is_transient_error(error: Exception) -> bool:
    if isinstance(error, subprocess.TimeoutExpired):
        return False
    status = _retry_http.get_status_code_from_exception(error) if _retry_http is not None else None
    if status is not None:
        return status in network_failures.TRANSIENT_HTTP_STATUS_CODES
    return network_failures.is_transient_exception(error) or (
        not isinstance(error, subprocess.CalledProcessError) and network_failures.is_transient_process_failure(1, str(error))
    )


class _RetryFailure(Exception):
    def __init__(self, original: Exception) -> None:
        self.original = original
        super().__init__(type(original).__name__)


class _Schedule:
    def __init__(
        self,
        deadline: float,
        max_retries: int,
        initial_delay: float,
        retry_if: Callable[[Exception], bool],
        logger: logging.Logger,
        loglevel: int,
    ) -> None:
        self.deadline = deadline
        self.max_retries = max_retries
        self.initial_delay = initial_delay
        self.retry_if = retry_if
        self.logger = logger
        self.loglevel = loglevel
        self.count = 0
        self.last_error: Exception | None = None

    def remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            if self.last_error is not None:
                raise self.last_error
            raise TimeoutError("通信を開始する前に操作の期限に達した")
        return remaining

    def should_retry(self, error: Exception) -> bool:
        if not isinstance(error, _RetryFailure) or not self.retry_if(error.original):
            return False
        jitter_ceiling = min(self.initial_delay * 2**self.count, _MAX_DELAY / (1 + _JITTER)) * (1 + _JITTER)
        if self.deadline - time.monotonic() <= jitter_ceiling:
            return False
        self.count += 1
        self.last_error = error.original
        diagnostic = getattr(error.original, "stderr", None)
        if isinstance(diagnostic, bytes):
            diagnostic = diagnostic.decode("utf-8", errors="replace")
        summary = diagnostic_excerpt(diagnostic or str(error.original), prefix_chars=240, collapse_whitespace=True)
        self.logger.log(
            self.loglevel,
            "通信を再試行する（%d/%d回、待ち最大%.1f秒）: %s",
            self.count,
            self.max_retries,
            jitter_ceiling,
            summary.strip(),
        )
        return True

    def decorator[**P, T](self, operation: Callable[P, T]) -> Callable[P, T]:
        if _retry_functools is None:
            return operation
        return _retry_functools.retry(
            max_retries=self.max_retries,
            initial_delay=self.initial_delay,
            max_delay=_MAX_DELAY / (1 + _JITTER),
            max_jitter=_JITTER,
            includes=(_RetryFailure,),
            should_retry=self.should_retry,
            loglevel=logging.DEBUG,
            retry_status_codes=None,
        )(operation)


def retry_call[T](
    operation: Callable[[float], T],
    *,
    deadline: float,
    max_retries: int = 3,
    initial_delay: float = 1.0,
    retry_if: Callable[[Exception], bool] = is_transient_error,
    logger: logging.Logger = _LOG,
    loglevel: int = logging.WARNING,
) -> T:
    """操作に残り秒数を渡す。期限は既存のmonotonic時刻を指定し、試行ごとに延長しない。 pyfltr: allow-comment"""
    schedule = _Schedule(deadline, max_retries, initial_delay, retry_if, logger, loglevel)

    @schedule.decorator
    def attempt() -> T:
        remaining = schedule.remaining()
        try:
            return operation(remaining)
        except Exception as error:  # noqa: BLE001  # 元の例外を保持して再試行の機構へ渡す
            raise _RetryFailure(error) from None

    try:
        return attempt()
    except _RetryFailure as error:
        raise error.original from None


async def retry_call_async[T](
    operation: Callable[[float], Awaitable[T]],
    *,
    deadline: float,
    max_retries: int = 3,
    initial_delay: float = 1.0,
    retry_if: Callable[[Exception], bool] = is_transient_error,
    logger: logging.Logger = _LOG,
    loglevel: int = logging.WARNING,
) -> T:
    schedule = _Schedule(deadline, max_retries, initial_delay, retry_if, logger, loglevel)

    @schedule.decorator
    async def attempt() -> T:
        remaining = schedule.remaining()
        try:
            return await operation(remaining)
        except Exception as error:  # noqa: BLE001  # 元の例外を保持して再試行の機構へ渡す
            raise _RetryFailure(error) from None

    try:
        return await attempt()
    except _RetryFailure as error:
        raise error.original from None


def retry_result[T: (str, bytes)](
    operation: Callable[[float], subprocess.CompletedProcess[T]],
    *,
    deadline: float,
    max_retries: int = 3,
    retry_if: Callable[[Exception], bool] = is_transient_error,
    loglevel: int = logging.WARNING,
) -> subprocess.CompletedProcess[T]:
    last: subprocess.CompletedProcess[T] | None = None

    def attempt(remaining: float) -> subprocess.CompletedProcess[T]:
        nonlocal last
        result = operation(remaining)
        last = result
        result.check_returncode()
        return result

    try:
        return retry_call(attempt, deadline=deadline, max_retries=max_retries, retry_if=retry_if, loglevel=loglevel)
    except subprocess.CalledProcessError:
        if last is None:
            raise
        return last
