import datetime
import json
import pathlib
from types import SimpleNamespace

import pytest
import session_review_prepare as prepare
from agent_toolkit._atk import managed_temp
from agent_toolkit._atk.managed_temp import resources, sweep
from agent_toolkit._atk.managed_temp.sweep_test_support import _NOW, _age, _first_sweep_done
from agent_toolkit._common import session_review
from agent_toolkit._hooks import timing
from agent_toolkit._testing import managed_temp_support
from session_review_prepare_timings import _hook_timing_stats


@pytest.mark.parametrize("recorded", [True, False, "unreadable"])
def test_prepare_reports_retained_hook_timings_by_stage(tmp_path, monkeypatch, capsys, recorded):
    transcript = tmp_path / "11111111-2222-3333-4444-555555555555.jsonl"
    transcript.write_text(
        json.dumps({"type": "user", "message": {"role": "user", "content": "作業する"}}) + "\n", encoding="utf-8"
    )
    work = tmp_path / "work"
    work.mkdir()
    timing_dir = tmp_path / "timing"
    timing_dir.mkdir()
    monkeypatch.setattr(managed_temp, "find_session_temp", lambda *_args, **_kwargs: timing_dir)
    if recorded:
        rows = [
            {"event": "PreToolUse", "operation": "pretooluse", "stage": stage, "seconds": seconds, "status": "ok"}
            for stage, seconds in [("total", 1), ("total", 3), ("handler", 0.25), ("handler", 0.75)]
        ]
        (timing_dir / "hook-timings.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in rows) + "broken\n{", encoding="utf-8"
        )
    if recorded == "unreadable":
        original = pathlib.Path.read_bytes

        def read_bytes(path, **kwargs):
            if path == timing_dir / "hook-timings.jsonl":
                raise PermissionError("読取権限なし")
            return original(path, **kwargs)

        monkeypatch.setattr(pathlib.Path, "read_bytes", read_bytes)
    assert prepare.main(["--transcript", str(transcript), "--work-dir", str(work)]) == 0
    result = json.loads(capsys.readouterr().out)
    summary = json.loads(pathlib.Path(result["hook_timings_path"]).read_text(encoding="utf-8"))
    text = pathlib.Path(result["stats_path"]).read_text(encoding="utf-8")
    assert "セッション全体の網羅は保証しない" in text
    assert "占有率へ変換しない" in text
    if recorded == "unreadable":
        assert summary["status"] == "unreadable"
        assert str(timing_dir / "hook-timings.jsonl") in text
        assert "読取権限なし" in text
        assert "次の操作:" in text and "権限" in text
        assert "統計を除いて" in text
        return
    if not recorded:
        assert summary["status"] == "missing"
        assert summary["count"] == 0
        assert not summary["groups"]
        return
    assert summary["status"] == "available"
    assert summary["count"] == 4
    assert summary["invalid_rows"] == 2
    groups = {row["stage"]: row for row in summary["groups"]}
    assert groups["total"]["count"] == 2
    assert groups["total"]["median_seconds"] == 2
    assert groups["total"]["total_seconds"] == 4
    assert groups["handler"]["count"] == 2
    assert groups["handler"]["median_seconds"] == 0.5
    assert groups["handler"]["total_seconds"] == 1
    assert "中央値2.000000秒、合計4.000000秒" in text
    assert "中央値0.500000秒、合計1.000000秒" in text


@pytest.mark.parametrize("host", ["claude", "codex"])
@pytest.mark.parametrize("case", ["pending", "unqueued", "completed", "pressure"])
def test_sweep_preserves_only_pending_hook_metrics(tmp_path, monkeypatch, capsys, host, case):
    session_id = "11111111-2222-4333-8444-555555555555"
    monkeypatch.setattr(sweep, "_disk_usage", lambda _root: SimpleNamespace(total=100, free=5 if case == "pressure" else 90))
    monkeypatch.setattr(resources, "process_references", lambda: [])
    payload = {"session_id": session_id, "hook_event_name": "SessionStart"}
    if host == "claude":
        payload["transcript_path"] = str(tmp_path / f"{session_id}.jsonl")
    if case != "unqueued":
        assert session_review.record(payload, host=host)
    identity = session_review.prepare_identity(host, session_id)
    area = managed_temp.resolve_session_temp(session_id)
    marker = managed_temp_support.ended_owner_token(monkeypatch)
    (area / sweep.OWNER_FILE).write_text(marker, encoding="ascii")
    (area / "unrelated.txt").write_text("合成の他成果物", encoding="utf-8")
    timing.record_stages(payload, "sessionstart", [("total", 2.0, "ok")])
    assert (area / "hook-timings.jsonl").is_file()
    _age(area, 10 if case == "pressure" else 2)

    if case == "completed":
        scope = tmp_path / "scope.json"
        scope.write_text('{"version": 1, "records": {}}', encoding="utf-8")
        assert session_review.complete({**identity, "scope_path": str(scope)})["pending_count"] == 0
    if case == "pressure":
        _first_sweep_done()
    result = managed_temp.sweep_managed_temp(now=_NOW, force=case != "pressure")
    assert not result.failed
    assert not area.exists()
    summary = _hook_timing_stats(session_id, identity)
    if case not in {"pending", "pressure"}:
        assert summary["status"] == "missing"
        return
    assert summary["status"] == "available"
    assert summary["count"] == 1
    if case == "pending":
        work = tmp_path / "prepared"
        work.mkdir()
        if host == "claude":
            transcript = pathlib.Path(payload["transcript_path"])
            row = {"type": "user", "message": {"role": "user", "content": "合成の依頼"}}
            options = ["--transcript", str(transcript)]
        else:
            home = tmp_path / "codex"
            daily = home / "sessions" / "2026" / "09" / "01"
            daily.mkdir(parents=True)
            transcript = daily / f"rollout-test-{session_id}.jsonl"
            row = {
                "timestamp": "2026-09-01T12:00:00Z",
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": "合成の依頼"},
            }
            options = ["--codex-thread-id", session_id, "--codex-home", str(home)]
        transcript.write_text(json.dumps(row) + "\n", encoding="utf-8")
        assert prepare.main([*options, "--work-dir", str(work)]) == 0
        result = json.loads(capsys.readouterr().out)
        actual = json.loads(pathlib.Path(result["hook_timings_path"]).read_text(encoding="utf-8"))
        assert actual["groups"] == summary["groups"]
    assert summary["groups"][0]["total_seconds"] == 2.0
    retained = pathlib.Path(summary["source"])
    assert retained.parent.parent == session_review.directory()
    assert not (retained.parent / "unrelated.txt").exists()

    scope = tmp_path / "scope.json"
    scope.write_text('{"version": 1, "records": {}}', encoding="utf-8")
    assert session_review.complete({**identity, "scope_path": str(scope)})["pending_count"] == 0
    assert _hook_timing_stats(session_id, identity)["status"] == "missing"
    assert not managed_temp.sweep_managed_temp(now=_NOW + datetime.timedelta(days=1), force=True).failed
    assert not retained.exists()


@pytest.mark.parametrize("invalid", ["large", "link", "other-fields", "wrong-pending-key", "invalid-utf8", "no-final-lf"])
def test_sweep_does_not_retain_input_outside_metric_contract(tmp_path, monkeypatch, invalid):
    from agent_toolkit._atk.managed_temp import review_timings

    monkeypatch.setattr(sweep, "_disk_usage", lambda _root: SimpleNamespace(total=100, free=90))
    monkeypatch.setattr(resources, "process_references", lambda: [])
    session_id = "11111111-2222-4333-8444-555555555555"
    assert session_review.record({"session_id": session_id, "hook_event_name": "SessionStart"}, host="codex")
    identity = session_review.prepare_identity("codex", session_id)
    area = managed_temp.resolve_session_temp(session_id)
    (area / sweep.OWNER_FILE).write_text(managed_temp_support.ended_owner_token(monkeypatch), encoding="ascii")
    metric = area / review_timings.FILENAME
    row = {"event": "SessionStart", "operation": "sessionstart", "stage": "total", "seconds": 1, "status": "ok"}
    if invalid == "link":
        target = tmp_path / "target.jsonl"
        target.write_text(json.dumps(row) + "\n", encoding="utf-8")
        try:
            metric.symlink_to(target)
        except OSError:
            pytest.skip("通常ユーザーにシンボリックリンク作成権限がない")
    elif invalid == "invalid-utf8":
        metric.write_bytes(json.dumps(row).encode().replace(b"SessionStart", b"\xff") + b"\n")
    elif invalid == "no-final-lf":
        metric.write_text(json.dumps(row), encoding="utf-8")
    elif invalid == "wrong-pending-key":
        pending = session_review.directory() / "pending" / f"codex-{session_id}.json"
        record = json.loads(pending.read_text(encoding="utf-8"))
        pending.write_text(json.dumps({**record, "key": "codex-other-session"}), encoding="utf-8")
        metric.write_text(json.dumps(row) + "\n", encoding="utf-8")
    else:
        data = json.dumps({**row, "input": "合成の入力"}) + "\n" if invalid == "other-fields" else "x" * (65536 + 1)
        metric.write_text(data, encoding="utf-8")
    _age(area, 10)

    assert not managed_temp.sweep_managed_temp(now=_NOW, force=True).failed
    assert review_timings.retained(identity) is None
    if invalid == "link":
        assert (tmp_path / "target.jsonl").is_file()


def test_completion_during_pending_scan_does_not_drop_other_metrics(tmp_path, monkeypatch):
    from agent_toolkit._atk.managed_temp import review_timings

    monkeypatch.setattr(sweep, "_disk_usage", lambda _root: SimpleNamespace(total=100, free=90))
    monkeypatch.setattr(resources, "process_references", lambda: [])

    def register(target: str) -> dict[str, object]:
        payload = {"session_id": target, "hook_event_name": "SessionStart"}
        assert session_review.record(payload, host="codex")
        area = managed_temp.resolve_session_temp(target)
        (area / sweep.OWNER_FILE).write_text(managed_temp_support.ended_owner_token(monkeypatch), encoding="ascii")
        timing.record_stages(payload, "sessionstart", [("total", 2.0, "ok")])
        _age(area, 2)
        return dict(session_review.prepare_identity("codex", target))

    completed = "11111111-2222-4333-8444-555555555555"
    waiting = "66666666-7777-4888-8999-000000000000"
    completed_identity = register(completed)
    assert not managed_temp.sweep_managed_temp(now=_NOW, force=True).failed
    old = review_timings.retained(completed_identity)
    assert old is not None
    waiting_identity = register(waiting)
    scope = tmp_path / "scope.json"
    scope.write_text('{"version": 1, "records": {}}', encoding="utf-8")
    original = review_timings._pending_identity
    completed_during_scan = False

    def finish_before_read(path: pathlib.Path) -> tuple[str, str, str] | None:
        nonlocal completed_during_scan
        if not completed_during_scan and path.name == f"codex-{completed}.json":
            completed_during_scan = True
            assert session_review.complete({**completed_identity, "scope_path": str(scope)})["pending_count"] == 1
        return original(path)

    monkeypatch.setattr(review_timings, "_pending_identity", finish_before_read)
    assert not managed_temp.sweep_managed_temp(now=_NOW + datetime.timedelta(days=1), force=True).failed
    assert completed_during_scan
    assert managed_temp.find_session_temp(waiting) is None
    assert _hook_timing_stats(waiting, waiting_identity)["status"] == "available"
    assert _hook_timing_stats(completed, completed_identity)["status"] == "missing"
    assert not old[0].exists()
