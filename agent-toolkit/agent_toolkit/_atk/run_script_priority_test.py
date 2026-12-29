from __future__ import annotations

import contextlib
import io
import os
import pathlib
import runpy
import subprocess
import sys

import pytest

from agent_toolkit._atk import run_script
from agent_toolkit._common import background_priority


@pytest.mark.parametrize("name", sorted(run_script.BACKGROUND_SCRIPTS))
def test_analysis_script_lowers_priority_when_run_directly(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    script = run_script.PLUGIN_ROOT / run_script.SCRIPT_PATHS[name]
    calls: list[str] = []
    monkeypatch.setattr(sys, "orig_argv", [sys.executable, str(script), "--help"])
    monkeypatch.setattr(sys, "argv", [str(script), "--help"])
    monkeypatch.setattr(background_priority, "lower_after_grace", lambda: calls.append(name))
    monkeypatch.syspath_prepend(str(script.parent))
    with pytest.raises(SystemExit), contextlib.redirect_stdout(io.StringIO()):
        runpy.run_path(str(script), run_name="__main__")
    assert calls == [name]


@pytest.mark.skipif(not hasattr(os, "setpriority"), reason="優先度の引き下げはPOSIXだけで行う")
def test_direct_run_lowers_priority_only_after_the_grace_cpu_time(tmp_path: pathlib.Path) -> None:
    if os.getpriority(os.PRIO_PROCESS, 0) >= background_priority.NICENESS:
        pytest.skip("呼び出し元が既に下げた優先度で動いており、引き下げを観測できない")
    script = tmp_path / "analysis.py"
    script.write_text(
        "import os, sys, time\n"
        "from agent_toolkit._common import background_priority\n"
        "background_priority.GRACE_CPU_SECONDS = 0.3\n"
        "background_priority._CHECK_INTERVAL_SECONDS = 0.05\n"
        "background_priority.lower_for_direct_run(sys.argv[1] if len(sys.argv) > 1 else __file__)\n"
        "before = os.getpriority(os.PRIO_PROCESS, 0)\n"
        "while time.process_time() < 2 and os.getpriority(os.PRIO_PROCESS, 0) == before: pass\n"
        "print(before, os.getpriority(os.PRIO_PROCESS, 0))\n",
        encoding="utf-8",
    )
    environment = {**os.environ, "PYTHONPATH": str(run_script.PLUGIN_ROOT)}

    def priorities(*arguments: str) -> list[int]:
        completed = subprocess.run(
            [sys.executable, *arguments], capture_output=True, text=True, check=True, env=environment, timeout=60
        )
        return [int(value) for value in completed.stdout.split()]

    before = os.getpriority(os.PRIO_PROCESS, 0)
    assert priorities(str(script)) == [before, background_priority.NICENESS]
    assert priorities("-X", "utf8", "-W", "ignore", str(script)) == [before, background_priority.NICENESS]
    assert priorities(str(script), str(tmp_path / "other.py")) == [before, before]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="スレッドごとの優先度はLinuxで確かめる")
def test_work_in_threads_and_their_children_also_yields_after_the_grace(tmp_path: pathlib.Path) -> None:
    if os.getpriority(os.PRIO_PROCESS, 0) >= background_priority.NICENESS:
        pytest.skip("呼び出し元が既に下げた優先度で動いており、引き下げを観測できない")
    script = tmp_path / "threads.py"
    script.write_text(
        "import concurrent.futures, os, subprocess, sys, time\n"
        "from agent_toolkit._common import background_priority\n"
        "background_priority.GRACE_CPU_SECONDS = time.process_time() + 0.5\n"
        "background_priority._CHECK_INTERVAL_SECONDS = 0.05\n"
        "CHILD = 'import os,time\\nwhile time.process_time() < 0.3: pass\\nprint(os.getpriority(os.PRIO_PROCESS, 0))'\n"
        "def work(_):\n"
        "    values = []\n"
        "    while len(values) < 30 and (not values or values[-1] == values[0]):\n"
        "        values.append(int(subprocess.run([sys.executable, '-c', CHILD], capture_output=True, check=True).stdout))\n"
        "    return values[-1], os.getpriority(os.PRIO_PROCESS, 0)\n"
        "background_priority.lower_after_grace()\n"
        "with concurrent.futures.ThreadPoolExecutor(2) as pool:\n"
        "    print(*[value for pair in pool.map(work, range(2)) for value in pair])\n",
        encoding="utf-8",
    )
    completed = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "PYTHONPATH": str(run_script.PLUGIN_ROOT)},
        timeout=60,
    )
    assert completed.stdout.split() == [str(background_priority.NICENESS)] * 4


@pytest.mark.skipif(not hasattr(os, "setpriority"), reason="優先度の引き下げはPOSIXだけで行う")
def test_run_that_ends_before_the_grace_keeps_its_exit_code(tmp_path: pathlib.Path) -> None:
    script = tmp_path / "short.py"
    script.write_text(
        "import time\n"
        "from agent_toolkit._common import background_priority\n"
        "background_priority._CHECK_INTERVAL_SECONDS = 0.01\n"
        "class Slow:\n"
        "    def __del__(self, sleep=time.sleep): sleep(0.1)\n"
        "slow = Slow()\n"
        "background_priority.lower_after_grace()\n",
        encoding="utf-8",
    )
    environment = {**os.environ, "PYTHONPATH": str(run_script.PLUGIN_ROOT)}
    completed = subprocess.run([sys.executable, str(script)], check=False, env=environment, timeout=60)
    assert completed.returncode == 0


def test_pool_workers_end_when_only_their_parent_is_killed(tmp_path: pathlib.Path) -> None:
    script = tmp_path / "pool.py"
    script.write_text(
        "import concurrent.futures, os, time\n"
        "from agent_toolkit._common import background_priority\n"
        "if __name__ == '__main__':\n"
        "    pool = concurrent.futures.ProcessPoolExecutor(2, initializer=background_priority.start_pool_worker)\n"
        "    pool.submit(os.getpid).result()\n"
        "    print('ready', flush=True)\n"
        "    time.sleep(600)\n",
        encoding="utf-8",
    )
    environment = {**os.environ, "PYTHONPATH": str(run_script.PLUGIN_ROOT)}
    with subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, text=True, env=environment) as parent:
        assert parent.stdout is not None
        assert parent.stdout.readline() == "ready\n"
        parent.kill()
        # 子も標準出力を持つため、全部の子が終わるまで読み終わらない。 pyfltr: allow-comment(判断の理由)
        assert parent.communicate(timeout=30)[0] == ""
