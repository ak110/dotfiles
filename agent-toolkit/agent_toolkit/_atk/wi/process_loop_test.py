from __future__ import annotations

import pathlib
import signal
import sys

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import agents_exit_session
from agent_toolkit._atk.wi import (
    process_loop,
    process_loop_checks,
    process_loop_control,
    process_loop_env,
    process_loop_log,
    process_loop_schedule,
    process_loop_session,
)
from agent_toolkit._common import process_loop_session as coordinator
from agent_toolkit._common import process_tree


def _launch(monkeypatch: pytest.MonkeyPatch, outcomes: list[bool], tmp_path: pathlib.Path) -> list[pathlib.Path]:
    started: list[pathlib.Path] = []
    results = iter(outcomes)
    monkeypatch.setattr(process_loop_control, "read_resume_request", lambda: None)
    monkeypatch.setattr(process_loop_control, "consume_process_loop_abort", lambda: False)
    monkeypatch.setattr(process_loop_session, "resolve_orchestrator_specs", lambda: [("claude", "test", "medium")])
    monkeypatch.setattr(
        process_loop_session,
        "select_available_orchestrator",
        lambda *_args, **_kwargs: ("claude", "test", "medium", None, None),
    )
    monkeypatch.setattr(process_loop_log, "log_path", lambda: tmp_path / "launcher.log")
    monkeypatch.setattr(process_loop.time, "sleep", lambda _: None)
    # 時機の判定の観測は外部の照会を伴うため、起動の流れの試験では区間の開始と背景起動だけを記録する。  # pyfltr: allow-comment
    monkeypatch.setattr(process_loop_schedule, "begin_segment", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(process_loop_checks, "launch_review_batch", lambda _cwd: True)

    def run(_args, cwd, prompt, env, **_kwargs):
        assert "process-loop" in prompt
        assert env.get(process_loop_env.PROCESS_LOOP_SESSION_ENV) == "1"
        started.append(cwd)
        return next(results)

    monkeypatch.setattr(process_loop_session, "run_process_session", run)
    return started


@pytest.mark.parametrize(
    ("arguments", "outcomes", "status"),
    [
        (["--once"], [True], 0),
        (["--once"], [False], 1),
        ([], [False, False, True, False, False, False], 1),
    ],
)
def test_public_launcher_runs_in_cwd_and_retries_consecutive_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, arguments: list[str], outcomes: list[bool], status: int
) -> None:
    started = _launch(monkeypatch, outcomes, tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(process_loop_env.PROCESS_LOOP_SESSION_ENV, raising=False)

    with pytest.raises(SystemExit) as exit_result:
        atk.main(["wi", "process-loop", *arguments], home=tmp_path)

    assert exit_result.value.code == status
    assert started == [tmp_path] * len(outcomes)


def test_public_launcher_does_not_restart_after_abort(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    started = _launch(monkeypatch, [True], tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(process_loop_control, "consume_process_loop_abort", lambda: bool(started))

    with pytest.raises(SystemExit) as exit_result:
        atk.main(["wi", "process-loop"], home=tmp_path)

    assert exit_result.value.code == 0
    assert started == [tmp_path]


def test_public_launcher_reports_unreclaimed_child_without_retry(monkeypatch, tmp_path, capsys) -> None:
    started = _launch(monkeypatch, [], tmp_path)

    def incomplete(_args, cwd, *_rest, **_kwargs):
        started.append(cwd)
        raise process_tree.ReclaimError(["4321: child"], [], context="process-loop usage-limit switch")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(process_loop_session, "run_process_session", incomplete)
    with pytest.raises(SystemExit) as exit_result:
        atk.main(["wi", "process-loop"], home=tmp_path)
    assert exit_result.value.code == 1
    assert started == [tmp_path]
    stderr = capsys.readouterr().err
    assert "失敗:" in stderr and "4321: child" in stderr and "次の操作:" in stderr
    assert "Traceback" not in stderr


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_public_launcher_does_not_restart_after_signal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, signum: int
) -> None:
    _launch(monkeypatch, [], tmp_path)
    signals = []

    def stop(*_args, **_kwargs):
        signals.append(signum)
        process_loop._stop(signum, None)  # pylint: disable=protected-access

    monkeypatch.setattr(process_loop_session, "run_process_session", stop)
    with pytest.raises(SystemExit) as exit_result:
        atk.main(["wi", "process-loop"], home=tmp_path)

    assert exit_result.value.code == 128 + signum
    assert signals == [signum]


def test_public_launcher_reports_candidate_wait_on_interrupt(monkeypatch, tmp_path, capsys):
    _launch(monkeypatch, [], tmp_path)
    monkeypatch.setattr(
        process_loop_session, "select_available_orchestrator", lambda *_a, **_k: signal.raise_signal(signal.SIGINT)
    )
    with pytest.raises(SystemExit) as exit_result:
        atk.main(["wi", "process-loop", "--once"], home=tmp_path)
    assert exit_result.value.code == 130
    stderr = capsys.readouterr().err
    assert "起動待ち: 接続候補の可用性判定" in stderr
    assert stderr.count("起動を中断: 接続候補の可用性判定") == 1
    assert "秒待機" in stderr
    assert "Traceback" not in stderr


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ([], ("0", "1800")),
        (["--no-alerts", "--alert-interval", "45"], ("1", "45")),
    ],
)
def test_public_launcher_passes_alert_settings_to_child(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, flags: list[str], expected: tuple[str, str]
) -> None:
    _launch(monkeypatch, [], tmp_path)
    captured: list[tuple[str, str]] = []

    def run(_args, _cwd, _prompt, env, **_kwargs):
        captured.append((env[process_loop_env.NO_ALERTS_ENV], env[process_loop_env.ALERT_INTERVAL_ENV]))
        return True

    monkeypatch.setattr(process_loop_session, "run_process_session", run)
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "process-loop", "--once", *flags], home=tmp_path)
    assert result.value.code == 0
    assert captured == [expected]


@pytest.mark.parametrize("engine", ["claude", "codex", "agy"])
def test_rotation_keeps_original_handoff_across_failed_starts_and_partial_takeover(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, engine: str
) -> None:
    if engine != "claude" and not sys.platform.startswith("linux"):
        pytest.skip("Codex・Antigravityの交代はLinuxの対話端末を対象とする")
    _launch(monkeypatch, [], tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(
        process_loop_session, "select_available_orchestrator", lambda *_args, **_kwargs: (engine, "test", "high", None, None)
    )
    monkeypatch.setattr(agents_exit_session, "identify_current_host", object)
    handoff = tmp_path / "統括の引き継ぎ.md"
    handoff.write_text("# 引き継ぎ\n", encoding="utf-8")
    starts: list[str] = []

    def run(args, _cwd, prompt, env, **kwargs):
        assert not kwargs["resume_pending"]
        attempt = len(starts)
        starts.append(prompt)
        if attempt == 1:
            raise OSError("起動前の失敗")
        identifier = {0: "old", 2: "partial", 3: "successor"}[attempt]
        env[coordinator.CLAIM_ENV] = f"claim-{attempt}"
        if engine == "claude":
            env[process_loop_env.PROCESS_LOOP_SESSION_ID_ENV] = identifier
        if args.rotation_predecessor:
            coordinator.prepare_rotation_launch(env, args.rotation_predecessor)
        coordinator.claim_process_loop_session(identifier, env)
        if attempt == 0:
            with monkeypatch.context() as patch:
                for key, value in env.items():
                    if key.startswith("AGENT_TOOLKIT_PROCESS_LOOP_SESSION"):
                        patch.setenv(key, value)
                with pytest.raises(SystemExit, match="0"):
                    atk.main(["wi", "process-loop", "rotate", "--handoff-file", str(handoff)], home=tmp_path)
            return True
        if attempt == 2:
            assert coordinator.rotation_predecessors(identifier) == {"old"}
            return False
        assert coordinator.rotation_predecessors(identifier) == {"old", "partial"}
        return True

    monkeypatch.setattr(process_loop_session, "run_process_session", run)
    monkeypatch.setattr(process_loop_control, "consume_process_loop_abort", lambda: len(starts) == 4)
    reviews: list[pathlib.Path] = []
    monkeypatch.setattr(process_loop_checks, "launch_review_batch", reviews.append)
    with pytest.raises(SystemExit, match="0"):
        atk.main(["wi", "process-loop"], home=tmp_path)
    assert len(starts) == 4
    assert reviews == [pathlib.Path.cwd()]
    assert "predecessor_session_id" not in starts[0]
    assert all(str(handoff).replace("\\", "\\\\") in prompt for prompt in starts[1:])
    assert all('"handoff_session_id": "old"' in prompt for prompt in starts[1:])
    assert '"predecessor_session_id": "partial"' in starts[3]


@pytest.mark.parametrize("resume", [False, True])
def test_unreserved_failure_passes_previous_only_to_a_fresh_launch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, resume: bool
) -> None:
    _launch(monkeypatch, [], tmp_path)
    starts: list[str] = []
    request = process_loop_control.ResumeRequest("request", "id", "old")
    monkeypatch.setattr(process_loop_control, "read_resume_request", lambda: request if starts and resume else None)
    monkeypatch.setattr(process_loop_control, "consume_process_loop_abort", lambda: len(starts) == 2)

    def run(args, _cwd, prompt, env, **kwargs):
        starts.append(prompt)
        if len(starts) == 1:
            env[process_loop_env.PROCESS_LOOP_SESSION_ID_ENV] = "old"
            return False
        assert kwargs["resume_pending"] is resume
        if resume:
            assert args.resume == "old"
            assert args.rotation_predecessor is None
        else:
            assert args.rotation_predecessor == "old"
        return True

    monkeypatch.setattr(process_loop_session, "run_process_session", run)
    with pytest.raises(SystemExit, match="0"):
        atk.main(["wi", "process-loop"], home=tmp_path)
    assert ('"predecessor_session_id": "old"' in starts[1]) is not resume
    assert "handoff_file" not in starts[1]


@pytest.mark.parametrize("once", [False, True])
def test_launcher_begins_schedule_segment_and_delivers_items_in_launch_prompt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, once: bool
) -> None:
    """常駐の起動は区間を始めて判定済みの項目を起動入力へ足し、--onceは判定を使わない。  pyfltr: allow-comment"""
    _launch(monkeypatch, [], tmp_path)
    segments: list[dict] = []

    def begin(now, **kwargs):
        segments.append(kwargs)
        with process_loop_schedule._locked() as state:  # pylint: disable=protected-access
            state["segment"] = {"started_at": now}
            state["items"] = [{"id": "x", "kind": "publish", "target": "repo", "text": "公開の時機の項目"}]

    prompts: list[str] = []

    def run(_args, _cwd, prompt, _env, **_kwargs):
        prompts.append(prompt)
        return True

    monkeypatch.setattr(process_loop_schedule, "begin_segment", begin)
    monkeypatch.setattr(process_loop_session, "run_process_session", run)
    monkeypatch.setattr(process_loop_control, "consume_process_loop_abort", lambda: len(prompts) == 2)
    with pytest.raises(SystemExit, match="0"):
        atk.main(["wi", "process-loop", *(["--once"] if once else [])], home=tmp_path)
    if once:
        assert not segments and "公開の時機の項目" not in prompts[0]
        return
    assert segments[0] == {"supports_rotation": True, "engine": "claude", "preserve_integrations": False}
    assert "公開の時機の項目" in prompts[0] and process_loop_schedule.HEADING in prompts[0]
    assert "公開の時機の項目" in prompts[1]


def test_public_cli_subscription_persists_on_retry(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    _launch(monkeypatch, [False, True], tmp_path)
    monkeypatch.chdir(tmp_path)
    probed: list[bool] = []
    launched: list[bool] = []

    def choose(*_args, subscription_only: bool, **_kwargs):
        probed.append(subscription_only)
        return "claude", "test", "medium", None, None

    def run(args, *_rest, **_kwargs):
        launched.append(args.cli_subscription)
        return len(launched) > 1

    monkeypatch.setattr(process_loop_session, "select_available_orchestrator", choose)
    monkeypatch.setattr(process_loop_session, "run_process_session", run)
    monkeypatch.setattr(process_loop_control, "consume_process_loop_abort", lambda: len(launched) == 2)
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "process-loop", "--cli-subscription"], home=tmp_path)
    assert result.value.code == 0
    assert probed == launched == [True, True]
