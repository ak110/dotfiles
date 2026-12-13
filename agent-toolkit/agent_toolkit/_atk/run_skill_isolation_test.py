# pylint: disable=protected-access,useless-import-alias

import os
import pathlib
import sys

import pytest

from agent_toolkit._atk import run_skill_isolation, run_skill_state
from agent_toolkit._testing import git_repository, limit_policies
from agent_toolkit._testing.run_skill_support import _engine_env as _engine_env
from agent_toolkit._testing.run_skill_support import _Env, _log_files, _records, _run, set_orchestrate_environment

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="明示隔離はLinuxのClaude起動が対象")


@pytest.fixture(autouse=True)
def _synthetic_login_home(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_skill_isolation, "_login_home", lambda: tmp_path.parent / "ordinary-home")


_FAKE_CLAUDE = r"""#!{python}
import json
import os
import pathlib
import sys

from agent_toolkit import atk
from agent_toolkit._agents_server import service_transport
from agent_toolkit._atk import run_skill_state
from agent_toolkit._common import runtime_environment
from agent_toolkit._hooks import run_skill_report_gate

if "availability-probe" in sys.argv[-1]:
    print(json.dumps({{"type": "result", "is_error": False}}))
    sys.exit(0)
if os.environ.get("INTERRUPT_OBSERVATION"):
    sys.exit(9)
run_id = os.environ["AGENT_TOOLKIT_RUN_SKILL_ID"]
record = run_skill_state.load(run_id)
notes = pathlib.Path(os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"])
assert record.isolated_private_notes == notes and record.work_dir == pathlib.Path.cwd()
namespace = service_transport.namespace(runtime_environment.CallerContext(os.environ, record.work_dir))
assert namespace.is_relative_to(pathlib.Path(os.environ["XDG_STATE_HOME"]))
assert "-isolated-" in namespace.name
body = record.work_dir / "report.md"
body.write_text(
    "---\nrun_skill_report: true\n---\n# 報告: 合成の完了報告\n\n合成の作業結果について、この対応で問題ありませんか？\n",
    encoding="utf-8",
)
fault = os.environ.get("OBSERVATION_FAULT")
if fault == "no-env":
    del os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"]
elif fault == "wrong-queue":
    os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"] = os.environ["NORMAL_NOTES"]
elif fault == "no-run-id":
    del os.environ["AGENT_TOOLKIT_RUN_SKILL_ID"]
elif fault == "no-startup":
    del os.environ["AGENT_TOOLKIT_SESSION_START_INPUT"]
elif fault == "wrong-state":
    os.environ["XDG_STATE_HOME"] = str(record.work_dir / "wrong-state")
elif fault in {{"missing-record", "corrupt-record"}}:
    import time

    # 親が起動した子の情報を保存した後で、記録を壊す。
    deadline = time.monotonic() + 30
    while (executor := run_skill_state.load(run_id).executor) is None or executor.pid != os.getpid():
        if time.monotonic() >= deadline:
            raise TimeoutError("試験用CLIのPIDが実行記録に登録されません")
        time.sleep(0.01)
    path = record.log_path.parent / "runs" / (run_id + ".json")
    if fault == "missing-record":
        path.unlink()
    else:
        path.write_text("{{", encoding="utf-8")
try:
    atk.main([
        "wi", "add", "--type=uwi", "--question-type=post-approval", "--source=run-skill",
        "--target-repo=example.test/owner/repo" if fault else "--target-repo=example.invalid/owner/repo",
        "--scope=sample", "--body-file", str(body),
    ])
except SystemExit as error:
    assert error.code == (1 if fault else 0), error.code
if not fault:
    try:
        atk.main(["wi", "commit"])
    except SystemExit as error:
        assert error.code == 0, error.code
session = {{"session_id": "sample-session", "transcript_path": str(body)}}
decision = run_skill_report_gate.evaluate(json.dumps(session))[0]
assert decision == ("notify_user" if fault else "approve"), decision
print("verified stop:", decision)
"""


def _install_observer(engine_env: _Env) -> None:
    (engine_env.bin_dir / "claude").write_text(_FAKE_CLAUDE.format(python=sys.executable), encoding="utf-8")


def _queue(path: pathlib.Path) -> pathlib.Path:
    remote = git_repository.init_bare_repository(path.with_suffix(".git"))
    git_repository.init_repository(path, origin=str(remote), initial_branch="main", commit_message="initial")
    git_repository.run_git(path, "push", "-u", "origin", "main")
    return path


def _snapshot(repo: pathlib.Path) -> tuple[str, str, str]:
    # 共有設定を読む入口は裏の取得を予約し、取得済みの印のrefだけを足す。  # pyfltr: allow-comment
    # WIの内容と送信は変えないので比べない。  # pyfltr: allow-comment
    refs = git_repository.git_output(repo, "show-ref").splitlines()
    return (
        "\n".join(line for line in refs if " refs/agent-toolkit/wi-sync/" not in line),
        git_repository.git_output(repo, "ls-files", "--stage"),
        git_repository.git_output(repo, "status", "--porcelain"),
    )


@pytest.mark.parametrize(
    "fault",
    [None, "no-env", "wrong-queue", "wrong-state", "no-run-id", "no-startup", "missing-record", "corrupt-record"],
)
def test_observation_report_and_stop_use_only_isolated_queue(
    tmp_path: pathlib.Path,
    engine_env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fault: str | None,
) -> None:
    _install_observer(engine_env)
    ordinary = _queue(pathlib.Path.home() / "private-notes")
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(ordinary))
    monkeypatch.setenv("NORMAL_NOTES", str(ordinary))
    notes = _queue(tmp_path / "observation")
    before = _snapshot(ordinary), _snapshot(notes)
    normal_refs = git_repository.git_output(ordinary.with_suffix(".git"), "show-ref")
    args = ["--target-repo", str(engine_env.repo), "--isolated-private-notes", str(notes), "sample"]

    if fault is None:
        monkeypatch.setenv("INTERRUPT_OBSERVATION", "1")
        assert _run(args, capsys)[0] == 9
        (record_path,) = (engine_env.state / "agent-toolkit/run-skill/runs").glob("*.json")
        run_id = record_path.stem
        assert run_skill_state.load(run_id).isolated_private_notes == notes
        monkeypatch.delenv("INTERRUPT_OBSERVATION")
        assert _run(["--resume", run_id], capsys)[0] == 0
        assert run_skill_state.load(run_id).status == "completed"
        assert _snapshot(notes) != before[1]
        assert "verified stop: approve" in _log_files(engine_env)[0].read_text(encoding="utf-8")
    else:
        monkeypatch.setenv("OBSERVATION_FAULT", fault)
        assert _run(args, capsys)[0] != 0
        assert "verified stop: notify_user" in _log_files(engine_env)[0].read_text(encoding="utf-8")
        assert _snapshot(notes) == before[1]
    assert _snapshot(ordinary) == before[0]
    assert git_repository.git_output(ordinary.with_suffix(".git"), "show-ref") == normal_refs
    assert os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"] == str(ordinary)


@pytest.mark.parametrize("fault", ["same-queue", "host-config", "relative-state", "remote-pushurl", "codex"])
def test_observation_rejects_unisolated_launch_before_probe(
    tmp_path: pathlib.Path, engine_env: _Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fault: str
) -> None:
    ordinary = pathlib.Path(os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"])
    notes = ordinary if fault == "same-queue" else _queue(tmp_path / "observation")
    if fault == "host-config":
        monkeypatch.setenv("CODEX_HOME", str(tmp_path.parent))
    elif fault == "relative-state":
        monkeypatch.setenv("XDG_STATE_HOME", "relative-state")
    elif fault == "remote-pushurl":
        git_repository.run_git(notes, "remote", "set-url", "--push", "origin", "https://example.invalid/owner/notes")
    elif fault == "codex":
        set_orchestrate_environment(monkeypatch, "codex:gpt-5.4/high")
    args = ["--target-repo", str(engine_env.repo), "--isolated-private-notes", str(notes), "sample"]
    assert _run(args, capsys)[0] == 2
    assert not list(engine_env.records.iterdir())


@pytest.mark.parametrize("remove_record", [False, True])
def test_observation_resume_never_recreates_unreadable_record(
    tmp_path: pathlib.Path,
    engine_env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    remove_record: bool,
) -> None:
    notes = _queue(tmp_path / "observation")
    _install_observer(engine_env)
    monkeypatch.setenv("INTERRUPT_OBSERVATION", "1")
    assert _run(["--target-repo", str(engine_env.repo), "--isolated-private-notes", str(notes), "sample"], capsys)[0] == 9
    (record,) = (engine_env.state / "agent-toolkit/run-skill/runs").glob("*.json")
    log_path = _log_files(engine_env)[0]
    before = log_path.read_bytes()
    if remove_record:
        record.unlink()
    else:
        record.write_text("{", encoding="utf-8")
    code, _, err = _run(["--resume", record.stem], capsys)
    assert code == 2
    assert "--resume <RUN_ID>" in err
    assert log_path.read_bytes() == before


def test_observation_keeps_destination_when_claude_switches_connection(
    tmp_path: pathlib.Path, engine_env: _Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = git_repository.init_repository(tmp_path / "observation")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "subscription-test")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_ENV", "ANTHROPIC_API_KEY=payg-test-key\n")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CLAUDE_PAYG_WEEKLY_BUDGET_USD", "unlimited")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_CODEX_PAYG_WEEKLY_BUDGET_USD", "unlimited")
    limit_policies.use(monkeypatch, "claude", wait="always")
    monkeypatch.setenv("FAKE_CONNECTION_LIMIT", "1")
    code, _, error = _run(
        ["--target-repo", str(engine_env.repo), "--isolated-private-notes", str(notes), "sample"],
        capsys,
    )
    assert code == 0, error
    sessions = _records(engine_env, "session")
    assert [session["connection"] for session in sessions] == ["subscription", "payg"]
    (run_id,) = {session["env"]["AGENT_TOOLKIT_RUN_SKILL_ID"] for session in sessions}
    assert run_skill_state.load(run_id).isolated_private_notes == notes
    assert list(notes.glob(f"2026/*/{run_id}.md"))
    assert not list(pathlib.Path(os.environ["AGENT_TOOLKIT_PRIVATE_NOTES"]).glob("2026/*/*.md"))
