import logging
import time

from agent_toolkit._common import network_failures, network_retry
lazy import httpx

from pytools._internal import common

logger = logging.getLogger(__name__)

_ATTEMPTS = 4
_INITIAL_DELAY = 1.0


def get(client: httpx.Client, url: str, *, timeout: float = 30.0) -> httpx.Response:
    common.check_deadline()
    deadline = time.monotonic() + _ATTEMPTS * (timeout + _INITIAL_DELAY * 2 ** (_ATTEMPTS - 1))
    if (limit := common.current_deadline()) is not None:
        deadline = min(deadline, limit)

    def fetch(remaining: float) -> httpx.Response:
        response = client.get(url, timeout=min(timeout, remaining))
        response.raise_for_status()
        return response

    try:
        return network_retry.retry_call(
            fetch,
            deadline=deadline,
            max_retries=_ATTEMPTS - 1,
            initial_delay=_INITIAL_DELAY,
            retry_if=_is_transient,
            logger=logger,
            loglevel=logging.INFO,
        )
    except httpx.HTTPError, TimeoutError:
        common.check_deadline()
        raise


def _is_transient(error: Exception) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        return status == 429 or 500 <= status <= 599
    if network_failures.has_permanent_marker(str(error)):
        return False
    transient = (httpx.NetworkError, httpx.TimeoutException, httpx.RemoteProtocolError)
    return isinstance(error, transient) or network_retry.is_transient_error(error)
