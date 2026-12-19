"""隔離した実行枠の競合と中断を、コマンド記録の待ち区間へ接続する。"""

import collections.abc
import contextlib
import dataclasses
import json
import os
import pathlib
import subprocess
import sys
import time

import pytest

from agent_toolkit._atk import run_command
from agent_toolkit._common import process_tree


@pytest.mark.parametrize("failed_write", [1, 2])
def test_timing_save_failure_returns_wrapper_failure(monkeypatch, tmp_path, failed_write):
    """計測の保存失敗も有限実行の125と診断で返す。"""
    original = run_command.atomic_write
    writes = 0

    def save(path, content, **kwargs):
        nonlocal writes
        if path.name == "timing.json":
            writes += 1
            if writes == failed_write:
                raise OSError("journal unavailable")
        return original(path, content, **kwargs)

    monkeypatch.setattr(run_command, "atomic_write", save)
    monkeypatch.setattr(run_command.managed_temp, "create_output_temp", lambda _prefix: tmp_path)
    observed, code, failure = run_command.execute([sys.executable, "-c", "pass"], tmp_path, 10)
    assert code == observed["wrapper_exit_code"] == 125
    assert failure and "journal unavailable" in failure
    assert observed["record_path"] is None


def test_journal_keeps_initial_wait_once(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """通知境界を差し替え、開始前の待機の開始・完了を重複計上せず1区間として保存する。"""

    @contextlib.contextmanager
    def hold(*, label: str, on_wait_interval, **kwargs) -> collections.abc.Generator[None]:
        del kwargs
        assert label
        wait = run_command.execution_slot.SlotWait("initial", 0, "start")
        on_wait_interval(wait)
        on_wait_interval(dataclasses.replace(wait, finished_at="end", elapsed=0.1, outcome="acquired"))
        yield

    monkeypatch.setattr(run_command.execution_slot, "hold", hold)
    monkeypatch.setattr(run_command.managed_temp, "create_output_temp", lambda _prefix: tmp_path)
    observed, code, failure = run_command.execute([sys.executable, "-c", "pass"], tmp_path, 10, verification=True)
    assert code == 0 and failure is None
    waits = observed["timing"]["slot_waits"]
    assert waits is not None
    assert [(wait["kind"], wait["sequence"]) for wait in waits] == [("initial", 0)]
    assert all(wait["elapsed"] == 0.1 and wait["finished_at"] == "end" for wait in waits)
    assert json.loads((tmp_path / "timing.json").read_text(encoding="utf-8")) == observed["timing"]


@contextlib.contextmanager
def _slot_holder(driver: pathlib.Path, tmp_path: pathlib.Path) -> collections.abc.Generator[dict[str, str]]:
    environment = {
        **os.environ,
        "PYFLTR_CACHE_DIR": str(tmp_path / "cache"),
        "PYTHONPATH": str(pathlib.Path(run_command.__file__).resolve().parents[2]),
    }
    with subprocess.Popen([sys.executable, str(driver), "holder", str(tmp_path)], env=environment) as holder:
        try:
            deadline = time.monotonic() + 15
            while not (tmp_path / "ready").exists() and time.monotonic() < deadline:
                assert holder.poll() is None
                time.sleep(0.01)
            assert (tmp_path / "ready").exists()
            yield environment
        finally:
            (tmp_path / "release").touch()
            process_tree.stop_process_tree(holder)


# 保持者は`release`の作成まで枠を持ち、`child`は子孫として枠を短く取る。  pyfltr: allow-comment
# 競合側は記録先を一時領域へ向けて`else`の後を実行する。  pyfltr: allow-comment
_RELEASED_HOLDER_DRIVER = (
    "import json,pathlib,sys,time\n"
    "from pyfltr.command import execution_slot\n"
    "from agent_toolkit._atk import run_command\n"
    "root=pathlib.Path(sys.argv[2])\n"
    "if sys.argv[1]=='holder':\n"
    "    with execution_slot.hold(label='holder'):\n"
    "        (root/'ready').touch()\n"
    "        deadline=time.monotonic()+20\n"
    "        while not (root/'release').exists():\n"
    "            if time.monotonic()>deadline: raise TimeoutError('release')\n"
    "            time.sleep(0.01)\n"
    "elif sys.argv[1]=='child':\n"
    "    with execution_slot.hold(label='child'):\n"
    "        time.sleep(0.3)\n"
    "else:\n"
    "    run_command.managed_temp.create_output_temp=lambda prefix: root\n"
)


@pytest.mark.parametrize("interrupt", [False, True])
def test_slot_wait_journal_survives_completion_and_interruption(tmp_path: pathlib.Path, interrupt: bool) -> None:
    driver = tmp_path / "driver.py"
    driver.write_text(
        _RELEASED_HOLDER_DRIVER + "    notify=run_command._notify_slot_wait\n"
        "    def competing(owner):\n"
        "        notify(owner)\n"
        "        (root/'competing').touch()\n"
        "        if sys.argv[1]=='interrupt': raise KeyboardInterrupt\n"
        "    run_command._notify_slot_wait=competing\n"
        "    try:\n"
        "        result=run_command.execute([sys.executable,'-c','print(42)'],root,10,verification=True)\n"
        "    except KeyboardInterrupt:\n"
        "        raise SystemExit(130)\n"
        "    print(json.dumps(result[0]))\n",
        encoding="utf-8",
    )
    with (
        _slot_holder(driver, tmp_path) as environment,
        subprocess.Popen(
            [sys.executable, str(driver), "interrupt" if interrupt else "run", str(tmp_path)],
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        ) as contender,
    ):
        try:
            journal = tmp_path / "timing.json"
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                # journalの開始通知は取得試行より先に出る。保持者の解放は実際の競合到達後に行う。
                if (tmp_path / "competing").exists():
                    break
                assert contender.poll() is None
                time.sleep(0.01)
            assert (tmp_path / "competing").exists() and journal.exists()
            (tmp_path / "release").touch()
            stdout, stderr = contender.communicate(timeout=20)
            assert contender.returncode == (130 if interrupt else 0), stderr
            assert stderr.count("その解放を待ってから検証を実行する") == 1 and "label=holder" in stderr, stderr
            timing = json.loads(journal.read_text(encoding="utf-8"))
            assert len(timing["slot_waits"]) == 1
            wait = timing["slot_waits"][0]
            assert wait["kind"] == "initial" and wait["sequence"] == 0
            assert wait["finished_at"] is not None and wait["elapsed"] > 0
            assert wait["outcome"] == ("interrupted" if interrupt else "acquired")
            if interrupt:
                assert timing["command_started_at"] is None and timing["command_elapsed"] is None
            else:
                result = json.loads(stdout)
                assert result["timing"] == timing
                assert result["child_exit_code"] == 0
                assert pathlib.Path(result["stdout_path"]).read_text(encoding="utf-8") == "42\n"
                assert timing["elapsed"] >= timing["command_elapsed"]
        finally:
            process_tree.stop_process_tree(contender)


@pytest.mark.timeout(60)
def test_descendant_slot_wait_is_excluded_from_timeout(tmp_path: pathlib.Path) -> None:
    """子孫が実行枠を取る検証は、他の保持者を待つ間を時間上限に数えず、待ちと処理を記録に分けて残す。  pyfltr: allow-comment"""
    timeout = 2
    driver = tmp_path / "driver.py"
    driver.write_text(
        _RELEASED_HOLDER_DRIVER + "    notify=run_command._notify_slot_wait\n"
        "    def waiting(owner):\n"
        "        notify(owner)\n"
        "        (root/'waiting').touch()\n"
        "    run_command._notify_slot_wait=waiting\n"
        "    argv=[sys.executable,str(pathlib.Path(sys.argv[0]).resolve()),'child',str(root)]\n"
        f"    print(json.dumps(run_command.execute(argv,root,{timeout},descendant_slot=True)[0]))\n",
        encoding="utf-8",
    )
    with (
        _slot_holder(driver, tmp_path) as environment,
        subprocess.Popen(
            [sys.executable, str(driver), "run", str(tmp_path)],
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        ) as contender,
    ):
        try:
            deadline = time.monotonic() + 15
            while not (tmp_path / "waiting").exists() and time.monotonic() < deadline:
                assert contender.poll() is None
                time.sleep(0.01)
            assert (tmp_path / "waiting").exists()
            # 待ちの通知の観測から時間上限より長く保持し、待ちの長さを起動の速さに依存させない。  pyfltr: allow-comment
            time.sleep(timeout + 1)
            (tmp_path / "release").touch()
            stdout, stderr = contender.communicate(timeout=20)
        finally:
            process_tree.stop_process_tree(contender)
    assert contender.returncode == 0, stderr
    assert stderr.count("その解放を待ってから検証を実行する") == 1, stderr
    assert "label=holder" in stderr
    result = json.loads(stdout)
    assert result["timed_out"] is False and result["child_exit_code"] == 0
    waits = result["timing"]["slot_waits"]
    # 解放から子の終了までが照会の間隔より短いと、待ちは子の終了で閉じる。  pyfltr: allow-comment
    assert [wait["kind"] for wait in waits] == ["descendant"] and waits[0]["outcome"] in {"released", "ended"}
    assert waits[0]["elapsed"] > timeout
    assert result["timing"]["command_elapsed"] > timeout


_LIMIT_DRIVER = _RELEASED_HOLDER_DRIVER + (
    "    child=[sys.executable,'-c','import pathlib,sys; pathlib.Path(sys.argv[1]).touch()',str(root/'started')]\n"
    "    sys.argv=['verify-command',*sys.argv[3:],'--',*child]\n"
    "    raise SystemExit(run_command.main())\n"
)


@pytest.mark.timeout(60)
def test_slot_wait_timeout_skips_child_and_records_reason(tmp_path: pathlib.Path) -> None:
    """待ちの上限を指定した検証は子を起動せずに終え、理由を出力・記録・終了コードで示す。  pyfltr: allow-comment"""
    driver = tmp_path / "driver.py"
    driver.write_text(_LIMIT_DRIVER, encoding="utf-8")
    with _slot_holder(driver, tmp_path) as environment:
        completed = subprocess.run(
            [sys.executable, str(driver), "run", str(tmp_path), "--slot-wait-timeout", "1"],
            cwd=tmp_path,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=40,
            check=False,
        )
    assert completed.returncode == run_command._EXIT_SLOT_WAIT_TIMEOUT, completed.stderr
    assert completed.stderr.count("その解放を待ってから検証を実行する") == 1, completed.stderr
    assert "同じ対象をそのまま起動し直してよい" in completed.stderr
    assert not (tmp_path / "started").exists()
    result = json.loads(completed.stdout)
    assert result["slot_wait_timed_out"] is True
    assert result["wrapper_exit_code"] == run_command._EXIT_SLOT_WAIT_TIMEOUT
    record = json.loads((tmp_path / "record.json").read_text(encoding="utf-8"))
    assert record["slot_wait_timed_out"] is True and record["child_exit_code"] is None and record["timed_out"] is False
    timing = json.loads((tmp_path / "timing.json").read_text(encoding="utf-8"))
    assert timing["slot_wait_timed_out"] is True and timing["command_started_at"] is None
    assert [wait["outcome"] for wait in timing["slot_waits"]] == ["aborted"]


@pytest.mark.timeout(60)
def test_slot_wait_without_limit_runs_after_release(tmp_path: pathlib.Path) -> None:
    """待ちの上限を指定しない検証は、保持者の解放後に子を起動し、従来どおりの結果を返す。  pyfltr: allow-comment"""
    driver = tmp_path / "driver.py"
    driver.write_text(_LIMIT_DRIVER, encoding="utf-8")
    with (
        _slot_holder(driver, tmp_path) as environment,
        subprocess.Popen(
            [sys.executable, str(driver), "run", str(tmp_path)],
            cwd=tmp_path,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        ) as contender,
    ):
        try:
            journal = tmp_path / "timing.json"
            deadline = time.monotonic() + 15
            while not journal.exists() and time.monotonic() < deadline:
                assert contender.poll() is None
                time.sleep(0.01)
            time.sleep(1.5)
            assert contender.poll() is None and not (tmp_path / "started").exists()
            (tmp_path / "release").touch()
            stdout, stderr = contender.communicate(timeout=20)
        finally:
            process_tree.stop_process_tree(contender)
    assert contender.returncode == 0, stderr
    assert stderr.count("その解放を待ってから検証を実行する") == 1, stderr
    assert (tmp_path / "started").exists()
    result = json.loads(stdout)
    assert result["slot_wait_timed_out"] is False and result["wrapper_exit_code"] == 0 and result["failure"] is None
