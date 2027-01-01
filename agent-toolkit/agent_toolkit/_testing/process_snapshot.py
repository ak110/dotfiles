from unittest import mock

import psutil

from agent_toolkit._common import process_scan


def replace(monkeypatch, entries):

    monkeypatch.setattr(process_scan.process_identity, "start_id", lambda _process: None)

    def pids(**_kwargs):
        return [process.pid for process in entries]

    def ppid_map():
        return {process.pid: process.info["ppid"] for process in entries}

    def process(pid, **_kwargs):
        result = next((item for item in entries if item.pid == pid), None)
        if result is None:
            raise psutil.NoSuchProcess(pid)
        result.ppid.return_value = result.info["ppid"]
        return result

    monkeypatch.setattr(psutil, "pids", pids)
    monkeypatch.setattr(psutil, "_ppid_map", ppid_map)
    monkeypatch.setattr(psutil, "Process", process)
    monkeypatch.setattr(process_scan, "_proc_children", lambda pid: [pid_ for pid_, ppid in ppid_map().items() if ppid == pid])
    monkeypatch.setattr(process_scan, "_proc_ppid", ppid_map().get)


def fake_process(pid, ppid):
    process = mock.Mock(pid=pid, info={"ppid": ppid})
    process.create_time.return_value = float(pid)
    process.is_running.return_value = True
    process.status.return_value = psutil.STATUS_RUNNING
    process.cmdline.return_value = ["owned"]

    def stop(**_kwargs):
        process.is_running.return_value = False
        process.status.return_value = psutil.STATUS_DEAD

    process.terminate.side_effect = process.kill.side_effect = stop
    return process


def unkillable_process(status, *, kill_error=None):
    process = fake_process(900001, 0)
    process.status.return_value = status
    process.terminate.side_effect = None
    process.kill.side_effect = kill_error
    process.name.return_value = "claude"
    return process
