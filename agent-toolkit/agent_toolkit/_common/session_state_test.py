"""agent-toolkit/agent_toolkit/_common/session_state.py のテスト。

並行書き込み時のキー保持・アトミック書き込みの保証・OS別ロックの動作を検証する。
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import threading
import time
from typing import Any, cast

import pytest

from agent_toolkit._common import session_state
from agent_toolkit._common.session_state import (  # noqa: E402
    AUTOMATED_STATE_MAX_AGE_SECONDS,
    STALE_STATE_MAX_AGE_SECONDS,
    clear_session_state,
    delete_state,
    inherit_state_from_transcript,
    read_state,
    set_automated_session,
    state_path,
    sweep_stale_states,
    update_state,
)
from agent_toolkit._testing.helpers import SESSION_STATE_FILENAME_TEMPLATE


@pytest.fixture(autouse=True)
def _redirect_tempdir(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    state_path("sid").parent.mkdir(parents=True, exist_ok=True)


def _lock_path(session_id: str) -> pathlib.Path:
    return state_path(session_id).parent / ".state.lock"


def test_state_survives_changed_tempdir(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    expected = {"agents_server_cwd_by_session": {"child": "/work"}, "operation_skill_delivered_agents": {"search": ["main"]}}
    assert update_state("resumed", lambda _current: expected)
    original = state_path("resumed")
    changed = tmp_path / "changed"
    changed.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(changed))
    assert state_path("resumed") == original
    assert read_state("resumed") == expected
    assert update_state("resumed", lambda current: {**current, "continued": True})
    assert read_state("resumed") == {**expected, "continued": True}
    assert not (changed / original.name).exists()


def test_legacy_state_migrates_once(tmp_path: pathlib.Path) -> None:
    legacy = tmp_path / SESSION_STATE_FILENAME_TEMPLATE.format(session_id="legacy")
    legacy.write_text('{"old": true}', encoding="utf-8")
    assert read_state("legacy") == {"old": True}
    assert state_path("legacy").is_file()
    assert not legacy.exists()
    legacy.write_text('{"stale": true}', encoding="utf-8")
    assert update_state("legacy", lambda current: {**current, "new": True})
    assert read_state("legacy") == {"old": True, "new": True}
    assert clear_session_state("legacy")
    assert not read_state("legacy")


def test_same_session_updates_share_lock_across_tempdirs(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    directories = {name: tmp_path / name for name in ("state-first", "state-second")}
    for directory in directories.values():
        directory.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(directories.get(threading.current_thread().name, tmp_path)))
    ready = threading.Barrier(2)
    failures: list[str] = []

    def writer() -> None:
        ready.wait()
        for _ in range(20):

            def increment(current: dict) -> dict:
                count = current.get("count", 0)
                time.sleep(0.002)
                return {**current, "count": count + 1}

            if not update_state("shared", increment):
                failures.append(threading.current_thread().name)

    threads = [threading.Thread(target=writer, name=name) for name in directories]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    for thread in threads:
        assert not thread.is_alive()
    assert not failures
    assert read_state("shared") == {"count": 40}
    assert {path.name for path in state_path("shared").parent.glob("*.lock")} == {".state.lock"}


def test_state_cleanup_keeps_one_fixed_lock() -> None:
    for index in range(10):
        assert update_state(f"session-{index}", lambda _current: {"active": True})
    directory = state_path("session-0").parent
    assert {path.name for path in directory.glob("*.lock")} == {".state.lock"}
    assert clear_session_state("session-0")
    assert sweep_stale_states(now=time.time() + STALE_STATE_MAX_AGE_SECONDS + 60) == 9
    assert {path.name for path in directory.iterdir()} == {".state.lock"}


def test_transcript_preparation_keeps_shared_lock_available(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    transcript = tmp_path / "record.jsonl"
    transcript.write_text(json.dumps({"sessionId": "previous"}) + "\n", encoding="utf-8")
    assert update_state("previous", lambda _current: {"inherited": True})
    reading = threading.Event()
    release = threading.Event()
    mutation_done = threading.Event()
    inherited: list[bool] = []

    original = session_state._transcript.read_transcript_bytes

    def read_bytes(path: str, *, offset: int = 0) -> bytes | None:
        reading.set()
        assert release.wait()
        return original(path, offset=offset)

    def mutate() -> None:
        update_state("other", lambda _current: {"updated": True})
        mutation_done.set()

    monkeypatch.setattr(session_state._transcript, "read_transcript_bytes", read_bytes)
    preparation = threading.Thread(target=lambda: inherited.append(inherit_state_from_transcript("current", str(transcript))))
    mutation = threading.Thread(target=mutate)
    preparation.start()
    try:
        assert reading.wait()
        mutation.start()
        assert mutation_done.wait()
    finally:
        release.set()
        preparation.join()
        if mutation.ident is not None:
            mutation.join()
    assert not preparation.is_alive()
    assert not mutation.is_alive()
    assert inherited == [True]
    assert read_state("other") == {"updated": True}


class TestUpdateState:
    def test_initial_write_creates_file_without_temporary_leftovers(self) -> None:
        assert update_state("sid", lambda current: {**current, "plan_mode_skill_invoked": True}) is True
        assert read_state("sid") == {"plan_mode_skill_invoked": True}
        assert not list(state_path("sid").parent.glob("*.tmp"))

    def test_mutator_returns_none_skips_write(self) -> None:
        update_state("sid", lambda current: {**current, "a": 1})
        assert update_state("sid", lambda current: None) is False
        assert read_state("sid") == {"a": 1}

    def test_atomic_on_exception_preserves_old_content(self) -> None:
        update_state("sid", lambda current: {**current, "a": 1})

        def _bad_mutator(_current: dict) -> dict:
            raise RuntimeError("simulated failure")

        with pytest.raises(RuntimeError):
            update_state("sid", _bad_mutator)
        assert read_state("sid") == {"a": 1}

    def test_corrupt_state_treated_as_empty(self) -> None:
        state_path("sid").write_text("{ not valid json", encoding="utf-8")
        captured: dict = {}

        def _mutator(current: dict) -> dict:
            captured.update(current)
            return {"recovered": True}

        update_state("sid", _mutator)
        assert not captured
        assert read_state("sid") == {"recovered": True}


@pytest.mark.parametrize("session_id", ["", 123])
def test_invalid_session_ids_are_rejected(session_id: object) -> None:
    sid = cast(str, session_id)
    assert update_state(sid, lambda current: {**current, "a": 1}) is False
    assert delete_state(sid) is False
    assert clear_session_state(sid) is False
    assert read_state(sid) == {}


class TestConcurrentWrites:
    def test_two_threads_distinct_keys(self) -> None:
        def _writer(key: str, value: int) -> None:
            def _m(current: dict) -> dict:
                current[key] = value
                return current

            for _ in range(10):
                update_state("concur", _m)

        threads = [threading.Thread(target=_writer, args=("a", 1)), threading.Thread(target=_writer, args=("b", 2))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert read_state("concur") == {"a": 1, "b": 2}

    def test_increment_under_contention(self) -> None:

        def _incr(current: dict) -> dict:
            current["count"] = current.get("count", 0) + 1
            return current

        def _worker() -> None:
            for _ in range(50):
                update_state("counter", _incr)

        threads = [threading.Thread(target=_worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert read_state("counter") == {"count": 200}


def test_non_dict_payload_reads_as_empty() -> None:
    state_path("array").write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    assert read_state("array") == {}
    assert read_state("missing") == {}


class TestStateInheritance:
    def test_unique_predecessor_is_inherited_once(self, tmp_path: pathlib.Path) -> None:
        update_state("previous", lambda current: {**current, "plan_mode_skill_invoked": True})
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(
            "\n".join((json.dumps({"sessionId": "previous"}), json.dumps({"sessionId": "current"}))) + "\n",
            encoding="utf-8",
        )

        assert inherit_state_from_transcript("current", str(transcript)) is True
        assert read_state("current") == {
            "plan_mode_skill_invoked": True,
            "inherited_from_session_id": "previous",
        }
        update_state("previous", lambda current: {**current, "later": True})
        assert inherit_state_from_transcript("current", str(tmp_path / "missing.jsonl")) is False
        assert "later" not in read_state("current")

    def test_ambiguous_or_missing_predecessor_is_not_inherited(self, tmp_path: pathlib.Path) -> None:
        update_state("first", lambda current: {**current, "first": True})
        update_state("second", lambda current: {**current, "second": True})
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(
            "\n".join((json.dumps({"session_id": "first"}), json.dumps({"sessionId": "second"}))) + "\n",
            encoding="utf-8",
        )

        assert inherit_state_from_transcript("current", str(transcript)) is False
        assert read_state("current") == {}
        assert inherit_state_from_transcript("current", str(tmp_path / "missing.jsonl")) is False

    def test_appended_predecessor_is_found_by_reading_only_new_bytes(
        self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        update_state("previous", lambda current: {**current, "previous": True})
        transcript = tmp_path / "transcript.jsonl"
        first = json.dumps({"sessionId": "current", "padding": "x" * 500}) + "\n"
        transcript.write_text(first, encoding="utf-8")
        offsets: list[int] = []
        original = session_state._transcript.read_transcript_bytes

        def _recording(path: str, *, offset: int = 0) -> bytes | None:
            offsets.append(offset)
            return original(path, offset=offset)

        monkeypatch.setattr(session_state._transcript, "read_transcript_bytes", _recording)

        assert inherit_state_from_transcript("current", str(transcript)) is False
        with transcript.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"sessionId": "previous"}) + "\n")

        assert inherit_state_from_transcript("current", str(transcript)) is True
        assert read_state("current")["inherited_from_session_id"] == "previous"
        assert offsets == [0, len(first.encode()) - session_state._SCAN_ANCHOR_BYTES]

    def test_unfinished_last_line_is_read_again_after_completion(self, tmp_path: pathlib.Path) -> None:
        update_state("first", lambda current: {**current, "first": True})
        update_state("second", lambda current: {**current, "second": True})
        transcript = tmp_path / "transcript.jsonl"
        complete = json.dumps({"sessionId": "first"}) + "\n"
        transcript.write_text(complete + '{"sessionId": ', encoding="utf-8")

        assert inherit_state_from_transcript("current", str(transcript)) is True
        assert read_state("current")["inherited_from_session_id"] == "first"
        delete_state("current")
        with transcript.open("a", encoding="utf-8") as stream:
            stream.write('"second"}\n')

        assert inherit_state_from_transcript("current", str(transcript)) is False
        assert read_state("current") == {}

    def test_replaced_transcript_is_read_from_the_start(self, tmp_path: pathlib.Path) -> None:
        update_state("first", lambda current: {**current, "first": True})
        update_state("second", lambda current: {**current, "second": True})
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(
            "\n".join((json.dumps({"sessionId": "first"}), json.dumps({"sessionId": "second"}))) + "\n",
            encoding="utf-8",
        )
        assert inherit_state_from_transcript("current", str(transcript)) is False

        with transcript.open("r+", encoding="utf-8") as stream:
            stream.write(json.dumps({"padding": "xxxx"}) + "\n" + json.dumps({"sessionId": "second"}) + "\n" * 8)

        assert inherit_state_from_transcript("current", str(transcript)) is True
        assert read_state("current")["inherited_from_session_id"] == "second"


class TestDeleteState:
    @pytest.mark.parametrize("remove", [delete_state, clear_session_state])
    def test_existing_state_is_deleted_but_lock_is_kept(self, remove: Any) -> None:
        update_state("sid", lambda current: {**current, "a": 1})

        assert remove("sid") is True
        assert not state_path("sid").exists()
        assert _lock_path("sid").exists()

    def test_missing_state_is_success(self) -> None:
        assert delete_state("missing") is True

    def test_other_session_is_preserved(self) -> None:
        update_state("target", lambda current: {**current, "target": True})
        update_state("other", lambda current: {**current, "other": True})

        assert delete_state("target") is True
        assert read_state("target") == {}
        assert read_state("other") == {"other": True}

    def test_delete_failure_returns_false(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        update_state("sid", lambda current: {**current, "a": 1})
        target = state_path("sid")
        original_unlink = pathlib.Path.unlink

        def _unlink(path: pathlib.Path, *, missing_ok: bool = False) -> None:
            if path == target:
                raise PermissionError("simulated failure")
            original_unlink(path, missing_ok=missing_ok)

        monkeypatch.setattr(pathlib.Path, "unlink", _unlink)
        assert delete_state("sid") is False
        assert read_state("sid") == {"a": 1}


class TestSweepStaleStates:
    """期限を過ぎた状態ファイルとロックファイルの回収。"""

    def test_open_consultation_survives_expiry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        update_state("open", lambda state: {**state, "add_awi_skill_invoked": True})
        update_state("ordinary", lambda state: {**state, "add_awi_skill_invoked": False})
        update_state("closed", lambda state: {**state, "add_awi_skill_invoked": True})
        for session in ("open", "ordinary", "closed"):
            self._age(state_path(session), STALE_STATE_MAX_AGE_SECONDS + 60)
        monkeypatch.setattr(
            session_state.session_activity, "living_root_session_ids", lambda **kwargs: frozenset({"open", "ordinary"})
        )
        assert sweep_stale_states() == 2
        assert read_state("open")["add_awi_skill_invoked"] is True
        assert not state_path("ordinary").exists()
        assert not state_path("closed").exists()
        monkeypatch.setattr(session_state.session_activity, "living_root_session_ids", lambda **kwargs: frozenset())
        assert sweep_stale_states() == 1
        assert not state_path("open").exists()

    def test_living_sessions_are_not_listed_without_expired_states(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """期限切れの候補が無い掃引では、生存する会話の全件確認を行わない。"""
        update_state("fresh", lambda state: {**state, "add_awi_skill_invoked": True})

        def list_living(**_kwargs: object) -> frozenset[str]:
            pytest.fail("期限切れの候補が無いのに生存する会話を列挙した")

        monkeypatch.setattr(session_state.session_activity, "living_root_session_ids", list_living)
        assert sweep_stale_states() == 0

    def test_manual_two_day_state_does_not_list_living_and_automated_reclaims_after_one_day(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        two_days = AUTOMATED_STATE_MAX_AGE_SECONDS * 2
        update_state("manual", lambda state: {**state, "manual_flag": True})
        self._age(state_path("manual"), two_days)

        def fail_if_listed(**_kwargs: object) -> frozenset[str]:
            pytest.fail("手動状態だけなのに生存する会話を列挙した")

        monkeypatch.setattr(session_state.session_activity, "living_root_session_ids", fail_if_listed)
        assert sweep_stale_states() == 0
        assert read_state("manual") == {"manual_flag": True}

        for sid in ("auto-done", "auto-live", "auto-orch", "auto-run-paused", "auto-fresh"):
            update_state(sid, set_automated_session)
        for sid in ("auto-done", "auto-live", "auto-orch", "auto-run-paused"):
            self._age(state_path(sid), AUTOMATED_STATE_MAX_AGE_SECONDS + 60)

        state_root = state_path("unused").parent.parent
        supervisor_dir = state_root / "process-loop" / "supervisor"
        supervisor_dir.mkdir(parents=True, exist_ok=True)
        (supervisor_dir / "state.json").write_text(json.dumps({"orchestrator": "auto-orch"}), encoding="utf-8")
        runs_dir = state_root / "run-skill" / "runs"
        runs_dir.mkdir(parents=True, exist_ok=True)
        (runs_dir / ("f" * 32 + ".json")).write_text(
            json.dumps({"session_id": "auto-run-paused", "status": "interrupted"}), encoding="utf-8"
        )

        monkeypatch.setattr(
            session_state.session_activity, "living_root_session_ids", lambda **_kwargs: frozenset({"auto-live"})
        )
        assert sweep_stale_states() == 1
        assert not state_path("auto-done").exists()
        for kept in ("manual", "auto-live", "auto-orch", "auto-run-paused", "auto-fresh"):
            assert state_path(kept).is_file()

    @staticmethod
    def _age(path: pathlib.Path, seconds: float) -> None:
        stamp = os.stat(path).st_mtime - seconds
        os.utime(path, (stamp, stamp))

    def test_sweep_collects_only_expired_states_and_never_locks(self, tmp_path: pathlib.Path) -> None:
        """期限切れの状態だけを回収する。ロックは、対の状態が古くても新しくても、孤立していても削除しない。

        ロックは`open(path, "a+")`で開くだけなので更新時刻が進まず、再開したセッションでは作成時刻が期限を超えうる。
        `keep_session_id`の状態は期限を過ぎても回収しない。  pyfltr: allow-comment
        """
        old = STALE_STATE_MAX_AGE_SECONDS + 60
        for session in ("fresh", "resumed", "stale", "ending"):
            update_state(session, lambda current: {**current, "a": 1})
        self._age(_lock_path("resumed"), old)
        for session in ("stale", "ending"):
            self._age(state_path(session), old)
        self._age(_lock_path("stale"), old)
        orphan = tmp_path / f"{SESSION_STATE_FILENAME_TEMPLATE.format(session_id='abandoned')}.lock"
        orphan.write_text("", encoding="utf-8")
        self._age(orphan, old)

        assert sweep_stale_states(keep_session_id="ending") == 1
        assert not state_path("stale").exists()
        for session in ("fresh", "resumed", "ending"):
            assert read_state(session) == {"a": 1}
        assert _lock_path("stale").exists()
        assert orphan.exists()

    def test_sweep_rechecks_age_after_waiting_for_update(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """期限判定後に更新された通常状態を回収しない。"""
        session_id = "stale-refresh-race"
        update_state(session_id, lambda current: {**current, "expired": True})
        target = state_path(session_id)
        lock = _lock_path(session_id)
        self._age(target, STALE_STATE_MAX_AGE_SECONDS + 60)
        self._age(lock, STALE_STATE_MAX_AGE_SECONDS + 60)

        update_started = threading.Event()
        allow_update = threading.Event()
        sweep_waiting_for_lock = threading.Event()
        original_acquire_lock = vars(sys.modules["agent_toolkit._common.session_state"])["_acquire_lock"]

        def _acquire_lock(lock_file: Any) -> None:
            if threading.current_thread().name == "state-sweep":
                sweep_waiting_for_lock.set()
            original_acquire_lock(lock_file)

        monkeypatch.setattr("agent_toolkit._common.session_state._acquire_lock", _acquire_lock)

        def _refresh(current: dict) -> dict:
            update_started.set()
            assert allow_update.wait()
            return {**current, "refreshed": True}

        update = threading.Thread(target=update_state, args=(session_id, _refresh))
        update.start()
        assert update_started.wait()
        sweep = threading.Thread(target=sweep_stale_states, name="state-sweep")
        sweep.start()
        assert sweep_waiting_for_lock.wait()
        allow_update.set()

        update.join()
        sweep.join()
        assert not update.is_alive()
        assert not sweep.is_alive()
        assert read_state(session_id) == {"expired": True, "refreshed": True}
        assert lock.exists()


def test_mod_title_state_shares_locked_state(capsys: pytest.CaptureFixture[str]) -> None:
    update_state("sid", lambda state: {**state, "current_plan_file_path": "/plans/18-1921_計画.md", "other": True})
    assert session_state.main(["--session-id", "sid", "--kind=single-lane"]) == 0
    assert json.loads(capsys.readouterr().out)["session_title_kind"] == "single-lane"
    assert session_state.main(["--session-id", "sid", "--title=single-lane 計画"]) == 0
    assert json.loads(capsys.readouterr().out)["last_hook_session_title"] == "single-lane 計画"
    assert session_state.main(["--session-id", "sid"]) == 0
    assert json.loads(capsys.readouterr().out)["current_plan_file_path"] == "/plans/18-1921_計画.md"
    assert read_state("sid")["other"] is True
