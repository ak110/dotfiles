"""担当のDBだけに状態がある担当で、`atk status`の判定が働くことを確かめる。  pyfltr: allow-comment"""

import datetime
import json
import os
import pathlib
import subprocess
import sys
from typing import Any

import psutil
import pytest

from agent_toolkit import atk
from agent_toolkit._agents_server import progress_agents, progress_evidence, progress_status, service_state
from agent_toolkit._agents_server.state import SessionResumeState
from agent_toolkit._atk import lane_records
from agent_toolkit._common import agents_db
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.atk_support import _setup_notes, _write_awi_file

pytestmark = pytest.mark.usefixtures("own_process_tree")

_REPO = "github.com/example/foo"
_ROOT = "runner-progress-root"
_OTHER = "another-conversation"
_WI = "20261203-050000-001.md"
_JUDGED = {"review_unresolved", "handoff_pending", "lane_stalled", "observation_unassigned"}
_NOW = datetime.datetime.now(datetime.UTC)


def _ago(minutes: float) -> str:
    return (_NOW - datetime.timedelta(minutes=minutes)).isoformat()


class _Host:
    """レーン1つを割り当てたリポジトリと、担当のDB。  pyfltr: allow-comment"""

    def __init__(self, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, observation: dict[str, Any] | None = None):
        self.home = tmp_path
        old = _ago(300)
        environment = {**os.environ, "GIT_COMMITTER_DATE": old, "GIT_AUTHOR_DATE": old}
        self.repo = git_repository.init_repository(tmp_path / "code", origin=f"https://{_REPO}.git", initial_branch="develop")
        (self.repo / "file").write_text("内容", encoding="utf-8")
        self.head = git_repository.commit_all(self.repo, "レーンの変更", env=environment)
        notes = git_repository.init_repository(_setup_notes(tmp_path), initial_branch="main", commit_message="空のキュー")
        entry = _write_awi_file(notes, _WI, target_repo=_REPO)
        if observation is not None:
            observation = {**observation, "commit": self.head, "reflection": {**observation["reflection"], "head": self.head}}
            text = entry.read_text(encoding="utf-8")
            extra = f"state: processing\nobservation: {json.dumps(observation, ensure_ascii=False)}"
            entry.write_text(text.replace("state: inbox", extra), encoding="utf-8")
        git_repository.commit_all(notes, "WIを保存")
        self.record = lane_records.record_directory(str(self.repo / ".git"), "develop") / "lane-01.json"
        self.record.parent.mkdir(parents=True)
        self.allocate([_WI] if observation is None else [])
        settings = {_REPO: {"path": str(self.repo), "process_loop": True, "edit": "allow"}}
        monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps(settings))
        monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(notes))
        monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)

    def allocate(self, wis: list[str], *, started: str | None = None) -> None:
        self.record.write_text(
            json.dumps(
                {
                    "lane": "lane-01",
                    "base_branch": "develop",
                    "worktree": str(self.repo),
                    "common_dir": str(self.repo / ".git"),
                    "lane_started_at": started or _ago(240),
                    "wis": wis,
                    "processed_wis": [],
                }
            ),
            encoding="utf-8",
        )

    def add(
        self,
        prompt: str,
        role: str | None,
        *,
        parent: str | None = None,
        responses: tuple[tuple[int, str], ...] = (),
        followups: tuple[str, ...] = (),
        status: Any = "running",
        activity: float = 0,
        cwd: pathlib.Path | None = None,
        owner: str = _ROOT,
    ) -> str:
        agent_id = agents_db.new_agent_id()
        turn = 1 + len(followups)
        row = {"session_id": agent_id, "turn_seq": turn, "status": status, "engine": "claude", "task_role": role}
        resume = SessionResumeState(
            session_id=f"conversation-{agent_id}",
            cwd=str(cwd or self.repo),
            model=None,
            effort=None,
            engine="claude",
            prompt=prompt,
            task_role=role,
            followup_prompts=followups,
            final_responses=responses,
            created_at=_ago(200),
            updated_at=_ago(activity),
            turn_seq=turn,
            status=status,
        )
        with agents_db.connect() as connection:
            agents_db.create(
                connection,
                agent_id=agent_id,
                owner_root=owner,
                owner_writer="root.json",
                launcher=owner,
                parent_id=parent,
                cwd=str(cwd or self.repo),
                caller={},
                plugin_root="",
                launch={},
                row=row,
            )
            started = agents_db.opening_request(connection, agent_id)
            assert started is not None
            agents_db.update(
                connection,
                agent_id,
                state="active" if status == "running" else "done",
                conv_id=resume.session_id,
                resume=service_state._StateCodec().encode(resume),
                answers={started: {}},
                opening=started,
            )
            connection.execute("UPDATE agents SET updated_at=? WHERE id=?", (_ago(activity), agent_id))
        return agent_id

    def lane(self, **options: Any) -> str:
        prompt = (
            "役割: レーン実行タスク\n入力:\n担当種別: レーン担当\n"
            f"所有登録: {self.record}\n統合先branch: develop\n\n## 手順・参照資料\n"
        )
        return self.add(prompt, "exec.subagent.md", **options)

    def review(self, lane: str, *, count: str, **options: Any) -> str:
        """1回目の指摘を直した後の、再レビューの担当を足す。  pyfltr: allow-comment"""
        prompt = f"役割: 実行レビュータスク\n入力:\n対象HEAD: {self.head}\n\n## 手順・参照資料\n"
        return self.add(
            prompt,
            "exec-review.subagent.md",
            parent=lane,
            followups=(f"再レビューせよ\nround: 2\n対象HEAD: {self.head}",),
            responses=((1, "前の結果"), (2, f"状態: completed\nレビューHEAD: {self.head}\n未解決の指摘数: {count}\n")),
            **options,
        )

    def status(self, capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
        capsys.readouterr()
        with pytest.raises(SystemExit) as result:
            atk.main(["status", "--json"], home=self.home)
        assert result.value.code == 0
        return json.loads(capsys.readouterr().out)

    def judged(self, capsys: pytest.CaptureFixture[str]) -> dict[str, dict[str, Any]]:
        status = self.status(capsys)
        assert status["freshness"]["sessions"] == "live_projection", status["unconfirmed"]
        assert not [row for row in status["unconfirmed"] if row["source"] in {"sessions", "observation"}]
        return {row["kind"]: row for row in status["attention"] if row["kind"] in _JUDGED}


@pytest.fixture(params=["conversation", "another", "outside"])
def host(request: pytest.FixtureRequest, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> _Host:
    """レーンを起動した会話、別の担当を起動した会話、会話の外（端末と定期の点検）からの照会。  pyfltr: allow-comment"""
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    host = _Host(tmp_path, monkeypatch)
    for status in ("running", "completed"):
        host.add("別の会話の調べもの", None, cwd=tmp_path, owner=_OTHER, status=status)
    if request.param != "outside":
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _ROOT if request.param == "conversation" else _OTHER)
    return host


def test_working_agents_are_listed_without_attention(host: _Host, capsys: pytest.CaptureFixture[str]) -> None:
    lane = host.lane()
    reviewer = host.review(lane, count="0")
    status = host.status(capsys)
    assert [(row["session_id"], row["lane"], row["pending_wis"]) for row in status["lanes"]] == [(lane, "lane-01", [_WI])]
    parents = {row["session_id"]: row.get("parent_session_id") for row in status["sessions"]}
    assert parents.items() >= {lane: None, reviewer: lane}.items()
    assert host.judged(capsys) == {}


@pytest.mark.parametrize(
    ("count", "status", "unresolved"),
    [("1（指摘管理表: /plans/a.tsv）", "completed", True), ("0", "completed", False), ("1", "running", False)],
)
def test_review_is_unresolved_when_a_later_round_keeps_findings(
    host: _Host, capsys: pytest.CaptureFixture[str], count: str, status: str, unresolved: bool
) -> None:
    lane = host.lane()
    host.review(lane, count=count, status=status, activity=5)
    found = host.judged(capsys)
    assert set(found) == ({"review_unresolved"} if unresolved else set())
    if unresolved:
        assert (found["review_unresolved"]["session_id"], found["review_unresolved"]["description"]) == (
            lane,
            "実行レビュー第2回の未解決1件",
        )


@pytest.mark.parametrize(
    ("count", "status", "advanced", "unresolved"),
    [
        ("1", "completed", False, True),
        ("0", "completed", False, False),
        ("1", "running", False, False),
        ("1", "completed", True, False),
    ],
)
def test_review_in_another_worktree_belongs_to_the_lane_that_asked(
    host: _Host, capsys: pytest.CaptureFixture[str], count: str, status: str, advanced: bool, unresolved: bool
) -> None:
    lane = host.lane()
    trial = host.home / "trial"
    git_repository.run_git(host.repo, "worktree", "add", "--detach", str(trial))
    host.review(lane, count=count, status=status, activity=5, cwd=trial)
    if advanced:
        git_repository.run_git(trial, "commit", "--allow-empty", "-m", "指摘を直す")
    found = host.judged(capsys)
    assert {kind: row["session_id"] for kind, row in found.items()} == ({"review_unresolved": lane} if unresolved else {})


def test_managed_workers_of_an_unknown_conversation_are_unconfirmed(
    host: _Host, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    lane = host.lane()
    monkeypatch.setattr(progress_status, "_coordinator", lambda: (None, {}))
    monkeypatch.setattr(progress_evidence, "_managed_workers", lambda: True)
    status = host.status(capsys)
    assert [row["session_id"] for row in status["lanes"]] == [lane]
    assert status["freshness"]["sessions"] == "partial"
    assert any("会話を1つに決められない" in row["reason"] for row in status["unconfirmed"])


@pytest.mark.parametrize(("child", "stalled"), [(None, True), (120, True), (1, False)])
def test_lane_stalls_only_without_activity_below_it(
    host: _Host, capsys: pytest.CaptureFixture[str], child: int | None, stalled: bool
) -> None:
    lane = host.lane(activity=120)
    if child is not None:
        host.add("調べる", None, parent=lane, activity=child, cwd=host.home)
    assert set(host.judged(capsys)) == ({"lane_stalled"} if stalled else set())


def test_ended_lane_waits_for_the_next_worker_until_one_takes_over(host: _Host, capsys: pytest.CaptureFixture[str]) -> None:
    host.lane(status="completed", responses=((1, "実装完了\n報告: /report.json"),), activity=60)
    assert host.judged(capsys)["handoff_pending"]["wi"] == _WI
    host.allocate([_WI], started=_ago(30))
    assert host.judged(capsys) == {}, "使い回す前の割り当てで終わった担当は、新しい割り当てを待たせていない"
    host.allocate([_WI])
    host.lane()
    assert host.judged(capsys) == {}


@pytest.mark.parametrize("observed", [False, True])
def test_reflected_observation_needs_a_worker(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], observed: bool
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _ROOT)
    host = _Host(
        tmp_path,
        monkeypatch,
        {
            "resume": "observe",
            "earliest": _ago(200),
            "deadline": _ago(60),
            "waiting": "none",
            "reflection": {"confirmed_at": _ago(180), "result": "更新の出力の所在とHEAD"},
        },
    )
    if observed:
        host.add(f"{_WI} の反映後の状態を確かめる", None)
    expected = set() if observed else {"observation_unassigned"}
    assert set(host.judged(capsys)) == expected


def test_companions_started_with_the_cli_are_not_running_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    """CLIと同時に始まるMCPサーバーは除き、後から始めたコマンドは残す。  pyfltr: allow-comment"""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        created = psutil.Process(child.pid).create_time()
        assert child.pid in progress_agents.engine_processes((os.getpid(), created - 1))
        assert child.pid not in progress_agents.engine_processes((os.getpid(), created - 3600))
    finally:
        child.kill()
        child.wait()


def test_unreadable_database_is_reported(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _ROOT)
    host = _Host(tmp_path, monkeypatch)
    path = agents_db.database_path()
    path.parent.mkdir(parents=True)
    path.write_text("DBではない" * 200, encoding="utf-8")
    status = host.status(capsys)
    assert status["freshness"]["sessions"] == "partial"
    assert any("担当のDBを読めない" in row["reason"] for row in status["unconfirmed"])
