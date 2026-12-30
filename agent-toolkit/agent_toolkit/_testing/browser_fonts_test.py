import email.message
import hashlib
import http.client
import io
import ssl
import time
import urllib.error
import urllib.request
from unittest.mock import Mock

import pytest

from agent_toolkit._testing import browser_fonts

_URL = "https://example.invalid/font.deb"
_DIGEST = hashlib.sha256(b"package").hexdigest()


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.URLError(ssl.SSLEOFError("UNEXPECTED_EOF_WHILE_READING")),
        http.client.IncompleteRead(b"pack"),
        TimeoutError(),
    ],
)
def test_download_recovers_from_interrupted_transfer(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    waits: list[float] = []
    monkeypatch.setattr(time, "sleep", waits.append)
    with urllib.error.HTTPError(_URL, 503, "", email.message.Message(), io.BytesIO()) as unavailable:
        monkeypatch.setattr(urllib.request, "urlopen", Mock(side_effect=[error, unavailable, io.BytesIO(b"package")]))

        assert browser_fonts._download("font.deb", _DIGEST, _URL) == b"package"
    assert len(waits) == 2 and all(0 < delay < 5 for delay in waits)


def test_download_limits_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    request = Mock(side_effect=TimeoutError)
    monkeypatch.setattr(urllib.request, "urlopen", request)
    monkeypatch.setattr(time, "sleep", Mock())

    with pytest.raises(browser_fonts.FontFetchError) as failure:
        browser_fonts._download("font.deb", _DIGEST, _URL)

    assert isinstance(failure.value.__cause__, TimeoutError)
    assert request.call_count == 3


def test_download_rejects_missing_or_corrupt_package_without_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    with urllib.error.HTTPError(_URL, 404, "", email.message.Message(), io.BytesIO()) as missing:
        request = Mock(side_effect=[missing, io.BytesIO(b"corrupt")])
        monkeypatch.setattr(urllib.request, "urlopen", request)

        with pytest.raises(browser_fonts.FontFetchError) as failure:
            browser_fonts._download("font.deb", _DIGEST, _URL)
        assert failure.value.__cause__ is missing
        with pytest.raises(browser_fonts.FontFetchError, match="SHA-256"):
            browser_fonts._download("font.deb", _DIGEST, _URL)
    assert request.call_count == 2
