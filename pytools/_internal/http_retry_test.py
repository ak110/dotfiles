import time

import httpx
import pytest

from pytools._internal import common, http_retry


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    delays: list[float] = []
    monkeypatch.setattr(http_retry.time, "sleep", delays.append)
    return delays


def _client(responses: list[int | type[httpx.TransportError]], requests: list[str]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        result = responses.pop(0) if responses else 200
        if isinstance(result, int):
            return httpx.Response(result, content=b"body")
        raise result("一時的な通信障害", request=request)

    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("failure", [429, 500, 502, 503, 599, httpx.ConnectError, httpx.ReadTimeout, httpx.ConnectTimeout])
def test_transient_failures_are_retried_until_success(failure: int | type[httpx.TransportError], _no_wait: list[float]) -> None:
    requests: list[str] = []
    with _client([failure, failure, failure], requests) as client:
        assert http_retry.get(client, "https://example.test/file").content == b"body"
    assert len(requests) == 4
    assert len(_no_wait) == 3
    assert [1.0 <= _no_wait[0] <= 1.5, 2.0 <= _no_wait[1] <= 3.0, 4.0 <= _no_wait[2] <= 6.0] == [True] * 3


@pytest.mark.parametrize("status", [400, 403, 404])
def test_permanent_status_is_not_retried(status: int, _no_wait: list[float]) -> None:
    requests: list[str] = []
    with _client([status], requests) as client, pytest.raises(httpx.HTTPStatusError) as raised:
        http_retry.get(client, "https://example.test/file")
    assert raised.value.response.status_code == status
    assert len(requests) == 1
    assert not _no_wait


def test_transient_failure_stops_after_four_attempts() -> None:
    requests: list[str] = []
    with _client([httpx.ConnectError] * 10, requests) as client, pytest.raises(httpx.ConnectError):
        http_retry.get(client, "https://example.test/file")
    assert len(requests) == 4


def test_deadline_limits_the_request_and_is_reported_as_deadline() -> None:
    limits: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        limits.append(request.extensions["timeout"]["read"])
        while time.monotonic() < at:
            pass
        raise httpx.ReadTimeout("期限", request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        at = time.monotonic() + 0.05
        with pytest.raises(common.DeadlineError), common.deadline(at):
            http_retry.get(client, "https://example.test/file")
    assert len(limits) == 1
    assert limits[0] <= 0.05
