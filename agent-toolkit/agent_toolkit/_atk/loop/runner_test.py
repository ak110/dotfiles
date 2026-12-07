"""スーパーバイザーの起動し直しが、スーパーバイザーの上に残るプロセスの段数を増やさない振る舞い。  pyfltr: allow-comment

`os.execv`は偽物で置き換え、渡す引数を確かめる。
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

import pytest

from agent_toolkit._atk.loop import runner
from agent_toolkit._common import plugin_environment


class _Restarted(Exception):
    """偽の`os.execv`が呼ばれたことを示す。  pyfltr: allow-comment"""


@pytest.mark.skipif(os.name == "nt", reason="POSIXの起動し直しの経路")
def test_restart_argv_bypasses_uv(tmp_path: pathlib.Path) -> None:
    argv = runner.restart_argv(tmp_path, ["wi", "process-loop", "run"])

    # uvを経由すると、置き換わったスーパーバイザーのPIDがuvになる。  # pyfltr: allow-comment
    # 新しいスーパーバイザーはその子になる。  # pyfltr: allow-comment
    assert argv[0] == str(plugin_environment.base_python())
    assert not any(pathlib.Path(part).name in ("uv", "atk", "atk-launcher") for part in argv)
    assert argv[1:] == [
        str(tmp_path / "scripts" / "launch.py"),
        "--prepare-if-missing",
        str(tmp_path / "agent_toolkit" / "atk.py"),
        "wi",
        "process-loop",
        "run",
    ]


def test_run_restarts_in_place(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, list[str]]] = []

    class FakeLoop:
        def __init__(self, directory: pathlib.Path) -> None:
            self.directory = directory

        def run(self) -> tuple[int, bool]:
            return 0, True

    def fake_execv(path: str, argv: list[str]) -> None:
        calls.append((path, list(argv)))
        raise _Restarted

    monkeypatch.setattr(runner, "root", lambda: tmp_path)
    monkeypatch.setattr(runner, "_Loop", FakeLoop)
    monkeypatch.setattr(runner.os, "execv", fake_execv)
    monkeypatch.setattr(sys, "argv", ["atk.py", "wi", "process-loop", "run"])
    monkeypatch.delenv(runner.RESTARTED_ENV, raising=False)

    with pytest.raises(_Restarted):
        runner.run()

    expected = runner.restart_argv(runner._ROOT, ["wi", "process-loop", "run"])  # pylint: disable=protected-access
    assert calls == [(expected[0], expected)]
    # 起動し直したスーパーバイザーは、前のプロセスがロックを手放すのを待ってから取る。  # pyfltr: allow-comment
    assert os.environ.pop(runner.RESTARTED_ENV) == "1"


@pytest.mark.skipif(not pathlib.Path("/proc/self/fd").is_dir(), reason="記述子の参照先を/procで読めるOSだけ")
def test_release_inherited_locks(tmp_path: pathlib.Path) -> None:
    with (tmp_path / "env.usage-lock").open("a+b") as lock, (tmp_path / "other").open("a+b") as other:
        os.set_inheritable(lock.fileno(), True)
        os.set_inheritable(other.fileno(), True)

        runner.release_inherited_locks()

        assert not os.get_inheritable(lock.fileno())
        assert os.get_inheritable(other.fileno())


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "expected"),
    [
        (1, "unknown session: x", "", "unresumable"),
        (1, "error.recovery=no_resume_info: x", "", "send_failed"),
        (1, "", "失敗: 管理サービスが起動していないため、send_messageを実行していません。", "send_failed"),
        (1, "", "失敗: send_messageの成否を確定できません: TimeoutError", "send_failed"),
        (1, "追送は未配送です: 接続先が閉じた", "", "send_failed"),
        (4, "", "失敗: 世代を確かめられない", "send_failed"),
        (1, "send_message timed out: x; message was not delivered (waiting for a slot)", "", "send_failed"),
        (1, "send_message timed out: x; delivery is undetermined", "", "send_failed"),
        (1, "同じsessionの再開が別の処理で進行しています: x", "", "send_failed"),
        (0, '{"delivery": "reply_failed"}', "", "reply_failed"),
    ],
)
def test_send_replaces_only_a_missing_conversation_at_once(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, returncode: int, stdout: str, stderr: str, expected: str | None
) -> None:
    """記録の無い会話だけを即時の交代とし、他の失敗は一時的なものを含むので送信の失敗として返す。  pyfltr: allow-comment

    起動枠の待ち・成否の未確定・再開の競合（agents_serverの応答）も含め、交代は続いた時間でスーパーバイザーが決める。
    """
    result = subprocess.CompletedProcess([], returncode, stdout, stderr)
    monkeypatch.setattr(runner.children, "atk", lambda *_args, **_kwargs: result)
    assert runner.AgentsOperations(tmp_path).send("orchestrator", "起こす") == expected


def test_send_reports_a_failed_child_as_a_failed_send(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def atk(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(["atk"], 180)

    monkeypatch.setattr(runner.children, "atk", atk)
    assert runner.AgentsOperations(tmp_path).send("orchestrator", "起こす") == "send_failed"


def test_stop_waits_for_the_kill_longer_than_the_service_does(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """killの子の上限は、管理サービスに待たせる時間より長く、応答を受け取る前に打ち切らない。  pyfltr: allow-comment"""
    calls: list[tuple[list[str], float]] = []

    def atk(args: list[str], *, session_id: str | None, timeout: float) -> subprocess.CompletedProcess[str]:
        del session_id
        calls.append((list(args), timeout))
        return subprocess.CompletedProcess(args, 0, "{}", "")

    monkeypatch.setattr(runner.children, "atk", atk)
    runner.AgentsOperations(tmp_path).stop("orchestrator")
    kill = next((args, timeout) for args, timeout in calls if args[1] == "kill")
    waited = json.loads(kill[0][kill[0].index("--arguments") + 1])["timeout"]
    assert waited > 0 and kill[1] > waited


def test_generation_ignores_tests_and_test_support_but_not_runtime_code(tmp_path: pathlib.Path) -> None:
    """試験補助だけの変更では世代を変えず、実行時に読むコードと手順の変更では変える。  pyfltr: allow-comment"""
    package = tmp_path / "agent_toolkit"
    (package / "_testing").mkdir(parents=True)
    (tmp_path / "skills" / "s").mkdir(parents=True)
    (tmp_path / ".claude-plugin").mkdir()
    (tmp_path / ".claude-plugin" / "plugin.json").write_text('{"version": "1.0.0"}', encoding="utf-8")
    (package / "module.py").write_text("A = 1\n", encoding="utf-8")
    (package / "module_test.py").write_text("B = 1\n", encoding="utf-8")
    (package / "_testing" / "support.py").write_text("C = 1\n", encoding="utf-8")
    (tmp_path / "skills" / "s" / "SKILL.md").write_text("手順\n", encoding="utf-8")
    before = runner.generation(tmp_path)

    (package / "_testing" / "support.py").write_text("C = 2\n", encoding="utf-8")
    (package / "module_test.py").write_text("B = 2\n", encoding="utf-8")
    assert runner.generation(tmp_path) == before

    (package / "module.py").write_text("A = 2\n", encoding="utf-8")
    after_code = runner.generation(tmp_path)
    assert after_code != before
    (tmp_path / "skills" / "s" / "SKILL.md").write_text("手順2\n", encoding="utf-8")
    assert runner.generation(tmp_path) != after_code
