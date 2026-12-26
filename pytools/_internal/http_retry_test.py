import socket
import threading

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


@pytest.mark.parametrize(
    "failure",
    [429, 500, 502, 503, 599, httpx.ConnectError, httpx.ReadTimeout, httpx.ConnectTimeout, httpx.RemoteProtocolError],
)
def test_transient_failures_are_retried_until_success(
    failure: int | type[httpx.TransportError], _no_wait: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    requests: list[str] = []
    with _client([failure, failure, failure], requests) as client:
        assert http_retry.get(client, "https://example.test/file").content == b"body"
    assert len(requests) == 4
    assert len(_no_wait) == 3
    assert not [record for record in caplog.records if record.levelname == "WARNING"], "回復した取得は警告を残さない"
    assert [1.0 <= _no_wait[0] <= 1.5, 2.0 <= _no_wait[1] <= 3.0, 4.0 <= _no_wait[2] <= 6.0] == [True] * 3


@pytest.mark.parametrize("status", [400, 403, 404])
def test_permanent_status_is_not_retried(status: int, _no_wait: list[float]) -> None:
    requests: list[str] = []
    with _client([status], requests) as client, pytest.raises(httpx.HTTPStatusError) as raised:
        http_retry.get(client, "https://example.test/file")
    assert raised.value.response.status_code == status
    assert len(requests) == 1
    assert not _no_wait


@pytest.mark.parametrize(
    "sent", [b"", b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\nbo"], ids=["before_response", "within_body"]
)
def test_server_disconnect_is_retried(sent: bytes) -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:

        def serve() -> None:
            for reply in (sent, b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nbody"):
                connection, _ = server.accept()
                with connection:
                    connection.recv(65536)
                    connection.sendall(reply)

        # 再試行しない不具合が入ると受け付けが終わらないため、終了を妨げないスレッドで動かす。 pyfltr: allow-comment(判断の理由)
        serving = threading.Thread(target=serve, daemon=True)
        serving.start()
        with httpx.Client(trust_env=False) as client:
            assert http_retry.get(client, f"http://127.0.0.1:{server.getsockname()[1]}/file").content == b"body"
        serving.join()


def test_certificate_failure_is_not_retried(_no_wait: list[float]) -> None:
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        raise httpx.ConnectError(
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: self-signed certificate (_ssl.c:1032)", request=request
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client, pytest.raises(httpx.ConnectError):
        http_retry.get(client, "https://example.test/file")
    assert len(requests) == 1
    assert not _no_wait


def test_transient_failure_stops_after_four_attempts() -> None:
    requests: list[str] = []
    with _client([httpx.ConnectError] * 10, requests) as client, pytest.raises(httpx.ConnectError):
        http_retry.get(client, "https://example.test/file")
    assert len(requests) == 4


def test_deadline_limits_the_request_and_is_reported_as_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    limits: list[float] = []
    now = 100.0
    monkeypatch.setattr(http_retry.time, "monotonic", lambda: now)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal now
        limits.append(request.extensions["timeout"]["read"])
        now += 5
        raise httpx.ReadTimeout("期限", request=request)

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(common.DeadlineError),
        common.deadline(now + 5),
    ):
        http_retry.get(client, "https://example.test/file")
    assert limits == [5]
