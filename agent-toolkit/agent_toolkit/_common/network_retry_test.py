import asyncio
import email.message
import io
import subprocess
import time
import types
import urllib.error

import pytest

from agent_toolkit._common import network_failures, network_retry


@pytest.mark.parametrize(
    ("status", "stderr", "ssh", "expected"),
    [
        (128, b"Connection reset by peer", False, True),
        (255, b"Connection closed by remote host", True, True),
        (255, b"Permission denied\nConnection closed by remote host", True, False),
        (255, b"Host key verification failed.", True, False),
        (255, b"administratively prohibited", True, False),
        (1, b"Connection reset by peer", True, False),
        (128, b"Received HTTP code 502 from proxy after CONNECT", False, True),
        (1, b"gh: Service Unavailable (HTTP 503)", False, True),
        (1, b"gh: Forbidden (HTTP 403)\nConnection reset by peer", False, False),
        (1, b"gh: connect: i/o timeout", False, True),
        (1, b"error connecting to api.github.com\ncheck your internet connection or https://githubstatus.com", False, True),
        (128, b"Permission denied (publickey)\nConnection reset by peer", False, False),
        (128, b"fatal: unable to access: The requested URL returned error: 403", False, False),
        (128, b"fatal: Unable to create 'index.lock': File exists\nConnection reset by peer", False, False),
        (1, b"[rejected] (non-fast-forward)\nConnection reset by peer", False, False),
        (-15, b"Connection reset by peer", False, False),
        (0, b"Connection reset by peer", False, False),
    ],
)
def test_only_transient_process_failures_are_eligible(status, stderr, ssh, expected):
    assert network_failures.is_transient_process_failure(status, stderr, ssh=ssh) is expected


def test_classifies_http_and_does_not_retry_a_hard_process_timeout():
    with urllib.error.HTTPError("https://example.invalid", 502, "", email.message.Message(), io.BytesIO()) as transient:
        assert network_retry.is_transient_error(transient)
    with urllib.error.HTTPError("https://example.invalid", 403, "", email.message.Message(), io.BytesIO()) as forbidden:
        assert not network_retry.is_transient_error(forbidden)
    assert not network_retry.is_transient_error(subprocess.TimeoutExpired(["ssh"], 1))


@pytest.fixture(name="clock")
def _virtual_clock(monkeypatch: pytest.MonkeyPatch) -> types.SimpleNamespace:
    clock = types.SimpleNamespace(now=100.0)
    yield_to_loop = asyncio.sleep

    def sleep(seconds: float) -> None:
        clock.now += seconds

    async def sleep_async(seconds: float) -> None:
        sleep(seconds)
        await yield_to_loop(0)

    monkeypatch.setattr(network_retry, "time", types.SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(asyncio, "sleep", sleep_async)
    return clock


def test_retry_uses_one_deadline_and_keeps_redacted_diagnostic(caplog, clock):
    seen = []

    def attempt(remaining):
        seen.append(remaining)
        if len(seen) < 3:
            raise subprocess.CalledProcessError(128, ["git", "pull"], stderr=b"Connection reset by peer\ntoken=secretvalue")
        return "finished"

    assert network_retry.retry_call(attempt, deadline=clock.now + 2, initial_delay=0.01) == "finished"
    assert 0 < seen[2] < seen[1] < seen[0] == 2
    assert caplog.text.count("Connection reset by peer") == 2
    assert "secretvalue" not in caplog.text


def test_does_not_retry_outside_deadline_and_propagates_the_original_failure(clock):
    error = subprocess.CalledProcessError(128, ["git", "fetch"], stderr=b"Connection reset by peer")
    seen = []

    def attempt(remaining):
        seen.append(remaining)
        raise error

    with pytest.raises(subprocess.CalledProcessError) as caught:
        network_retry.retry_call(attempt, deadline=clock.now + 0.25)
    assert caught.value is error
    assert len(seen) == 1


def test_without_project_dependencies_keeps_original_failure(monkeypatch, clock):
    monkeypatch.setattr(network_retry, "_retry_functools", None)
    error = subprocess.CalledProcessError(128, ["git", "fetch"], stderr=b"Connection reset by peer")
    seen = []

    def attempt(remaining):
        seen.append(remaining)
        raise error

    with pytest.raises(subprocess.CalledProcessError) as caught:
        network_retry.retry_call(attempt, deadline=clock.now + 3)
    assert caught.value is error and len(seen) == 1


def test_async_uses_same_policy_for_one_shot_read(clock):
    async def test():
        loop_observed_wait = asyncio.Event()
        attempts = []

        async def read(remaining):
            attempts.append(remaining)
            if len(attempts) == 1:
                asyncio.get_running_loop().call_soon(loop_observed_wait.set)
                raise subprocess.CalledProcessError(255, ["ssh"], stderr=b"Connection reset by peer")
            assert loop_observed_wait.is_set()
            return "value"

        assert (
            await network_retry.retry_call_async(
                read,
                deadline=clock.now + 2,
                max_retries=2,
                initial_delay=0.01,
                retry_if=lambda error: (
                    isinstance(error, subprocess.CalledProcessError)
                    and network_failures.is_transient_process_failure(error.returncode, error.stderr, ssh=True)
                ),
            )
            == "value"
        )
        assert 0 < attempts[1] < attempts[0] == 2

    asyncio.run(test())
