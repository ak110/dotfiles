import subprocess
import sys
import time

import psutil
import pytest

from agent_toolkit._testing import process_state


def test_running_process_is_not_stopped() -> None:
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"]) as child:
        try:
            assert not process_state.stopped(child.pid)
        finally:
            child.kill()
            child.wait()


def test_reaped_process_is_stopped() -> None:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    assert process_state.stopped(child.pid)


@pytest.mark.skipif(sys.platform == "win32", reason="Windowsにはゾンビの状態が無い")
def test_unreaped_child_is_stopped() -> None:
    with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
        while psutil.Process(child.pid).status() != psutil.STATUS_ZOMBIE:
            time.sleep(0.01)
        assert process_state.stopped(child.pid)
