from __future__ import annotations

import json
import pathlib
import sys
import uuid

import pytest

from agent_toolkit._atk import claude_eval_launch, run_skill_batch
from agent_toolkit._common import session_review

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="評価起動の保存先の照合はLinux専用")

_AGENT_TOOLKIT_ROOT = pathlib.Path(__file__).resolve().parents[2]
_FAKE_CLAUDE = """
import json, os, pathlib, sys
from agent_toolkit._common import host_homes, session_review
session_id = sys.argv[1]
transcript = host_homes.claude_config_dir() / "projects" / "eval" / f"{session_id}.jsonl"
transcript.parent.mkdir(parents=True, exist_ok=True)
line = json.dumps({"type": "user", "message": {"content": sys.argv[2]}}, ensure_ascii=False)
transcript.write_text(line + "\\n", encoding="utf-8")
session_review.record(
    {"session_id": session_id, "hook_event_name": "SessionStart", "transcript_path": str(transcript), "cwd": os.getcwd()},
    host="claude",
)
pathlib.Path("child-env.json").write_text(json.dumps(dict(os.environ)), encoding="utf-8")
"""


@pytest.fixture(name="normal")
def _normal(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    home = tmp_path / "normal-home"
    home.mkdir()
    for key in ("CLAUDE_CONFIG_DIR", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PYTHONPATH", str(_AGENT_TOOLKIT_ROOT))
    monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    return home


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


def test_normal_home_without_state_is_refused(normal: pathlib.Path, area: pathlib.Path, monkeypatch) -> None:
    session_id = uuid.uuid4().hex

    assert _launch(area, session_id=session_id) == claude_eval_launch.EXIT_REFUSED

    assert not (area / "work" / "child-env.json").exists()
    [record] = _evidence(area)
    assert record["decision"] == "refused"
    assert any("session-review pending" in problem for problem in record["problems"])
    assert session_id not in _pending_ids(monkeypatch, normal)


def test_state_only_split_with_normal_claude_settings_is_refused(normal: pathlib.Path, area: pathlib.Path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(area / "state"))
    session_id = uuid.uuid4().hex

    assert _launch(area, session_id=session_id) == claude_eval_launch.EXIT_REFUSED

    assert not (area / "work" / "child-env.json").exists()
    [record] = _evidence(area)
    outside = {row["name"] for row in record["checks"] if not row["inside"]}
    assert {"HOME", "~/.claude.json", "CLAUDE_CONFIG_DIR"} <= outside
    assert "session-review pending" not in outside
    assert session_id not in _pending_ids(monkeypatch, normal) | _pending_ids(monkeypatch, normal, area / "state")


def test_isolate_rechecks_and_keeps_evaluation_out_of_normal_queue(
    normal: pathlib.Path, area: pathlib.Path, monkeypatch
) -> None:
    session_id = uuid.uuid4().hex
    control_id = uuid.uuid4().hex

    assert _launch(area, "--isolate", session_id=session_id) == 0

    launched, finished = _evidence(area)
    assert launched["decision"] == "launched" and launched["problems"] == []
    assert launched["before_isolation"]["problems"]
    assert all(row["inside"] for row in launched["checks"])
    assert finished == {**finished, "decision": "finished", "returncode": 0}
    child = json.loads((area / "work" / "child-env.json").read_text(encoding="utf-8"))
    home = area.resolve() / "home"
    assert child["HOME"] == str(home) and child["CLAUDE_CONFIG_DIR"] == str(home / ".claude")
    assert "AGENT_TOOLKIT_DELEGATED_SESSION" not in child
    transcript = home / ".claude" / "projects" / "eval" / f"{session_id}.jsonl"
    assert "評価入力" in transcript.read_text(encoding="utf-8")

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
    assert control_id in {target["session_id"] for target in run_skill_batch._targets(manual=True, attempted=set())}  # pylint: disable=protected-access

    evaluation_state = home / ".local" / "state"
    assert _pending_ids(monkeypatch, home, evaluation_state) == {session_id}
    assert session_id in {target["session_id"] for target in run_skill_batch._targets(manual=True, attempted=set())}  # pylint: disable=protected-access


def _control_transcript(home: pathlib.Path, session_id: str) -> pathlib.Path:
    path = home / ".claude" / "projects" / "control" / f"{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n", encoding="utf-8")
    return path


def test_settings_env_redirecting_state_outside_is_refused(normal: pathlib.Path, area: pathlib.Path) -> None:
    settings = json.dumps({"env": {"XDG_STATE_HOME": str(normal / ".local" / "state")}})

    assert _launch(area, "--isolate", session_id="x", extra=("--settings", settings)) == claude_eval_launch.EXIT_REFUSED

    [record] = _evidence(area)
    assert any(problem.startswith("--settingsのenv: session-review pending") for problem in record["problems"])
    assert not (area / "work" / "child-env.json").exists()


def test_symlink_and_plugin_dir_outside_are_refused(normal: pathlib.Path, area: pathlib.Path) -> None:
    (area / "home").mkdir()
    (area / "home" / ".claude.json").symlink_to(normal / ".claude.json")

    code = _launch(area, "--isolate", session_id="x", extra=("--plugin-dir", str(normal / "plugin")))

    assert code == claude_eval_launch.EXIT_REFUSED
    outside = {row["name"] for row in _evidence(area)[0]["checks"] if not row["inside"]}
    assert "~/.claude.json" in outside
    assert f"--plugin-dir {normal / 'plugin'}" in outside


def test_unreadable_settings_is_refused(normal: pathlib.Path, area: pathlib.Path) -> None:
    del normal
    (area / "work" / ".claude").mkdir()
    (area / "work" / ".claude" / "settings.json").write_text("{", encoding="utf-8")

    assert _launch(area, "--isolate", session_id="x") == claude_eval_launch.EXIT_REFUSED
    assert any("JSONとして読めず" in problem for problem in _evidence(area)[0]["problems"])
