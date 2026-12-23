import logging
import time

from agent_toolkit._common import network_retry
lazy import httpx

from pytools._internal import common

logger = logging.getLogger(__name__)

# 瞬断を3回まで越え、1回の取得の待機を合計約7秒（1・2・4秒と揺らぎ）に抑える。  pyfltr: allow-comment
_ATTEMPTS = 4
_INITIAL_DELAY = 1.0


def get(client: httpx.Client, url: str, *, timeout: float = 30.0) -> httpx.Response:
    """接続失敗・タイムアウト・HTTP 429・5xxだけを再試行し、404などは`HTTPStatusError`を送出する。 pyfltr: allow-comment

    `common.deadline`の期限を過ぎた時は`common.DeadlineError`を送出する。  pyfltr: allow-comment
    """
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
        )
    except httpx.HTTPError, TimeoutError:
        common.check_deadline()
        raise


def _is_transient(error: Exception) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        return status == 429 or 500 <= status <= 599
    return isinstance(error, (httpx.NetworkError, httpx.TimeoutException)) or network_retry.is_transient_error(error)
