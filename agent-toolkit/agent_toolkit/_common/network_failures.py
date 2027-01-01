"""依存を導入する前の update-dotfiles が読むため、標準ライブラリだけで動かす。 pyfltr: allow-comment(判断の理由)"""

import errno
import http.client
import re
import socket
import subprocess
import urllib.error

AUTH_FAILURE_MARKERS = (
    "Authentication failed",
    "Permission denied",
    "Unknown public SSH key",
    "Too many authentication failures",
    "No supported authentication methods available",
    "could not read Username",
    "could not read Password",
    "The requested URL returned error: 401",
    "The requested URL returned error: 403",
)
NON_FAST_FORWARD_MARKERS = ("non-fast-forward", "[rejected]", "fetch first", "Not possible to fast-forward")
NETWORK_FAILURE_MARKERS = (
    "Connection reset by peer",
    "Connection closed by",
    "kex_exchange_identification",
    "Connection timed out",
    "Operation timed out",
    "Connection refused",
    "No route to host",
    "Network is unreachable",
    "Could not resolve host",
    "Could not resolve hostname",
    "Received HTTP code 502 from proxy after CONNECT",
    "Recv failure",
    "early EOF",
    "unexpected disconnect",
    "The remote end hung up unexpectedly",
    "i/o timeout",
    "error connecting to ",
)

_PERMANENT_MARKERS = (
    *AUTH_FAILURE_MARKERS,
    *NON_FAST_FORWARD_MARKERS,
    "host key verification failed",
    "remote host identification has changed",
    "certificate verify failed",
    "bad configuration option",
    "bad stdio forwarding specification",
    "administratively prohibited",
    "bad owner or permissions",
)
_NETWORK_ERRNOS = frozenset(
    {errno.ECONNABORTED, errno.ECONNREFUSED, errno.ECONNRESET, errno.EHOSTUNREACH, errno.ENETUNREACH, errno.ETIMEDOUT}
)
TRANSIENT_HTTP_STATUS_CODES = (408, 429, 500, 502, 503, 504, 529)
_HTTP_STATUS = re.compile(r"\b(?:http(?:/\d(?:\.\d)?)? |the requested url returned error: )(\d{3})\b", re.ASCII)


def is_auth_failure(text: str) -> bool:
    lowered = text.lower()
    return any(marker.lower() in lowered for marker in AUTH_FAILURE_MARKERS)


def has_permanent_marker(text: str) -> bool:
    lowered = text.lower()
    return any(marker.lower() in lowered for marker in _PERMANENT_MARKERS)


def is_transient_process_failure(returncode: int, stderr: str | bytes | None, *, ssh: bool = False) -> bool:
    if returncode <= 0:
        return False
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    text = (stderr or "").lower()
    if ".lock" in text or has_permanent_marker(text):
        return False
    if ssh:
        return returncode == 255
    if status := _HTTP_STATUS.search(text):
        return int(status[1]) in TRANSIENT_HTTP_STATUS_CODES
    return any(marker.lower() in text for marker in NETWORK_FAILURE_MARKERS)


def is_incomplete_response(error: Exception) -> bool:
    return isinstance(error, (http.client.IncompleteRead, http.client.RemoteDisconnected))


def is_transient_exception(error: Exception) -> bool:
    if isinstance(error, subprocess.CalledProcessError):
        return is_transient_process_failure(error.returncode, error.stderr)
    if isinstance(error, urllib.error.HTTPError):
        return error.code in TRANSIENT_HTTP_STATUS_CODES
    if isinstance(error, urllib.error.URLError):
        if isinstance(error.reason, Exception):
            return is_transient_exception(error.reason)
        return is_transient_process_failure(1, str(error.reason))
    if isinstance(error, socket.gaierror):
        return error.errno in {socket.EAI_AGAIN, socket.EAI_NONAME}
    if isinstance(error, OSError) and error.errno in _NETWORK_ERRNOS:
        return True
    return isinstance(error, TimeoutError)
