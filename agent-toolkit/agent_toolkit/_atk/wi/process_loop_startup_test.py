import threading

import pytest

from agent_toolkit._atk.wi import process_loop_startup


@pytest.mark.parametrize("interrupted", [False, True])
def test_long_wait_repeats_only_while_current(monkeypatch, interrupted):
    notices = []
    got_heartbeat = threading.Event()

    def capture(*words, **_options):
        line = " ".join(words)
        notices.append(line)
        if "秒経過" in line:
            got_heartbeat.set()

    monkeypatch.setattr(process_loop_startup, "print", capture, raising=False)
    monkeypatch.setattr(process_loop_startup, "_HEARTBEAT_SECONDS", 0.01)

    def wait_once():
        with process_loop_startup.waiting("再開前の圧縮"):
            current = process_loop_startup.current_wait()
            assert current is not None and current.name == "再開前の圧縮"
            assert got_heartbeat.wait(3)
            if interrupted:
                raise InterruptedError

    if interrupted:
        with pytest.raises(InterruptedError):
            wait_once()
    else:
        wait_once()
    assert process_loop_startup.current_wait() is None
    assert notices[0] == "起動待ち: 再開前の圧縮"
    assert "起動待ち: 再開前の圧縮（" in notices[1]
    assert notices[-1].startswith("起動準備済み:") is not interrupted
    previous = notices.copy()
    with process_loop_startup.waiting("再開ロックの取得"):
        current = process_loop_startup.current_wait()
        assert current is not None and current.name == "再開ロックの取得"
    assert notices[: len(previous)] == previous
    assert all("再開前の圧縮" not in line for line in notices[len(previous) :])
