from __future__ import annotations

import hashlib
import json
import logging
import os
import pathlib
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any

import pytest

from agent_toolkit import atk
from agent_toolkit._atk.wi import layout, submit
from agent_toolkit._common import recorded_process, session_registry, state_paths
from agent_toolkit._testing import git_repository, isolation
from agent_toolkit._testing.run_skill_support import set_orchestrate_environment

_REQUEST: dict[str, Any] = {
    "request_id": "request-1",
    "target_repo": "github.com/example/product",
    "source": "agent",
    "origin": {"kind": "agent", "text": "登録する確定要求の原文"},
    "requirements": ["動作を改善する"],
    "observations": ["再現した事象"],
    "evidence": ["観測の実本文"],
    "update_targets": ["新規登録する。更新対象なし"],
}

_ENGINE = """\
import datetime, json, os, pathlib, re, sys
if "availability-probe" in sys.argv[-1]:
    print(json.dumps({{"type": "result", "is_error": False}}))
    sys.exit(0)
from agent_toolkit._atk.wi import add, submit
from agent_toolkit._testing.wi_bodies import UWI_DECISION_FIELDS
from agent_toolkit._common import private_notes
startup = json.loads(os.environ["AGENT_TOOLKIT_SESSION_START_INPUT"])
path = pathlib.Path(re.search(r"独立WI受付: (.*?)。", startup["arguments"]).group(1))
playbook = pathlib.Path(re.search(r"手順書: (.*?)。", startup["arguments"]).group(1))
assert playbook.is_absolute() and playbook.as_posix().endswith("/" + submit._PLAYBOOK.as_posix())
assert startup["skill"] == submit.SKILL and startup["accepted_scopes"] == [submit.SKILL]
assert "同名のスキルは起動しない。入口のスキル`agent-toolkit:atk-mode`を起動し" in sys.argv[-1]
run = json.loads(path.read_text(encoding="utf-8"))
assert pathlib.Path.cwd() == path.parent / "checkout"
assert (pathlib.Path.cwd() / ".git").is_dir()
assert not any(name in os.environ for name in (
    "AGENT_TOOLKIT_OWNER_SESSION", "CODEX_THREAD_ID", "AGENT_TOOLKIT_LANE_SESSION_ID",
    "AGENT_TOOLKIT_RESTART_SPEC", "AGENT_TOOLKIT_HANDOFF_PATH",
    "GIT_INDEX_FILE", "GIT_WORK_TREE"
))
notes = private_notes.default_private_notes()
primary = min(item["request_id"] for item in run["requests"])
binding = json.dumps(dict([(startup["run_id"], [primary])]))
body = "---\\nwi_submit_bindings: " + binding
body += "\\n---\\n# 確認\\n確定要求を確認した。\\n\\n## 判断材料\\n\\n" + UWI_DECISION_FIELDS
saved = add.add_entries(notes, messages=[body], target_repo=run["target_repo"],
    source="agent", now=datetime.datetime.now(datetime.UTC), entry_type="uwi", question_type="yes-no",
    scope=startup["skill"])
status = os.environ.get("SUBMIT_TEST_PRIMARY_STATUS", "reused")
result = submit.Result(run_id=startup["run_id"], results=[submit.Disposition(
    request_id=item["request_id"], status=status if item["request_id"] == primary else "unnecessary",
    files=saved if item["request_id"] == primary else [], reason="隔離した要求ごとの判定"
) for item in run["requests"]])
result_path = path.parent / "finish-input.json"
result_path.write_text(result.model_dump_json(), encoding="utf-8")
from agent_toolkit import atk
try:
    atk.main(["wi", "submit", "--finish", str(result_path)])
except SystemExit as error:
    assert error.code == 0
print(json.dumps({{"type": "result", "is_error": False}}))
"""


def _write_engine(launcher: pathlib.Path, python: str | pathlib.Path) -> None:
    source = launcher.with_suffix(".py")
    source.write_text(_ENGINE.format(), encoding="utf-8")
    launcher.write_text(f'#!/bin/sh\nexec {shlex.quote(str(python))} {shlex.quote(str(source))} "$@"\n', encoding="utf-8")
    launcher.chmod(0o700)


@pytest.fixture(name="shared_runtime", scope="module")
def _shared_runtime(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    return tmp_path_factory.mktemp("submit")


def test_child_playbook_exists_with_session_contract() -> None:
    playbook = pathlib.Path(submit.__file__).resolve().parents[3] / submit._PLAYBOOK  # pylint: disable=protected-access
    assert "\n### 投入セッション契約\n" in playbook.read_text(encoding="utf-8")


@pytest.fixture(name="notes")
def _notes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    notes = tmp_path / "notes"
    git_repository.init_repository(notes)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "state"))
    return notes


def _call(arguments: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "submit", *arguments])
    captured = capsys.readouterr()
    assert isinstance(result.value.code, int)
    return result.value.code, captured.out, captured.err


def _wait_receipt(identifier: str) -> dict[str, Any]:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        value = submit.show(identifier)
        if value["run"] and value["run"]["status"] in {"failed", "completed"}:
            owner = session_registry.ProcessIdentity(**value["receipt"]["owner"])
            if not owner.exists():
                return value
        time.sleep(0.02)
    return pytest.fail(f"独立したスーパーバイザーが終了しなかった: {submit.show(identifier)}")


@pytest.mark.skipif(os.name == "nt", reason="POSIXのshebangと独立セッションの実境界を確認する")
@pytest.mark.parametrize(
    ("batched", "remote"), [(False, False), (True, False), (False, True)], ids=["single", "batch", "sync-worker"]
)
@pytest.mark.usefixtures("share_package_caches")
@pytest.mark.cpu_limit(
    4.0,
    reason=(
        "配布コピーと独立した実子を使い、親/配布物撤去後の完了・再送ticket同一性と同期を確認する（Linux CI CPU合計最大1"
        ".869秒）。"
    ),
)
@pytest.mark.timeout(60)
def test_parent_exit_resend_ticket_and_synced_finish(
    notes, tmp_path, monkeypatch, capsys, host_environ, shared_runtime, batched, remote
):
    """親と配布物が消えた後も、独立した実子が完了・再送ticketの同一性・同期を保って終える。  pyfltr: allow-comment

    配布物の複製からuvで実子の実行環境を用意し、shebangと独立セッションの実境界を越えた実プロセスの連鎖を確かめる。
    プロセス内の呼び出しへ置き換えると確かめる境界が変わるため、実プロセスのまま個別の時間上限を設ける。
    負荷平均3の6コアで単独4.6〜6.1秒かかり、負荷平均12〜15では数倍に伸びて全体の10秒上限を超えた。
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    engine = bin_dir / "claude"
    _write_engine(engine, sys.executable)
    upstream = tmp_path / "upstream"
    sync_ready = tmp_path / "sync-ready"
    sync_release = tmp_path / "sync-release"
    if remote:
        # pyfltr: allow-comment 完了の実行はスーパーバイザーが同期しないため、未完了の実行で再開AWIを同期する子を確かめる。
        monkeypatch.setenv("SUBMIT_TEST_PRIMARY_STATUS", "incomplete")
        isolation.allow_owned_background_sync(monkeypatch, tmp_path)
        git_repository.commit_all(notes, "同期の起点")
        branch = git_repository.git_output(notes, "branch", "--show-current")
        git_repository.init_bare_repository(upstream, initial_branch=branch)
        git_repository.run_git(notes, "remote", "add", "origin", str(upstream))
        git_repository.run_git(notes, "push", "--set-upstream", "origin", "HEAD")
        git = shutil.which("git")
        assert git is not None
        shim = bin_dir / "git"
        shim.write_text(
            f"#!{sys.executable}\n"
            "import os, pathlib, sys, time\n"
            "if '--no-write-fetch-head' in sys.argv and '--refmap=' in sys.argv:\n"
            f"    pathlib.Path({str(sync_ready)!r}).touch()\n"
            "    deadline = time.monotonic() + 30\n"
            f"    while not pathlib.Path({str(sync_release)!r}).exists():\n"
            "        assert time.monotonic() < deadline\n"
            "        time.sleep(0.02)\n"
            f"os.execv({git!r}, [{git!r}, *sys.argv[1:]])\n",
            encoding="utf-8",
        )
        shim.chmod(0o700)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    set_orchestrate_environment(monkeypatch, "claude:sonnet/high")
    monkeypatch.setenv("PYTHONPATH", str(pathlib.Path(submit.__file__).resolve().parents[3]))
    for name in (
        "AGENT_TOOLKIT_OWNER_SESSION",
        "CODEX_THREAD_ID",
        "AGENT_TOOLKIT_LANE_SESSION_ID",
        "AGENT_TOOLKIT_RESTART_SPEC",
        "AGENT_TOOLKIT_HANDOFF_PATH",
        "GIT_INDEX_FILE",
        "GIT_WORK_TREE",
    ):
        monkeypatch.setenv(name, "parent")
    source = tmp_path / "product" / "plugin"
    shutil.copytree(
        pathlib.Path(submit.__file__).resolve().parents[3],
        source,
        ignore=shutil.ignore_patterns(".venv", "__pycache__", ".git", "*_test.py"),
    )
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", str(shared_runtime / "python"))
    monkeypatch.setenv("AGENT_TOOLKIT_RUNTIME_DATA", str(shared_runtime / ("runtime " + "x" * 125) / ("y" * 120)))
    uv = shutil.which("uv", path=host_environ()["PATH"])
    assert uv is not None
    bootstrap = [uv, "run", "--no-cache", "--no-config", "--no-project", "--python", "3.15", "python"]
    prepared = subprocess.run(
        [*bootstrap, str(source / "scripts/launch.py"), "--prepare", "agent_toolkit/atk.py"],
        cwd=tmp_path,
        env=os.environ.copy(),
        capture_output=True,
        timeout=45,
        check=False,
    )
    assert prepared.returncode == 0, prepared.stderr.decode()
    resolved = subprocess.run(
        [
            *bootstrap,
            "-c",
            "import os,pathlib,sys; from agent_toolkit._common import plugin_environment; "
            "print(plugin_environment.prepared_python(pathlib.Path(sys.argv[1]),os.environ))",
            str(source),
        ],
        cwd=tmp_path,
        env=os.environ.copy(),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert resolved.returncode == 0, resolved.stderr.decode()
    shared_python = pathlib.Path(resolved.stdout.decode().strip())
    assert shared_python.is_file()
    assert not shared_python.is_relative_to(source)
    assert len(os.fsencode(shared_python)) + len(b"#!\n") > 257
    _write_engine(engine, shared_python)
    parent = tmp_path / "parent"
    parent.mkdir()
    request = parent / "request.json"
    requests: list[dict[str, Any]] = [_REQUEST]
    if batched:
        requests.append(dict(_REQUEST, request_id="request-2", origin={"kind": "human", "text": "第二の原文"}))
    payload = requests if batched else requests[0]
    request.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    result = subprocess.run(
        [str(source / "scripts/atk"), "wi", "submit", "--request-file", str(request)],
        cwd=parent,
        env=os.environ.copy(),
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr.decode()
    accepted = json.loads(result.stdout)
    receipts = accepted if batched else [accepted]
    assert [submit.validate_ticket(item["ticket"]).request_id for item in receipts] == [item["request_id"] for item in requests]
    value = None
    copy: pathlib.Path | None = None
    try:
        request.unlink()
        parent.rmdir()
        shutil.rmtree(source.parent)
        if remote:
            deadline = time.monotonic() + 35
            while not sync_ready.exists():
                assert time.monotonic() < deadline, submit.show("request-1")
                time.sleep(0.02)
            active = submit.show("request-1")
            identity = session_registry.ProcessIdentity(**active["receipt"]["owner"])
            copy = pathlib.Path(active["run"]["runtime_root"])
            assert identity.exists() and copy.is_dir()
            sync_release.touch()
        value = _wait_receipt("request-1")
        if remote:
            assert value["run"]["status"] == "failed", value
            assert value["run"]["failure"] == "未完了の要求がある"
            assert value["run"]["recovery_committed"]
            assert git_repository.git_output(notes, "rev-parse", "HEAD") == git_repository.git_output(
                upstream, "rev-parse", "HEAD"
            )
            assert copy is not None and copy.is_dir()
        else:
            assert value["run"]["status"] == "completed", value
            assert not value["run"].get("recovery_committed")
        assert {item["request_id"]: item for item in value["run"]["requests"]} == {
            item["request_id"]: item for item in requests
        }
        dispositions = value["run"]["result"]["results"]
        primary_status = "incomplete" if remote else "reused"
        assert {item["request_id"]: item["status"] for item in dispositions} == {
            item["request_id"]: primary_status if index == 0 else "unnecessary" for index, item in enumerate(requests)
        }
        observed = [submit.show(item["request_id"]) for item in requests]
        assert {item["run"]["run_id"] for item in observed} == {value["run"]["run_id"]}
        assert "report_files" not in value
        texts = {path.name: path.read_text(encoding="utf-8") for path in layout.iter_entry_paths(notes)}
        assert not [name for name, text in texts.items() if "run_skill_report" in text]
        (confirmation,) = next(item["files"] for item in dispositions if item["status"] == primary_status)
        assert "scope: agent-toolkit:wi-submit" in texts[confirmation]
        recoveries = [name for name, text in texts.items() if f"wi-submit-recovery@{value['run']['run_id']}" in text]
        assert len(recoveries) == (1 if remote else 0)
        entries = list(layout.iter_entry_paths(notes))
        assert len(entries) == len(texts)
        resend = tmp_path / "resend.json"
        resend.write_text(json.dumps(payload), encoding="utf-8")
        code, output, error = _call(["--request-file", str(resend)], capsys)
        assert code == 0, error
        replayed = json.loads(output) if batched else [json.loads(output)]
        assert [item["ticket"] for item in replayed] == [item["ticket"] for item in receipts]
        assert {item["run"]["run_id"] for item in replayed} == {value["run"]["run_id"]}
        assert len(list(layout.iter_entry_paths(notes))) == len(entries)
        changed = dict(_REQUEST, requirements=["異なる要求"])
        resend.write_text(json.dumps(changed), encoding="utf-8")
        assert _call(["--request-file", str(resend)], capsys)[0] == 1
        invalid = dict(receipts[0]["ticket"], target_repo="github.com/example/other")
        with pytest.raises(ValueError, match="一致"):
            submit.validate_ticket(invalid)
    finally:
        sync_release.touch()
        if value is None:
            receipt = submit.show("request-1")
            identity = session_registry.ProcessIdentity(**receipt["receipt"]["owner"])
            assert recorded_process.stop_recorded_executor(identity) is None


@pytest.mark.parametrize("change", ["empty", "duplicate", "target", "invalid"])
def test_public_batch_rejects_all_invalid_input_before_saving(tmp_path, capsys, change):
    requests = [_REQUEST, dict(_REQUEST, request_id="request-2")]
    if change == "empty":
        requests = []
    elif change == "duplicate":
        requests[1] = dict(_REQUEST)
    elif change == "target":
        requests[1]["target_repo"] = "github.com/example/other"
    else:
        requests[1]["request_id"] = "../invalid"
    path = tmp_path / "batch.json"
    path.write_text(json.dumps(requests), encoding="utf-8")
    assert _call(["--request-file", str(path)], capsys)[0] == 1
    assert not list((state_paths.state_dir() / "wi-submit/requests").glob("*.json"))


@pytest.mark.usefixtures("notes")
def test_public_batch_handoff_failure_preserves_every_request(tmp_path, monkeypatch, capsys):
    _defer(monkeypatch)
    requests = [_REQUEST, dict(_REQUEST, request_id="request-2")]
    path = tmp_path / "batch.json"
    path.write_text(json.dumps(requests), encoding="utf-8")
    assert _call(["--request-file", str(path)], capsys)[0] == 1
    observed = [submit.show(item["request_id"]) for item in requests]
    assert len({item["run"]["run_id"] for item in observed}) == 1
    assert all(item["ticket"] is None and item["run"]["status"] == "failed" for item in observed)
    assert {item["request_id"] for item in observed[0]["run"]["requests"]} == {"request-1", "request-2"}
    assert _call(["--request-file", str(path)], capsys)[0] == 1
    assert submit.show("request-1")["run"]["run_id"] == observed[0]["run"]["run_id"]


@pytest.mark.usefixtures("notes")
def test_orphan_stop_failure_keeps_protection_and_guides_operator(monkeypatch, caplog):
    _defer(monkeypatch)
    with pytest.raises(OSError):
        submit.accept(submit.Request.model_validate(_REQUEST))
    value = submit.show("request-1")
    run_id = value["run"]["run_id"]
    owner = session_registry.ProcessIdentity.of(os.getpid())
    assert owner is not None
    path = pathlib.Path(value["state_file"]).parents[1] / "runs" / run_id / "run.json"
    run = value["run"]
    run.update(status="running", owner=None, executor={"pid": owner.pid, "create_time": owner.create_time})
    path.write_text(json.dumps(run), encoding="utf-8")

    def refuse_stop(_identity, **_kwargs):
        return "fixture: 停止未確認"

    def reject_finalization(*_args, **_kwargs):
        pytest.fail("停止未確認の実行を最終化しない")

    def launch(target, **_kwargs):
        assert submit.worker(target) == 0

    monkeypatch.setattr(submit.recorded_process, "stop_recorded_executor", refuse_stop)
    monkeypatch.setattr(submit, "_finalize", reject_finalization)
    monkeypatch.setattr(submit, "_launch_worker", launch)
    with caplog.at_level(logging.ERROR, logger=submit.__name__):
        submit.reobserve()
    assert "atk wi submit --show request-1" in caplog.text
    assert run_id in caplog.text and "PID・作成時刻" in caplog.text and "再投入しない" in caplog.text
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == "running"


def _defer(monkeypatch):
    def deferred(*_args, **_kwargs):
        raise OSError("起動機能が停止している")

    monkeypatch.setattr(submit, "_launch_worker", deferred)


@pytest.mark.cpu_limit(
    1.5, reason="モデル起動を代用し、実Gitの保存後失敗から同じ再開AWI1件だけへ回復する。所有CPU最大0.516秒。"
)
def test_spawn_failure_is_durable_and_recovery_sync_recovers_without_model(notes, tmp_path, monkeypatch, capsys):
    _defer(monkeypatch)
    request = tmp_path / "request.json"
    request.write_text(json.dumps(_REQUEST), encoding="utf-8")
    assert _call(["--request-file", str(request)], capsys)[0] == 1
    value = submit.show("request-1")
    assert value["ticket"] is None
    assert value["run"]["status"] == "failed"
    original_run = value["run"]["run_id"]
    assert _call(["--request-file", str(request)], capsys)[0] == 1
    assert submit.show("request-1")["run"]["run_id"] == original_run
    target = hashlib.sha256(_REQUEST["target_repo"].encode()).hexdigest()
    original = submit.submit_recovery.add.add_entries

    def fail_after_save(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError("同期応答を失った")

    with monkeypatch.context() as scoped:
        scoped.setattr(submit.submit_recovery.add, "add_entries", fail_after_save)
        assert submit.worker(target) == 0
    assert not submit.show("request-1")["run"]["recovery_committed"]
    assert len(list(layout.iter_entry_paths(notes))) == 1
    assert submit.worker(target) == 0
    assert submit.show("request-1")["run"]["recovery_committed"]
    recoveries = [p for p in layout.iter_entry_paths(notes) if "type: awi" in p.read_text(encoding="utf-8")]
    assert len(recoveries) == 1
    assert layout.entry_state_of(recoveries[0]) == "inbox"
    body = recoveries[0].read_text(encoding="utf-8")
    assert "atk wi submit --show request-1" in body
    assert "atk wi submit --resume request-1" in body
    assert original_run in body
    assert len(list(layout.iter_entry_paths(notes))) == 1


@pytest.mark.cpu_limit(
    1.5,
    reason=("実Gitの時間切れ後に、同じ再開AWI1件の保存だけを再開する。同じ実Git保存群の所有CPU最大0.672秒を基準にする。"),
)
def test_recovery_git_timeout_is_kept_and_resumes_same_recovery(notes, monkeypatch):
    _defer(monkeypatch)
    with pytest.raises(OSError):
        submit.accept(submit.Request.model_validate(_REQUEST))
    run_id = submit.show("request-1")["run"]["run_id"]
    target = hashlib.sha256(_REQUEST["target_repo"].encode()).hexdigest()

    def expired(command, *_args, **_kwargs):
        raise subprocess.TimeoutExpired(["git", *command], 0.1)

    with monkeypatch.context() as scoped:
        scoped.setattr(submit.git_command, "run", expired)
        assert submit.worker(target) == 0
    before = submit.show("request-1")["run"]
    assert not before["recovery_committed"]
    assert "timed out" in before["recovery_error"]
    assert submit.worker(target) == 0
    after = submit.show("request-1")["run"]
    assert after["run_id"] == run_id
    assert after["recovery_committed"]
    assert len(list(layout.iter_entry_paths(notes))) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"request_id": "../escape"},
        {"target_repo": "https://github.com/example/product.git"},
        {"requirements": []},
        {"evidence": [" "]},
        {"origin": {"kind": "agent", "text": ""}},
    ],
)
@pytest.mark.usefixtures("notes")
def test_invalid_request_has_no_acceptance(tmp_path, capsys, change):
    path = tmp_path / "invalid.json"
    path.write_text(json.dumps(dict(_REQUEST, **change)), encoding="utf-8")
    assert _call(["--request-file", str(path)], capsys)[0] == 1
    assert not list((state_paths.state_dir() / "wi-submit" / "requests").glob("*.json"))
