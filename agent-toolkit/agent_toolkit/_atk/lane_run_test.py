"""lane-runの工程の順序・停止・再開を、PATHに置いた偽の`claude`で確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import textwrap
import time
from typing import Any

import pytest

from agent_toolkit._atk import lane_integration_steps, lane_records, lane_result, lane_run, merge_queue_settings
from agent_toolkit._atk.loop import supervisor_lines, supervisor_wakes
from agent_toolkit._atk.loop.supervisor_records import PendingItem
from agent_toolkit._atk.run_command import atk_script
from agent_toolkit._common import host_homes, state_paths
from agent_toolkit._common.rejection import Check
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.process_flow_support import (
    _add_awi,
    _advance_target,
    _create_lane,
    _finalization_stopped,
    _Flow,
    _integrate,
    _state,
)
from agent_toolkit._testing.process_flow_support import _flow as _flow

pytestmark = [
    pytest.mark.timeout(120),
    pytest.mark.usefixtures("own_process_tree"),
    pytest.mark.cpu_limit(4.0, reason="WIの投入・レーンの作成・工程・統合・採用を実Gitと公開CLIで通す。"),
]

_FAKE = """\
#!{python}
import json, os, pathlib, signal, subprocess, sys, time

root = pathlib.Path({root!r})
responses = json.loads((root / "responses.json").read_text())
calls = root / "calls.jsonl"
count = len(calls.read_text().splitlines()) if calls.exists() else 0
response = responses[count]
argv = sys.argv[1:]
session = argv[argv.index("--resume" if "--resume" in argv else "--session-id") + 1]
with calls.open("a") as stream:
    record = {{"argv": argv, "prompt": sys.stdin.read(), "cwd": os.getcwd(), "env": dict(os.environ), "session": session}}
    stream.write(json.dumps(record) + "\\n")
if response.get("conversation", True):
    project = pathlib.Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "lane"
    project.mkdir(parents=True, exist_ok=True)
    (project / f"{{session}}.jsonl").touch()
for name, text in response.get("files", {{}}).items():
    path = pathlib.Path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
if response.get("kill"):
    os.kill(os.getppid(), signal.SIGKILL)
    while not (root / "release").exists():
        time.sleep(0.01)
    sys.exit(1)
if response.get("commit"):
    subprocess.run(["git", "add", "-A"], check=True)
    subprocess.run(["git", "commit", "--quiet", "-m", response["commit"]], check=True)
total = 0.5 * sum(json.loads(line)["session"] == session for line in calls.read_text().splitlines())  # 再開した会話は累計になる
print(json.dumps({{"total_cost_usd": total, "session_id": session, "is_error": False, **response["result"]}}))
"""

_BLOCKED_REASON = "agent_toolkit._agents_server.direct_launch_quota.blocked_reason"

_VERIFICATION = textwrap.dedent(
    f"""\
    [tool.agent-toolkit.lane-integration]
    verification = [{json.dumps(sys.executable)}, "-c", "import pathlib; raise SystemExit(pathlib.Path('bad').exists())"]
    """
)


def _answer(text: str, **extra: Any) -> dict[str, Any]:
    return {"result": {"result": text}, **extra}


class _Killed(BaseException):
    pass


@dataclasses.dataclass
class _Lane:
    flow: _Flow
    root: pathlib.Path
    wi: str
    record: dict[str, Any]

    @property
    def worktree(self) -> pathlib.Path:
        return pathlib.Path(self.record["worktree"])

    @property
    def command(self) -> tuple[str, ...]:
        return ("run-script", "lane-run", "--", "--record", self.record["record_path"], "--model")

    def work(self, text: str = "1\n", name: str = "src/first.py", result: str = "試験: first_test.py") -> dict[str, Any]:
        return _answer(result, files={name: text}, commit=f"feat: first\n\nWI: {self.wi}")

    def respond(self, *responses: dict[str, Any]) -> None:
        self.root.joinpath("calls.jsonl").unlink(missing_ok=True)
        self.root.joinpath("responses.json").write_text(json.dumps(responses), encoding="utf-8")

    def calls(self) -> list[dict[str, Any]]:
        path = self.root / "calls.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def run(self, *extra: str, model: str = "opus") -> tuple[int, str]:
        code, out, _err = self.flow.atk(*self.command, model, *extra)
        return code, out

    def data(self) -> dict[str, Any]:
        (path,) = (state_paths.state_dir() / "lane-runs").glob("*/record.json")
        return json.loads(path.read_text(encoding="utf-8"))

    def statuses(self) -> list[tuple[str, str]]:
        return [(step["step"], step["status"]) for step in self.data()["steps"]]


@pytest.fixture(name="lane")
def _lane(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> _Lane:
    root = flow.tmp / "fake"
    (root / "bin").mkdir(parents=True)
    fake = root / "bin" / "claude"
    fake.write_text(_FAKE.format(python=sys.executable, root=str(root)), encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv(host_homes.CLAUDE_CONFIG_DIR_ENV, str(root / "claude"))
    # APIの認証がある起動には、利用枠の保護が働かない。  pyfltr: allow-comment
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    (flow.repo / "pyproject.toml").write_text(_VERIFICATION, encoding="utf-8")
    git_repository.commit_all(flow.repo, "統合の検証を足す")
    wi = _add_awi(flow, "first")
    return _Lane(flow, root, wi, _create_lane(flow, "lane-01", wi))


_WRITE_TOOLS = "Bash,Read,Edit,Write,Skill"
_RESEARCH = _answer("抜粋: src/model.py")
_PASS = _answer("判定: 合格\n直し漏れなし")
_REJECT = _answer("判定: 修正要\n- src/first.py: 値が違う")


def _last(out: str) -> str:
    return out.rstrip("\n").splitlines()[-1]


def _report(out: str) -> lane_result.LaneResult:
    """最後の行が指す報告を読み、スーパーバイザーがその終了を待たずに1回で渡すことも確かめる。  pyfltr: allow-comment"""
    assert _last(out).startswith("報告: ")
    (path,) = supervisor_lines.report_paths(out)
    _assert_urgent(out)
    return lane_result.read_report(pathlib.Path(path))


def _assert_urgent(out: str) -> None:
    body = state_paths.state_dir() / "returned.txt"
    body.parent.mkdir(parents=True, exist_ok=True)
    body.write_text(_last(out), encoding="utf-8")
    item: PendingItem = {"id": "lane-report", "status": "completed", "body": str(body), "queued_at": 0.0}
    assert not supervisor_wakes._can_wait(item, 0.0)


def test_completes_all_steps_and_reports_once(lane: _Lane) -> None:
    flow = lane.flow
    _advance_target(flow)
    warned = "範囲: 2箇所を探し、1箇所を直した\n## 再発防止\n試験を足した\n監視: source=first-check"
    lane.respond(_RESEARCH, lane.work("0\n", result=warned), _REJECT, lane.work("1\n", result="直した"), _PASS)
    code, out = lane.run()
    assert code == 0, out
    report = _report(out)
    assert report.phase == "integrated"
    assert report.treatments == (f"{lane.wi}: 採用",)
    assert report.integrated_head == git_repository.git_output(flow.repo, "rev-parse", "main")
    assert (flow.repo / "src" / "first.py").read_text(encoding="utf-8") == "1\n"
    assert (flow.repo / "README.md").is_file()
    assert _state(flow, lane.wi) == "adopted"
    body = lane_integration_steps.local_wi_text(lane.wi)
    assert "範囲: 2箇所を探し、1箇所を直した" in body and "判定: 合格" in body
    assert re.findall(r"^  (監視: source=.*)$", body, re.MULTILINE) == ["監視: source=first-check"]
    assert "## 再発防止" not in body

    data = lane.data()
    assert data["outcome"] == {"phase": "integrated", "report": _last(out).removeprefix("報告: ")}
    assert [(step["role"], step["model"], step["cost_usd"], step["status"]) for step in data["steps"]] == [
        ("lane-run-read", "haiku", 0.5, "done"),
        ("lane-run-work", "opus", 0.5, "done"),
        ("lane-run-review", "sonnet", 0.5, "done"),
        ("lane-run-fix", "opus", 0.5, "done"),
        ("lane-run-check", "sonnet", 0.5, "done"),
        ("lane-run-integrate", None, None, "done"),
    ]
    assert all(step["head"] and step["ended_at"] and pathlib.Path(step["output"]).is_file() for step in data["steps"])

    read, work, review, fix, check = lane.calls()
    assert work["session"] == fix["session"] and review["session"] == check["session"]
    assert "--resume" in fix["argv"] and "--resume" in check["argv"]
    assert "抜粋: src/model.py" in work["prompt"] and lane.wi in read["prompt"]
    assert "+0" in review["prompt"] and "範囲: 2箇所" in review["prompt"]
    assert "値が違う" in fix["prompt"] and "+1" in check["prompt"]
    for call, tools, budget in zip(
        (read, work, review, fix, check),
        ("Bash,Read", _WRITE_TOOLS, "Bash,Read", _WRITE_TOOLS, "Bash,Read"),
        ("1", "8", "3", "5", "3"),
        strict=True,
    ):
        argv = call["argv"]
        assert argv[argv.index("--tools") + 1] == tools
        assert argv[argv.index("--max-budget-usd") + 1] == budget
        assert argv[argv.index("--setting-sources") + 1] == "project"
        assert argv[argv.index("--allowedTools") + 1] == tools
        assert "--strict-mcp-config" in argv
        assert ("--disable-slash-commands" in argv) == (tools != _WRITE_TOOLS)
        assert {"Bash(git push:*)", "Bash(ssh:*)", "Bash(gh:*)", "Bash(atk:*)"} <= set(argv)
        assert call["cwd"] == lane.record["worktree"]
        assert not {"CLAUDE_CODE_SESSION_ID", lane_records.SESSION_ENV} & set(call["env"])
    assert read["env"]["BASH_MAX_OUTPUT_LENGTH"] == "30000" and work["env"]["BASH_MAX_OUTPUT_LENGTH"] == "10000"

    code, out = lane.run()
    assert code != 0 and _last(out).startswith("続行できない区分: 未起動（統合済み")
    assert len(lane.calls()) == 5


def test_sonnet_gets_one_more_fix_by_opus(lane: _Lane) -> None:
    lane.respond(_RESEARCH, lane.work("0\n"), _REJECT, lane.work("1\n"), _REJECT, lane.work("2\n"), _PASS)
    code, out = lane.run(model="sonnet")
    assert code == 0, out
    assert [step["model"] for step in lane.data()["steps"] if step["step"] in {"work", "fix"}] == ["sonnet", "sonnet", "opus"]


_CHECKED = """\
import pathlib, sys
with pathlib.Path({log!r}).open("a") as stream:
    assert sys.argv[1] == "main", sys.argv
    print(sys.argv[2], file=stream)
value = pathlib.Path("src/first.py").read_text()
print("値:", value)
raise SystemExit(value == "fail\\n" or pathlib.Path("broken").exists())
"""


def _require_verification(lane: _Lane, *, retry_code: int | None = None) -> pathlib.Path:
    """統合の前の検証を定めたプロジェクトにし、検証が受けたOIDの記録先を返す。  pyfltr: allow-comment"""
    log, script = lane.root / "verified.txt", lane.root / "candidate.py"
    script.write_text(_CHECKED.format(log=str(log)), encoding="utf-8")
    verifiers = [sys.executable, str(script), "{target_branch}"]
    policy = f"{_VERIFICATION}[tool.agent-toolkit.lane-run]\nverification = {json.dumps(verifiers)}\n"
    if retry_code is not None:
        policy += f"verification-retry-exit-code = {retry_code}\n"
    (lane.flow.repo / "pyproject.toml").write_text(policy, encoding="utf-8")
    git_repository.commit_all(lane.flow.repo, "統合の前の検証を足す")
    git_repository.run_git(lane.worktree, "merge", "--quiet", "--ff-only", "main")
    return log


@pytest.mark.parametrize(
    ("model", "retry", "status"),
    [("opus", True, 75), ("sonnet", True, 75), ("opus", False, 75), ("opus", False, 2), ("sonnet", False, 3)],
)
def test_pending_verification_retries_the_same_candidate_only_when_configured(
    lane: _Lane, model: str, retry: bool, status: int
) -> None:
    _require_verification(lane, retry_code=75 if retry else None)
    script = lane.root / "candidate.py"
    pending = lane.root / "pending"
    pending.touch()
    script.write_text(
        f"from pathlib import Path\nif Path({str(pending)!r}).exists(): raise SystemExit({status})\n"
        + script.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    lane.respond(_RESEARCH, lane.work(), _PASS if retry else _OVER_BUDGET)
    code, out = lane.run(model=model)
    assert code != 0
    blocker = _report(out).blocker
    assert blocker is not None
    if not retry:
        assert "工程: repair。" in blocker.detail and len(lane.calls()) == 3
        return
    assert "工程: verify。" in blocker.detail and "同じHEAD" in blocker.detail
    assert len(lane.calls()) == 2 and lane.statuses()[-1] == ("verify", "failed")
    pending.unlink()
    code, out = lane.run(model=model)
    assert code == 0, out
    assert len(lane.calls()) == 3 and ("repair", "done") not in lane.statuses()


def test_required_verification_is_repaired_before_review(lane: _Lane) -> None:
    log = _require_verification(lane)
    base = git_repository.git_output(lane.flow.repo, "rev-parse", "HEAD")
    _advance_target(lane.flow)
    target = git_repository.git_output(lane.flow.repo, "rev-parse", "HEAD")
    lane.respond(_RESEARCH, lane.work("fail\n"), _OVER_BUDGET, lane.work("0\n"), _REJECT, lane.work("1\n"), _PASS)
    code, out = lane.run()
    assert code != 0
    report = _report(out)
    assert report.blocker is not None and "工程: repair。" in report.blocker.detail
    code, out = lane.run()
    assert code == 0, out
    assert lane.statuses() == [
        *(
            ("read", "done"),
            ("work", "done"),
            ("verify", "failed"),
            ("repair", "failed"),
            ("repair", "done"),
            ("verify", "done"),
        ),
        *(("review", "done"), ("fix", "done"), ("verify", "done"), ("check", "done"), ("integrate", "done")),
    ]
    _read, work, stopped, repair, review, *_rest = lane.calls()
    assert work["session"] == stopped["session"] == repair["session"]
    assert "値: fail" in stopped["prompt"] and "値: fail" in repair["prompt"]
    assert "+0" in review["prompt"] and "このHEADで成功した" in review["prompt"]
    # 統合先を取り込んだ候補も、統合の前に検証する。  pyfltr: allow-comment
    assert log.read_text(encoding="utf-8").splitlines() == [base, base, base, target]


_IN_TURN = """\
import pathlib, subprocess, sys
advanced = pathlib.Path({advanced!r})
if not advanced.exists():
    # 順番を待つ間に、前のレーンが統合先へ入る。
    advanced.touch()
    subprocess.run(["git", "commit", "--quiet", "--allow-empty", "-m", "前のレーン"], cwd={repo!r}, check=True)
    raise SystemExit(75)
with pathlib.Path({log!r}).open("a") as stream:
    print("integration", sys.argv[1], file=stream)
"""


def test_integration_verification_waits_for_its_turn_and_takes_in_the_advanced_target(lane: _Lane) -> None:
    log, script = lane.root / "stages.txt", lane.root / "integration.py"
    script.write_text(
        _IN_TURN.format(advanced=str(lane.root / "advanced"), repo=str(lane.flow.repo), log=str(log)), encoding="utf-8"
    )
    review = [sys.executable, "-c", f"import pathlib; pathlib.Path({str(log)!r}).open('a').write('review\\n')"]
    policy = (
        f"{_VERIFICATION}[tool.agent-toolkit.lane-run]\nverification = {json.dumps(review)}\n"
        f"integration-verification = {json.dumps([sys.executable, str(script)])}\nverification-retry-exit-code = 75\n"
    )
    (lane.flow.repo / "pyproject.toml").write_text(policy, encoding="utf-8")
    git_repository.commit_all(lane.flow.repo, "統合の時だけの検証を足す")
    git_repository.run_git(lane.worktree, "merge", "--quiet", "--ff-only", "main")
    lane.respond(_RESEARCH, lane.work(), _PASS)
    code, out = lane.run()
    assert code == 0, out
    preceding = git_repository.git_output(lane.flow.repo, "log", "--format=%H", "--grep=前のレーン")
    assert log.read_text(encoding="utf-8").splitlines() == ["review", f"integration {preceding}"]


def test_failure_after_merging_the_target_is_never_repaired(lane: _Lane) -> None:
    """取り込み後の失敗を再開で直すと、レビューしていない変更が統合される。  pyfltr: allow-comment"""
    _require_verification(lane)
    broken = lane.flow.repo / "broken"
    broken.write_text("1", encoding="utf-8")
    git_repository.commit_all(lane.flow.repo, "取り込むと検証が失敗する変更")
    lane.respond(_RESEARCH, lane.work(), _PASS)
    for _ in range(2):
        code, out = lane.run()
        report = _report(out)
        assert code != 0 and report.blocker is not None
        assert "工程: integrate。" in report.blocker.detail and "取り込んだ後の検証が失敗" in report.blocker.detail
        assert len(lane.calls()) == 3
    broken.unlink()
    git_repository.commit_all(lane.flow.repo, "統合先を直す")
    code, out = lane.run()
    assert code == 0, out
    assert len(lane.calls()) == 3


def test_fix_stopped_after_its_commit_continues_the_fix(lane: _Lane) -> None:
    """合格済みの実装を検証し直すと、直しの途中の状態を別の直しで上書きする。  pyfltr: allow-comment"""
    _require_verification(lane)
    stopped = lane.work("fail\n") | _OVER_BUDGET
    lane.respond(_RESEARCH, lane.work("0\n"), _REJECT, stopped, lane.work("1\n"), _PASS)
    code, out = lane.run()
    assert code != 0 and "工程: fix。" in str(_report(out).blocker)
    code, out = lane.run()
    assert code == 0, out
    assert lane.statuses() == [
        *(("read", "done"), ("work", "done"), ("verify", "done"), ("review", "done"), ("fix", "failed")),
        *(("fix", "done"), ("verify", "done"), ("check", "done"), ("integrate", "done")),
    ]


def test_verification_failing_after_repair_is_reported(lane: _Lane) -> None:
    _require_verification(lane)
    lane.respond(
        _RESEARCH, lane.work("fail\n"), _answer("直した", files={"src/other.py": "1\n"}, commit=f"fix: a\n\nWI: {lane.wi}")
    )
    code, out = lane.run()
    assert code != 0
    report = _report(out)
    assert report.blocker is not None and "工程: verify。" in report.blocker.detail and "値: fail" in report.blocker.detail
    assert len(lane.calls()) == 3


def _refuse_dirty(lane: _Lane, _monkeypatch: pytest.MonkeyPatch) -> None:
    (lane.worktree / "left.txt").write_text("残り", encoding="utf-8")


def _refuse_second(lane: _Lane, _monkeypatch: pytest.MonkeyPatch) -> None:
    second = _add_awi(lane.flow, "second")
    _create_lane(lane.flow, "lane-01", lane.wi, second)


def _refuse_merge(lane: _Lane, monkeypatch: pytest.MonkeyPatch) -> None:
    text = lane_integration_steps.local_wi_text(lane.wi)
    merged = text.replace("---\n", "---\nmerge_branch: feat/x\n", 1)
    monkeypatch.setattr(lane_integration_steps, "local_wi_text", lambda _name: merged)


def _refuse_followup(lane: _Lane, monkeypatch: pytest.MonkeyPatch) -> None:
    text = lane_integration_steps.local_wi_text(lane.wi)
    followup = re.sub("(?m)^source: .*$", "source: periodic-followup", text, count=1)
    monkeypatch.setattr(lane_integration_steps, "local_wi_text", lambda _name: followup)


def _refuse_quota(_lane_value: _Lane, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_BLOCKED_REASON, lambda _engine, **_kwargs: "週次枠\n次の操作: 待つ")


def _refuse_integrated(lane: _Lane, _monkeypatch: pytest.MonkeyPatch) -> None:
    _finish_by_exec(lane)


def _refuse_elsewhere(_lane_value: _Lane, monkeypatch: pytest.MonkeyPatch) -> None:
    """公開担当が別の場所のリポジトリでは、統合の直前で止まる前に断る。  pyfltr: allow-comment"""
    monkeypatch.setattr(lane_run.git_remote, "resolve_repo_identifier", lambda _path: "github.com/example/app")
    monkeypatch.setattr(lane_run.publisher_gate, "can_publish", lambda repo: repo != "github.com/example/app")


def _refuse_queue(_lane_value: _Lane, monkeypatch: pytest.MonkeyPatch) -> None:
    """列が統合するリポジトリでも、統合の直前で止まる前に断る。  pyfltr: allow-comment"""
    config = merge_queue_settings.Settings(["check"], "guide.md")
    monkeypatch.setattr(lane_run.lane_merge_queue, "settings", lambda _tree, _commit: config)


@pytest.mark.parametrize(
    ("prepare", "reason"),
    [
        (_refuse_dirty, "未commitの変更"),
        (_refuse_second, "1件でない（2件）"),
        (_refuse_merge, "lane-runの対象外"),
        (_refuse_followup, "execで担当を起動する"),
        (_refuse_quota, "週次枠 次の操作: 待つ"),
        (_refuse_integrated, "統合済み"),
        (_refuse_elsewhere, "公開担当は別の場所"),
        (_refuse_queue, "列（マージキュー）が統合先へ入れる"),
    ],
)
def test_refuses_to_start(lane: _Lane, monkeypatch: pytest.MonkeyPatch, prepare: Any, reason: str) -> None:
    prepare(lane, monkeypatch)
    lane.respond()
    code, out = lane.run()
    assert code != 0
    assert re.fullmatch(rf"続行できない区分: 未起動（.*{re.escape(reason)}.*）", out.strip())
    _assert_urgent(out)
    assert not lane.calls()


def _finish_by_exec(lane: _Lane) -> None:
    """既存のレーン担当が、同じ所有登録で残りを直して統合する。  pyfltr: allow-comment"""
    worktree = lane.worktree
    git_repository.run_git(worktree, "merge", "--quiet", "--no-edit", "-X", "theirs", "main")
    (worktree / "bad").unlink(missing_ok=True)
    (worktree / "exec.txt").write_text("引き継いだ", encoding="utf-8")
    git_repository.run_git(worktree, "add", "-A")
    git_repository.run_git(worktree, "commit", "--quiet", "-m", f"fix: exec\n\nWI: {lane.wi}")
    head = git_repository.git_output(worktree, "rev-parse", "HEAD")
    code, result, err = _integrate(lane.flow, lane.record, head)
    assert code == 0 and result["phase"] == "finalized", err
    assert _state(lane.flow, lane.wi) == "adopted"


def _conflict(lane: _Lane) -> None:
    path = lane.flow.repo / "src" / "first.py"
    path.write_text("先行\n", encoding="utf-8")
    git_repository.commit_all(lane.flow.repo, "他レーンの先行統合")


_OVER_BUDGET = {"result": {"subtype": "error_max_budget_usd", "is_error": True}}


@pytest.mark.parametrize(
    ("case", "step", "kind", "reason"),
    [
        ("question", "work", "question", "続行できない: 判断が要る"),
        ("rejected", "check", "other", "修正要が残った"),
        ("budget", "review", "other", "費用の上限（3ドル）に達した"),
        ("limit", "review", "environment", "usage limit"),
        ("quota", "work", "environment", "週次枠"),
        ("conflict", "integrate", "conflict", "src/first.py"),
        ("verification", "integrate", "other", "verification-project"),
    ],
)
def test_blocked_is_reported_and_lane_can_continue(
    lane: _Lane, monkeypatch: pytest.MonkeyPatch, case: str, step: str, kind: str, reason: str
) -> None:
    responses: dict[str, list[dict[str, Any]]] = {
        "question": [_RESEARCH, _answer("続行できない: 判断が要る", files={"src/first.py": "途中\n"})],
        "rejected": [_RESEARCH, lane.work("0\n"), _REJECT, lane.work("1\n"), _REJECT],
        "budget": [_RESEARCH, lane.work(), _OVER_BUDGET],
        "limit": [_RESEARCH, lane.work(), {"result": {"result": "usage limit reached", "is_error": True}}],
        "quota": [_RESEARCH],
        "conflict": [_RESEARCH, lane.work(), _PASS],
        "verification": [_RESEARCH, lane.work(name="bad"), _PASS],
    }
    if case == "conflict":
        _conflict(lane)
    if case == "quota":
        answers = iter([None, "週次枠"])
        monkeypatch.setattr(_BLOCKED_REASON, lambda _engine, **_kwargs: next(answers))
    lane.respond(*responses[case])
    code, out = lane.run()
    assert code != 0
    report = _report(out)
    assert report.phase == "blocked" and report.blocker is not None
    assert report.blocker.kind == kind and reason in report.blocker.detail and f"工程: {step}。" in report.blocker.detail
    assert str(state_paths.state_dir() / "lane-runs") in report.blocker.detail
    assert len(lane.calls()) == len(responses[case])
    assert _state(lane.flow, lane.wi) == "processing"
    if case == "question":
        assert (lane.worktree / "src" / "first.py").read_text(encoding="utf-8") == "途中\n"
        git_repository.commit_all(lane.worktree, "途中")
    _finish_by_exec(lane)


def test_target_advanced_during_verification_is_merged_in_the_same_run(lane: _Lane) -> None:
    repo, pending = lane.flow.repo, lane.root / "advance"
    script = lane.root / "verify.py"
    script.write_text(
        textwrap.dedent(
            f"""\
            import pathlib, subprocess

            pending = pathlib.Path({str(pending)!r})
            if pending.exists():
                pending.unlink()
                pathlib.Path({str(repo / "other.txt")!r}).write_text("other")
                subprocess.run(["git", "-C", {str(repo)!r}, "add", "other.txt"], check=True)
                subprocess.run(["git", "-C", {str(repo)!r}, "commit", "--quiet", "-m", "other"], check=True)
            """
        ),
        encoding="utf-8",
    )
    policy = f"[tool.agent-toolkit.lane-integration]\nverification = {json.dumps([sys.executable, str(script)])}\n"
    listed = lane.root / "listed"
    lister = [sys.executable, "-c", f"import pathlib; pathlib.Path({str(listed)!r}).touch(); print('[]')"]
    policy += f"[tool.agent-toolkit.lane-integration-checks]\nlist = {json.dumps(lister)}\n"
    (repo / "pyproject.toml").write_text(policy, encoding="utf-8")
    git_repository.commit_all(repo, "検証中に他レーンの統合が入る")
    pending.touch()
    lane.respond(_RESEARCH, lane.work(), _PASS)
    code, out = lane.run()
    assert code == 0, out
    assert not pending.exists()
    assert not listed.exists(), "使わない検査名の一覧は取得しない"
    assert _report(out).phase == "integrated"
    assert out.count("報告: ") == 1
    assert (repo / "other.txt").is_file() and (repo / "src" / "first.py").is_file()
    assert lane.statuses() == [(step, "done") for step in ("read", "work", "review", "integrate")]
    assert _state(lane.flow, lane.wi) == "adopted"


def test_target_advanced_during_the_own_verification_is_merged_in_the_same_run(lane: _Lane) -> None:
    """`lane-run`自身の検証中に統合先が進むと、`atk lane submit`の検証中とは別の検査が拒否する。  pyfltr: allow-comment"""
    log = _require_verification(lane)
    repo, remaining = lane.flow.repo, lane.root / "remaining"
    script = lane.root / "candidate.py"
    advance = textwrap.dedent(
        f"""\
        import pathlib, subprocess
        remaining = pathlib.Path({str(remaining)!r})
        if count := int(remaining.read_text()):
            remaining.write_text(str(count - 1))
            pathlib.Path({str(repo)!r}, f"other{{count}}.txt").write_text("other")
            subprocess.run(["git", "-C", {str(repo)!r}, "add", "-A"], check=True)
            subprocess.run(["git", "-C", {str(repo)!r}, "commit", "--quiet", "-m", "other"], check=True)
        """
    )
    script.write_text(advance + script.read_text(encoding="utf-8"), encoding="utf-8")
    # 1回目は実装の検証、2回目は統合先を取り込んだ候補の検証で進む。  pyfltr: allow-comment
    remaining.write_text("2", encoding="utf-8")
    lane.respond(_RESEARCH, lane.work(), _PASS)
    code, out = lane.run()
    assert code == 0, out
    assert _report(out).phase == "integrated" and len(lane.calls()) == 3
    assert all((repo / name).is_file() for name in ("other1.txt", "other2.txt", "src/first.py"))
    # 統合する内容は、最後に進んだ統合先を取り込んだ候補で検証済みである。  pyfltr: allow-comment
    assert len(log.read_text(encoding="utf-8").splitlines()) == 3
    assert lane.statuses()[-1] == ("integrate", "done")


def test_missing_trailer_stops_before_review_and_is_resumed_with_the_reason(lane: _Lane) -> None:
    """`WI:`の行が最後の段落にないcommitは統合できないため、レビューの費用を払う前に止める。  pyfltr: allow-comment"""
    apart = lane.work() | {"commit": f"feat: first\n\nWI: {lane.wi}\n\nCo-Authored-By: a <a@example.test>"}
    lane.respond(_RESEARCH, apart, lane.work("2\n"), _PASS)
    code, out = lane.run()
    assert code != 0 and _report(out).phase == "blocked"
    assert lane.statuses() == [("read", "done"), ("work", "failed")]
    code, out = lane.run()
    assert code == 0, out
    resumed = lane.calls()[2]
    assert "--resume" in resumed["argv"] and "最後の段落に" in resumed["prompt"]


def test_unavailable_required_skill_hands_over_only_the_commit(lane: _Lane) -> None:
    """commitのhookが求めるスキルを起動できない時は、長い出力の前に、commitだけを渡す操作を示す。  pyfltr: allow-comment"""
    stopped = _answer(f"続行できない: 必須スキル起動不能\n{'hookの出力 ' * 600}", files={"src/first.py": "1\n"})
    lane.respond(_RESEARCH, stopped, _answer("commit済み"), _PASS)
    code, out = lane.run()
    assert code != 0
    blocker = _report(out).blocker
    assert blocker is not None and blocker.kind == "environment"
    guidance = blocker.detail.split("工程: work。")[0]
    assert guidance.startswith("commitを拒否したhookの必須スキルを")
    for expected in ("agents_serverでexecuteの担当", str(lane.worktree), f"`WI: {lane.wi}`", "lane-runを再実行する"):
        assert expected in guidance
    assert (lane.worktree / "src" / "first.py").read_text(encoding="utf-8") == "1\n"
    git_repository.commit_all(lane.worktree, f"feat: first\n\nWI: {lane.wi}")
    code, out = lane.run()
    assert code == 0, out
    assert _state(lane.flow, lane.wi) == "adopted"


def test_quota_override_is_recorded(lane: _Lane, monkeypatch: pytest.MonkeyPatch) -> None:
    # 理由を渡した起動は、仕上げる起動として尽きる見込みでは止まらない（上限到達だけで止まる）。  pyfltr: allow-comment
    monkeypatch.setattr(_BLOCKED_REASON, lambda _engine, *, finishing=False, **_kwargs: None if finishing else "週次枠")
    lane.respond(_RESEARCH, lane.work(), _PASS)
    code, out = lane.run("--quota-override", "仕上げる")
    assert code == 0, out
    assert lane.data()["quota_overrides"] == ["仕上げる"]


@pytest.mark.parametrize("reached", [False, True])
def test_quota_refusal_offers_the_override_only_when_it_works(
    lane: _Lane, monkeypatch: pytest.MonkeyPatch, reached: bool
) -> None:
    shared = "次の操作: 枠のリセット後に同じ入口で起動し直す。agents_serverが新規起動を止めている間は、直接起動で枠を使わない。"
    monkeypatch.setattr(
        _BLOCKED_REASON,
        lambda _engine, *, finishing=False, **_kwargs: f"週の使用率が高い\n{shared}" if reached or not finishing else None,
    )
    lane.respond()
    code, out = lane.run()
    refusal = _last(out)
    assert code != 0 and refusal.startswith("続行できない区分: 未起動（") and "週の使用率が高い" in refusal
    waiting = ("動かせない制約", "リセット後に同じ入口で起動し直す", "直接起動で枠を使わない")
    if reached:
        assert "--quota-override" not in refusal and all(text in refusal for text in waiting)
    else:
        assert "`--quota-override <理由>`を付けて再実行する" in refusal and "新しい作業は枠のリセット後" in refusal
        assert not any(text in refusal for text in waiting)
    assert not lane.calls()


_STEPS = ("read", "work", "review", "fix", "check")


@pytest.mark.skipif(os.name != "posix", reason="SIGKILLとロックの引き継ぎはPOSIXで確かめる")
@pytest.mark.parametrize(("killed", "conversation"), [*((step, True) for step in _STEPS), ("work", False), ("fix", False)])
def test_killed_step_continues_without_repeating(lane: _Lane, killed: str, conversation: bool) -> None:
    responses = [_RESEARCH, lane.work("0\n"), _REJECT, lane.work("1\n"), _PASS]
    index = _STEPS.index(killed)
    writes = killed in {"work", "fix"}
    stop = {"kill": True, "conversation": conversation, "files": {"src/left.py": "途中\n"} if writes else {}}
    if killed == "fix" and not conversation:
        responses[1]["conversation"] = False
    lane.respond(*responses[:index], stop, *responses[index:])
    argv = atk_script(*lane.command, "opus")
    completed = subprocess.run(argv, capture_output=True, check=False)
    assert completed.returncode == -signal.SIGKILL, completed.stderr
    assert lane.statuses()[-1] == (killed, "running")

    # 本体だけが止まり工程の子が残る間は、同じ作業ツリーへ2つ目を起動しない。  pyfltr: allow-comment
    code, out = lane.run()
    assert code != 0 and _last(out) == f"続行できない区分: 未起動（同じ登録で実行中 {Check.OWNER}）"
    (lane.root / "release").touch()
    deadline = time.monotonic() + 30
    while "実行中" in (result := lane.run())[1]:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    code, out = result
    assert code == 0, out
    assert _report(out).phase == "integrated"
    done = [(step, "done") for step in (*_STEPS, "integrate")]
    assert lane.statuses() == [*done[:index], (killed, "failed"), *done[index:]]
    stopped, resumed = lane.calls()[index : index + 2]
    if writes:
        assert (lane.flow.repo / "src" / "left.py").read_text(encoding="utf-8") == "途中\n"
        assert (stopped["session"] == resumed["session"]) is conversation
        assert "途中で止まった" in resumed["prompt"]
        assert ("抜粋: src/model.py" in resumed["prompt"]) is not conversation
    elif killed != "check":
        assert stopped["session"] != resumed["session"]


def test_an_integration_past_the_target_update_finishes_after_the_publisher_moved(
    lane: _Lane, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane.respond(_RESEARCH, lane.work(), _PASS)

    def atk(_run: Any, *arguments: str) -> str:
        with _finalization_stopped(monkeypatch, lane.wi):
            code, _, err = lane.flow.atk(*arguments, "--lane", "lane-01")
        assert code == 2, err
        raise _Killed

    with monkeypatch.context() as patch:
        patch.setattr(lane_run._Run, "atk", atk)
        with pytest.raises(_Killed):
            lane.run()
    assert (lane.flow.repo / "src" / "first.py").is_file() and _state(lane.flow, lane.wi) == "processing"
    _refuse_elsewhere(lane, monkeypatch)
    code, out = lane.run()
    assert code == 0 and _report(out).phase == "integrated", out
    assert _state(lane.flow, lane.wi) == "adopted"


@pytest.mark.parametrize("point", ["before", "after"])
def test_killed_integration_continues(lane: _Lane, monkeypatch: pytest.MonkeyPatch, point: str) -> None:
    _advance_target(lane.flow)
    lane.respond(_RESEARCH, lane.work(), _PASS)
    original = lane_run._Run.atk

    def atk(run: Any, *arguments: str) -> str:
        if "--run-verification" not in arguments:
            return original(run, *arguments)
        if point == "after":
            original(run, *arguments)
        raise _Killed

    with monkeypatch.context() as patch:
        patch.setattr(lane_run._Run, "atk", atk)
        with pytest.raises(_Killed):
            lane.run()
    assert lane.statuses()[-1] == ("integrate", "running")
    code, out = lane.run()
    assert code == 0, out
    assert _report(out).phase == "integrated"
    assert len(lane.calls()) == 3
    assert _state(lane.flow, lane.wi) == "adopted"


def test_expired_runs_are_removed(lane: _Lane) -> None:
    root = state_paths.state_dir() / "lane-runs"
    for name, days in (("expired", 31), ("kept", 29)):
        path = root / name / "record.json"
        path.parent.mkdir(parents=True)
        path.write_text("{}", encoding="utf-8")
        stamp = time.time() - days * 24 * 60 * 60
        os.utime(path, (stamp, stamp))
    _refuse_dirty(lane, pytest.MonkeyPatch())
    lane.run()
    assert not (root / "expired").exists() and (root / "kept").exists()
