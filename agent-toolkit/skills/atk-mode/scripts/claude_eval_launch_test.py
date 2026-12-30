from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import sys
import uuid

import claude_eval_launch
import pytest
from agent_toolkit._agents_server import direct_launch_quota
from agent_toolkit._atk import run_skill_batch_targets
from agent_toolkit._common import session_review, subject_run, subject_sandbox

pytestmark = [
    pytest.mark.skipif(sys.platform != "linux", reason="評価起動の保存先の照合はLinux専用"),
    pytest.mark.usefixtures("own_process_tree"),
]

_SYNTHETIC_SECRET = "sk-ant-synthetic-" + uuid.uuid4().hex
_AGENT_TOOLKIT_ROOT = pathlib.Path(__file__).resolve().parents[3]
_FAKE_CLAUDE = """
import json, os, pathlib, re, sys
from agent_toolkit._common import host_homes, session_review
session_id = sys.argv[1]
project = re.sub(r"[^A-Za-z0-9]", "-", os.getcwd())
transcript = host_homes.claude_config_dir() / "projects" / project / f"{session_id}.jsonl"
transcript.parent.mkdir(parents=True, exist_ok=True)
lines = [
    {"type": "user", "sessionId": session_id, "message": {"role": "user", "content": sys.argv[2]}},
    {"type": "assistant", "sessionId": session_id, "message": {"role": "assistant", "content": "合成応答: " + sys.argv[2]}},
]
transcript.write_text("".join(json.dumps(line, ensure_ascii=False) + "\\n" for line in lines), encoding="utf-8")
session_review.record(
    {"session_id": session_id, "hook_event_name": "SessionStart", "transcript_path": str(transcript), "cwd": os.getcwd()},
    host="claude",
)
observed = {key: os.environ.get(key) for key in ("HOME", "CLAUDE_CONFIG_DIR")}
assert "AGENT_TOOLKIT_RUNNER_AGENT" not in os.environ
observed["delegated"] = "AGENT_TOOLKIT_DELEGATED_SESSION" in os.environ
observed.update({key: os.environ[key] for key in ("CLAUDE_CODE_SAFE_MODE", "CLAUDE_CODE_SIMPLE") if key in os.environ})
pathlib.Path("child-env.json").write_text(json.dumps(observed), encoding="utf-8")
"""


@pytest.fixture(name="normal")
def _normal(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    home = tmp_path / "normal-home"
    home.mkdir()
    for key in ("CLAUDE_CONFIG_DIR", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PYTHONPATH", str(_AGENT_TOOLKIT_ROOT))
    monkeypatch.setenv("AGENT_TOOLKIT_RUNNER_AGENT", "a2-parent")
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", _SYNTHETIC_SECRET)
    return home


@pytest.fixture(autouse=True)
def _quota_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(direct_launch_quota, "blocked_reason", lambda engine, model_type="delegate": None)


@pytest.fixture(name="area")
def _area(tmp_path: pathlib.Path) -> pathlib.Path:
    area = tmp_path / "eval"
    (area / "work").mkdir(parents=True)
    return area


def _launch(area: pathlib.Path, *options: str, session_id: str, extra: tuple[str, ...] = ()) -> int:
    fake = area.parent / "fake_claude.py"
    fake.write_text(_FAKE_CLAUDE, encoding="utf-8")
    return claude_eval_launch.main(
        [
            "--area",
            str(area),
            "--cwd",
            str(area / "work"),
            *options,
            "--",
            sys.executable,
            str(fake),
            session_id,
            "評価入力",
            *extra,
        ]
    )


def _evidence(area: pathlib.Path) -> list[dict]:
    return [json.loads(line) for line in (area / claude_eval_launch.EVIDENCE_NAME).read_text(encoding="utf-8").splitlines()]


def _pending_ids(monkeypatch: pytest.MonkeyPatch, home: pathlib.Path, state: pathlib.Path | None = None) -> set[str]:
    monkeypatch.setenv("HOME", str(home))
    if state is None:
        monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    else:
        monkeypatch.setenv("XDG_STATE_HOME", str(state))
    return {target["session_id"] for target in session_review.pending()}


def _launched_home(area: pathlib.Path) -> pathlib.Path:
    launched = [record for record in _evidence(area) if record["decision"] == "launched"][-1]
    return pathlib.Path(next(row["resolved"] for row in launched["checks"] if row["name"] == "HOME"))


def _child(area: pathlib.Path) -> dict:
    return json.loads((area / "work" / "child-env.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("state_only", [False, True])
def test_normal_or_state_only_input_runs_in_a_new_home(
    normal: pathlib.Path, area: pathlib.Path, monkeypatch, state_only: bool
) -> None:
    if state_only:
        monkeypatch.setenv("XDG_STATE_HOME", str(area / "state"))
    session_id = uuid.uuid4().hex

    assert _launch(area, session_id=session_id) == 0

    home = _launched_home(area)
    assert home.parent == area.resolve() and home.name.startswith("home-")
    assert _child(area)["HOME"] == str(home)
    assert not (normal / ".claude").exists()
    assert session_id not in _pending_ids(monkeypatch, normal) | _pending_ids(monkeypatch, normal, area / "state")
    assert _pending_ids(monkeypatch, home, home / ".local" / "state") == {session_id}


def test_evaluation_is_kept_out_of_normal_queue(normal: pathlib.Path, area: pathlib.Path, monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SAFE_MODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SIMPLE", "1")
    session_id = uuid.uuid4().hex
    control_id = uuid.uuid4().hex

    assert _launch(area, session_id=session_id) == 0

    launched, finished = _evidence(area)
    assert launched["decision"] == "launched" and launched["problems"] == []
    assert all(row["inside"] for row in launched["checks"])
    assert finished == {**finished, "decision": "finished", "returncode": 0}
    home = _launched_home(area)
    assert _child(area) == {"HOME": str(home), "CLAUDE_CONFIG_DIR": str(home / ".claude"), "delegated": False}
    [transcript] = (home / ".claude" / "projects").rglob(f"{session_id}.jsonl")
    entries = [json.loads(line) for line in transcript.read_text(encoding="utf-8").splitlines()]
    assert [(entry["type"], entry["sessionId"], entry["message"]["content"]) for entry in entries] == [
        ("user", session_id, "評価入力"),
        ("assistant", session_id, "合成応答: 評価入力"),
    ]
    assert not any(_SYNTHETIC_SECRET in path.read_text(encoding="utf-8") for path in area.rglob("*") if path.is_file())

    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION")
    session_review.record(
        {
            "session_id": control_id,
            "hook_event_name": "SessionStart",
            "transcript_path": str(_control_transcript(normal, control_id)),
            "cwd": str(normal),
        },
        host="claude",
    )
    assert _pending_ids(monkeypatch, normal) == {control_id}
    candidates = {target["session_id"] for target in run_skill_batch_targets.eligible_targets(manual=True, attempted=set())}
    assert control_id in candidates and session_id not in candidates

    assert _pending_ids(monkeypatch, home, home / ".local" / "state") == {session_id}
    assert session_id in {
        target["session_id"] for target in run_skill_batch_targets.eligible_targets(manual=True, attempted=set())
    }


def _control_transcript(home: pathlib.Path, session_id: str) -> pathlib.Path:
    path = home / ".claude" / "projects" / "control" / f"{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n", encoding="utf-8")
    return path


def test_prepared_home_with_history_linked_outside_is_not_used(normal: pathlib.Path, area: pathlib.Path, monkeypatch) -> None:
    session_id = uuid.uuid4().hex
    prepared = area / "home"
    outside = normal / "outside-history"
    outside.mkdir()
    sibling = area / "sibling"
    sibling.mkdir()
    (sibling / f"{session_id}.jsonl").symlink_to(outside / f"{session_id}.jsonl")
    projects = prepared / ".claude" / "projects"
    projects.mkdir(parents=True)
    (projects / re.sub(r"[^A-Za-z0-9]", "-", str((area / "work").resolve()))).symlink_to(sibling, target_is_directory=True)
    monkeypatch.setenv("HOME", str(prepared))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(prepared / ".claude"))

    assert _launch(area, session_id=session_id) == 0

    assert _launched_home(area) != prepared.resolve()
    assert list(outside.iterdir()) == []
    assert not (sibling / f"{session_id}.jsonl").exists()


def test_settings_env_overriding_a_location_is_refused(normal: pathlib.Path, area: pathlib.Path, capsys) -> None:
    settings = json.dumps({"env": {"XDG_STATE_HOME": str(area / "other-state")}})

    assert _launch(area, session_id="x", extra=("--settings", settings)) == claude_eval_launch.EXIT_REFUSED

    [record] = _evidence(area)
    assert any("XDG_STATE_HOME" in problem and "上書き" in problem for problem in record["problems"])
    assert not (area / "work" / "child-env.json").exists()
    assert not (area / "other-state").exists() and not (normal / ".local").exists()
    assert "同じ起動口で再照合する" in capsys.readouterr().err


def test_plugin_dir_outside_is_refused(normal: pathlib.Path, area: pathlib.Path) -> None:
    code = _launch(area, session_id="x", extra=("--plugin-dir", str(normal / "plugin")))

    assert code == claude_eval_launch.EXIT_REFUSED
    outside = {row["name"] for row in _evidence(area)[0]["checks"] if not row["inside"]}
    assert outside == {f"--plugin-dir {normal / 'plugin'}"}


def test_unreadable_settings_is_refused(normal: pathlib.Path, area: pathlib.Path) -> None:
    del normal
    (area / "work" / ".claude").mkdir()
    (area / "work" / ".claude" / "settings.json").write_text("{", encoding="utf-8")

    assert _launch(area, session_id="x") == claude_eval_launch.EXIT_REFUSED
    assert any("JSONとして読めず" in problem for problem in _evidence(area)[0]["problems"])


def test_each_launch_uses_a_new_home(normal: pathlib.Path, area: pathlib.Path) -> None:
    del normal
    assert _launch(area, session_id="a") == 0
    assert _launch(area, session_id="b") == 0

    homes = [row["resolved"] for record in _evidence(area) for row in record.get("checks", []) if row["name"] == "HOME"]
    assert len(homes) == 2 and homes[0] != homes[1]


def test_inline_settings_value_is_not_recorded(normal: pathlib.Path, area: pathlib.Path, capsys) -> None:
    del normal
    secret = "sk-ant-inline-" + uuid.uuid4().hex
    settings = json.dumps({"env": {"ANTHROPIC_API_KEY": secret}})
    refused_area = area / "refused"
    (refused_area / "work").mkdir(parents=True)
    redirect = json.dumps({"env": {"ANTHROPIC_API_KEY": secret, "XDG_STATE_HOME": "/"}})

    assert _launch(area, session_id="ok", extra=("--settings", settings)) == 0
    assert _launch(refused_area, session_id="ng", extra=(f"--settings={redirect}",)) == claude_eval_launch.EXIT_REFUSED

    records = [*_evidence(area), *_evidence(refused_area)]
    assert [record["decision"] for record in records] == ["launched", "finished", "refused"]
    assert all(secret not in json.dumps(record, ensure_ascii=False) for record in records)
    assert records[0]["argv"][-1] == records[1]["argv"][-1] == "<--settingsのインラインJSON。値は記録しない>"
    assert records[1]["returncode"] == 0
    assert secret not in capsys.readouterr().err


def test_launch_installs_write_guard_for_the_work_directory(normal: pathlib.Path, area: pathlib.Path) -> None:
    del normal
    assert _launch(area, session_id="guard") == 0

    settings = json.loads((_launched_home(area) / ".claude" / "settings.json").read_text(encoding="utf-8"))
    [entry] = settings["hooks"]["PreToolUse"]
    for tool in (
        "Edit",
        "Write",
        "MultiEdit",
        "NotebookEdit",
        "Bash",
        "Agent",
        "mcp__plugin_agent-toolkit_agents_server__start",
    ):
        assert re.search(entry["matcher"], tool), tool
    command = entry["hooks"][0]["command"]
    assert "agent_toolkit._common.subject_write_guard" in command
    assert f"--root {(area / 'work').resolve()}" in command


@pytest.mark.parametrize(
    "extra",
    [
        ("--bare",),
        ("--safe-mode",),
        ("--setting-sources", "project"),
        ("--setting-sources=",),
        ("--setting-sources=user", "--setting-sources=local"),
        ("--settings", json.dumps({"disableAllHooks": True})),
        ("--settings", json.dumps({"env": {"CLAUDE_CODE_SIMPLE": "1"}})),
    ],
)
def test_launch_disabling_hooks_is_refused(normal: pathlib.Path, area: pathlib.Path, extra: tuple[str, ...]) -> None:
    del normal
    assert _launch(area, session_id="x", extra=extra) == claude_eval_launch.EXIT_REFUSED
    [record] = _evidence(area)
    assert any("フック" in problem for problem in record["problems"])
    assert not (area / "work" / "child-env.json").exists()


def test_work_directory_must_be_below_area(normal: pathlib.Path, area: pathlib.Path) -> None:
    del normal
    args = ["--area", str(area), "--cwd", str(area / "work" / ".."), "--", sys.executable, "-V"]
    assert claude_eval_launch.main(args) == claude_eval_launch.EXIT_REFUSED
    assert [record["decision"] for record in _evidence(area)] == ["refused"]
    assert _launch(area, session_id="nested", extra=("--setting-sources", "project,user")) == 0


def test_quota_guard_refuses_launch(normal: pathlib.Path, area: pathlib.Path, monkeypatch, capsys) -> None:
    del normal
    monkeypatch.setattr(
        direct_launch_quota,
        "blocked_reason",
        lambda engine, model_type="delegate": "Claudeの週の利用枠の保護により（合成）\n次の操作: 待つ",
    )
    assert _launch(area, session_id="x") == claude_eval_launch.EXIT_REFUSED
    assert not (area / "work" / "child-env.json").exists()
    assert _evidence(area)[-1]["decision"] == "refused"
    err = capsys.readouterr().err
    assert "利用枠の保護" in err and "次の操作:" in err


def test_unconfirmed_sandbox_refuses_launch(normal: pathlib.Path, area: pathlib.Path, monkeypatch, capsys) -> None:
    del normal

    def unconfirmed(*_args: object) -> None:
        raise subject_sandbox.SandboxError("書き込めるマウントが残る")

    monkeypatch.setattr(subject_sandbox, "open_sandbox", unconfirmed)
    assert _launch(area, session_id="x") == claude_eval_launch.EXIT_REFUSED
    assert not (area / "work" / "child-env.json").exists()
    assert _evidence(area)[-1]["decision"] == "refused"
    assert "書き込めるマウントが残る" in capsys.readouterr().err


@pytest.mark.parametrize("mode", ["ok", "no_login", "interrupted", "failed"])
def test_login_batch(normal: pathlib.Path, area: pathlib.Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    calls = []

    def run(command, *, cwd, env, stdout, check):
        home = pathlib.Path(env["HOME"])
        assert home.parent == area and home != normal
        assert "ANTHROPIC_API_KEY" not in env
        calls.append(command[-1])
        marker = home / "session"
        if command[-1] == "login":
            if mode != "no_login":
                marker.write_text(_SYNTHETIC_SECRET, encoding="utf-8")
        elif command[-1] == "status":
            assert stdout == subprocess.DEVNULL
            if not marker.exists():
                return subprocess.CompletedProcess(command, 1)
        else:
            assert marker.read_text(encoding="utf-8") == _SYNTHETIC_SECRET
            if mode == "interrupted":
                raise KeyboardInterrupt
            if mode == "failed":
                return subprocess.CompletedProcess(command, 2)
        return subprocess.CompletedProcess(command, 0)

    def run_trial(command, _projects, *, cwd, env):
        return subject_run.Outcome(run(command, cwd=cwd, env=env, stdout=None, check=False).returncode)

    monkeypatch.setattr(claude_eval_launch.subprocess, "run", run)
    monkeypatch.setattr(subject_run, "run", run_trial)
    args = [
        "--area",
        str(area),
        "--cwd",
        str(area / "work"),
        "--login",
        "--",
        "claude",
        "-p",
        "A",
        "--next-trial",
        "claude",
        "-p",
        "B",
    ]
    if mode == "interrupted":
        with pytest.raises(KeyboardInterrupt):
            claude_eval_launch.main(args)
    else:
        assert claude_eval_launch.main(args) == {"ok": 0, "no_login": 1, "failed": 2}[mode]
    assert calls == ["login", "status"] + ([] if mode == "no_login" else ["A", "B"] if mode == "ok" else ["A"])
    assert not list(area.glob("home-*"))
    assert _SYNTHETIC_SECRET not in str(_evidence(area))


@pytest.mark.parametrize("stage", ["login", "trial"])
def test_login_home_removed_on_sigterm(normal: pathlib.Path, area: pathlib.Path, stage: str) -> None:
    del normal
    claude = area / "claude"
    claude.write_text(
        f"""#!{sys.executable}
import os, pathlib, signal, sys
marker = pathlib.Path.home() / "session"
if sys.argv[-1] == "login":
    marker.write_text("synthetic", encoding="utf-8")
if sys.argv[-1] == {stage!r}:
    assert marker.is_file()
    os.kill(os.getppid(), signal.SIGTERM)
""",
        encoding="utf-8",
    )
    claude.chmod(0o755)
    args = ["--area", str(area), "--cwd", str(area / "work"), "--login", "--", str(claude), "-p", "trial"]
    result = subprocess.run([sys.executable, claude_eval_launch.__file__, *args], check=False)

    assert _launched_home(area).parent == area
    assert not list(area.glob("home-*"))
    assert result.returncode == 143


_LINGERING_CLAUDE = """#!{python}
import json, os, pathlib, sys, time
prompt = sys.argv[-1]
transcript = pathlib.Path(os.environ["CLAUDE_CONFIG_DIR"], "projects", "work", prompt + ".jsonl")
transcript.parent.mkdir(parents=True, exist_ok=True)
reply = {{"type": "assistant", "message": {{"stop_reason": "end_turn"}}}}
print("返答 " + prompt, flush=True)
transcript.write_text(json.dumps(reply) + "\\n", encoding="utf-8")
time.sleep(600)
"""


def test_trial_left_with_background_work_ends_and_the_next_one_runs(
    normal: pathlib.Path, area: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    del normal
    monkeypatch.setattr(subject_run, "LINGER_SECONDS", 0.1)
    claude = area / "claude"
    claude.write_text(_LINGERING_CLAUDE.format(python=sys.executable), encoding="utf-8")
    claude.chmod(0o755)
    environ = claude_eval_launch.isolated_environment({**os.environ}, area)

    for prompt in ("A", "B"):
        assert claude_eval_launch._run([str(claude), "-p", prompt], area, area / "work", environ) == 0

    assert capfd.readouterr().out == "返答 A\n返答 B\n"
    finished = [record for record in _evidence(area) if record["decision"] == "finished"]
    assert [(record["returncode"], record["background_stopped"]) for record in finished] == [(0, True), (0, True)]


@pytest.mark.parametrize("options", [(), ("-p", "--input-format=stream-json")])
def test_launch_waiting_for_more_input_is_not_watched(
    normal: pathlib.Path, area: pathlib.Path, monkeypatch: pytest.MonkeyPatch, options: tuple[str, ...]
) -> None:
    del normal

    def watched(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("返答の後に止める起動を選んだ")

    monkeypatch.setattr(subject_run, "run", watched)
    assert _launch(area, session_id="x", extra=options) == 0
