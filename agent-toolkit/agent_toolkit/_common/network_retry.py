import contextlib
import contextvars
import logging
import subprocess
import time
from collections.abc import Awaitable, Callable, Generator
from types import ModuleType

from agent_toolkit._common import network_failures
from agent_toolkit._common.diagnostic_redaction import diagnostic_excerpt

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


_in_background: contextvars.ContextVar[bool] = contextvars.ContextVar("retry_in_background", default=False)


@contextlib.contextmanager
def background_reads() -> Generator[None]:
    """繰り返す取得では、つながらない間に再試行の行がログを埋めるため、途中の再試行をDEBUGで書く。
    pyfltr: allow-comment(判断の理由)
    """
    token = _in_background.set(True)
    try:
        yield
    finally:
        _in_background.reset(token)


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
            logging.DEBUG if _in_background.get() else self.loglevel,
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
        raise error.original from error.original.__cause__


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
        raise error.original from error.original.__cause__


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
