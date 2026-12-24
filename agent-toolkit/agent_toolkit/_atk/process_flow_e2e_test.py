from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import threading
from typing import Any

import pytest

from agent_toolkit._atk import worktree_usage
from agent_toolkit._atk.run_command import atk_script
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.process_flow_publication_support import _observation_resume as _observation_resume
from agent_toolkit._testing.process_flow_support import _add_awi as _add_awi
from agent_toolkit._testing.process_flow_support import _advance_target as _advance_target
from agent_toolkit._testing.process_flow_support import _candidates as _candidates
from agent_toolkit._testing.process_flow_support import _create_lane as _create_lane
from agent_toolkit._testing.process_flow_support import _Flow as _Flow
from agent_toolkit._testing.process_flow_support import _flow as _flow
from agent_toolkit._testing.process_flow_support import _implement as _implement
from agent_toolkit._testing.process_flow_support import _initial_two_lanes as _initial_two_lanes
from agent_toolkit._testing.process_flow_support import _integrate as _integrate
from agent_toolkit._testing.process_flow_support import _one_lane as _one_lane
from agent_toolkit._testing.process_flow_support import _review as _review
from agent_toolkit._testing.process_flow_support import _state as _state
from agent_toolkit._testing.process_flow_support import _stem as _stem

pytestmark = pytest.mark.timeout(120)


@pytest.mark.cpu_limit(
    3.0, reason="WI投入から割り当て・統合・採否・次の割り当て・縮小までを公開CLIで通す。Linuxの所有CPUの観測は1.5秒。"
)
def test_lane_integration_and_next_assignment(flow: _Flow) -> None:
    first, others = _initial_two_lanes(flow)
    candidates = _candidates(flow, "initial").read_text(encoding="utf-8")
    assert all(wi in candidates for wi in (first, *others))
    record = _create_lane(flow, "lane-01", first)
    waiting = _create_lane(flow, "lane-02", *others)
    assert record["wis"] == [first] and waiting["wis"] == others
    third = _add_awi(flow, "third")
    create = ("lane", "create", "--repo", str(flow.repo), "--base-branch", "main", "--lane", "lane-03", "--wi")
    code, _, err = flow.atk(*create, others[0])
    assert code != 0 and "lane-02" in err, "別のレーンに割り当てたWIは重ねられない"
    code, _, err = flow.atk(*create, third)
    assert code != 0 and "上限2" in err, err
    assert _state(flow, third) == "inbox"
    head = _implement(flow, record, first)
    _review(flow, record, first)

    _advance_target(flow)
    flow.ok("wi", "commit")
    code, result, err = _integrate(flow, record, head)
    assert code == 0, err
    assert result["phase"] == "finalized"
    assert (flow.repo / "src" / "first.py").is_file() and (flow.repo / "README.md").is_file()
    assert _stored(record)["treatments"] == {first: "adopt"}
    assert _state(flow, first) == "adopted"

    added = _create_lane(flow, "lane-01", first, third)
    assert added["reused"] and added["started_wis"] == [third]
    assert _stored(record)["wis"] == [first, third] and _stored(waiting)["wis"] == others

    shrunk = _create_lane(flow, "lane-02", *others[:-1])
    assert shrunk["returned_wis"] == [others[-1]] and _stored(waiting)["wis"] == others[:-1]
    assert _state(flow, others[-1]) == "inbox" and _state(flow, others[0]) == "processing"


def _stored(record: dict[str, Any]) -> dict[str, Any]:
    return json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))


@pytest.mark.cpu_limit(3.0, reason="部分統合・延期adopt・観測の引き渡し・残りの統合・回収を公開CLIで通す。")
def test_partial_integration_observation_handoff_and_delete(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worktree_usage, "process_activity", lambda _worktree: None)
    first, second = (_add_awi(flow, name) for name in ("first", "second"))
    record = _create_lane(flow, "lane-01", first, second)
    head = _implement(flow, record, first)
    _review(flow, record, first)
    _observation_resume(flow, first, head)
    code, result, err = _integrate(flow, record, head)
    assert code == 0 and result["phase"] == "finalized", err
    assert _state(flow, first) == _state(flow, second) == "processing"

    delete = ("lane", "delete", "--lane", "lane-01")
    code, out, err = flow.atk(*delete, "--handoff-observation", first)
    assert code == 1 and not json.loads(out)["removed"], out + err
    assert _stored(record)["wis"] == [second] and _state(flow, first) == "processing"
    head = _implement(flow, record, second)
    _review(flow, record, second)
    code, result, err = _integrate(flow, record, head)
    assert code == 0 and result["phase"] == "finalized", err
    assert json.loads(flow.ok(*delete))["removed"] == ["lane-01"]
    assert _state(flow, second) == "adopted" and _state(flow, first) == "processing"


@pytest.mark.cpu_limit(2.0, reason="一時的なロックの下での統合を公開CLIで通す。")
def test_integration_waits_for_transient_packed_refs_lock(flow: _Flow) -> None:
    first, record, head = _one_lane(flow)
    common = pathlib.Path(git_repository.git_output(flow.repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    lock = common / "packed-refs.lock"
    lock.touch()
    release = threading.Timer(1.5, lock.unlink)
    release.start()
    try:
        code, result, err = _integrate(flow, record, head)
    finally:
        release.join()
    assert code == 0 and result["phase"] == "finalized", err
    assert _stored(record)["treatments"] == {first: "adopt"}


@pytest.mark.cpu_limit(2.0, reason="統合先branchを別のworktreeに持つリポジトリでの統合を公開CLIで通す。")
def test_integration_uses_worktree_with_target_branch(flow: _Flow) -> None:
    first, record, head = _one_lane(flow)
    git_repository.run_git(flow.repo, "switch", "--quiet", "-c", "work")
    target = flow.tmp / "main-worktree"
    git_repository.run_git(flow.repo, "worktree", "add", "--quiet", str(target), "main")
    code, result, err = _integrate(flow, record, head)
    assert code == 0 and result["phase"] == "finalized", err
    assert (target / "src" / "first.py").is_file()
    assert _stored(record)["treatments"] == {first: "adopt"}


@pytest.mark.cpu_limit(2.0, reason="検証の失敗・候補の作り直し・再レビュー・再開を公開CLIで通す。")
def test_restart_review_accepts_candidate_without_previous_merge(flow: _Flow) -> None:
    first, record, head = _one_lane(flow)
    _advance_target(flow)
    ready = flow.tmp / "verification-ready"
    check = [sys.executable, "-c", "import pathlib,sys; sys.exit(0 if pathlib.Path(sys.argv[1]).exists() else 3)", str(ready)]
    code, _, err = _integrate(flow, record, head, check=check)
    assert code != 0 and "verification-0" in err, err
    worktree = pathlib.Path(record["worktree"])
    merged = git_repository.git_output(worktree, "rev-parse", "HEAD")
    assert merged != head

    git_repository.run_git(worktree, "reset", "--quiet", "--hard", head)
    ready.touch()
    code, result, err = _integrate(flow, record, head, "--restart-review", check=check)
    assert code == 0 and result["phase"] == "finalized", err
    assert git_repository.run_git(flow.repo, "merge-base", "--is-ancestor", head, "HEAD").returncode == 0
    assert (flow.repo / "README.md").is_file() and (flow.repo / "src" / "first.py").is_file()
    assert _state(flow, first) == "adopted"
    assert f"対応commit: {head[:7]}" in flow.ok("wi", "show", first, "--skip-pull")


@pytest.mark.cpu_limit(2.0, reason="複数WIの候補から1件の成果を外す再レビューと、最終化の対応を公開CLIで通す。")
def test_restart_review_drops_one_wi_from_multi_wi_candidate(flow: _Flow) -> None:
    first = _add_awi(flow, "first")
    second = _add_awi(flow, "second")
    record = _create_lane(flow, "lane-01", first, second)
    kept = _implement(flow, record, first)
    _review(flow, record, first)
    head = _implement(flow, record, second)
    _review(flow, record, second)
    _advance_target(flow)
    ready = flow.tmp / "verification-ready"
    check = [sys.executable, "-c", "import pathlib,sys; sys.exit(0 if pathlib.Path(sys.argv[1]).exists() else 3)", str(ready)]
    code, _, err = _integrate(flow, record, head, "--adopt", second, check=check)
    assert code != 0 and "verification-0" in err, err
    worktree = pathlib.Path(record["worktree"])
    git_repository.run_git(worktree, "reset", "--quiet", "--hard", kept)
    ready.touch()
    code, _, err = _integrate(flow, record, kept, "--restart-review", check=check)
    assert code != 0 and second in err and "--restart-review" in err, err
    assert not (flow.repo / "src" / f"{_stem(flow, first)}.py").exists()
    code, result, err = _integrate(flow, record, kept, "--restart-review", "--leave", second, check=check)
    assert code == 0 and result["phase"] == "finalized", err
    assert (flow.repo / "src" / f"{_stem(flow, first)}.py").is_file()
    assert not (flow.repo / "src" / f"{_stem(flow, second)}.py").exists()
    assert _state(flow, first) == "adopted" and _state(flow, second) == "processing"


@pytest.mark.skipif(sys.platform == "win32", reason="Gitのhookから統合のプロセスを強制終了する準備がPOSIXのシグナルを使う")
@pytest.mark.cpu_limit(5.0, reason="統合先の更新の直後に別プロセスの統合を強制終了し、同じコマンドで採用まで再開する。")
def test_integration_resumes_after_kill_just_after_target_update(flow: _Flow) -> None:
    first, record, head = _one_lane(flow)
    pid = flow.tmp / "pid"
    hook = flow.repo / ".git" / "hooks" / "post-merge"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\nkill -9 $(cat '{pid}')\n", encoding="utf-8")
    hook.chmod(0o755)
    argv = ("lane", "integrate", "--record", record["record_path"], "--reviewed-head", head)
    with subprocess.Popen(atk_script(*argv, "--run-verification"), stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
        pid.write_text(str(process.pid), encoding="utf-8")
        output, _ = process.communicate(timeout=60)
    hook.unlink()
    assert process.returncode == -9, output
    assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == head
    assert json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))["integration"]["phase"] == "verified"

    code, result, err = _integrate(flow, record, head)
    assert code == 0 and result["phase"] == "finalized", (result, err)
    assert _state(flow, first) == "adopted"


@pytest.mark.cpu_limit(2.0, reason="他レーンによる先行統合の後のマージなしの統合を公開CLIで通す。")
def test_no_merge_after_other_lane_integrated_previous_work(flow: _Flow) -> None:
    first = _add_awi(flow, "first")
    second = _add_awi(flow, "second")
    record = _create_lane(flow, "lane-01", first, second)
    reviewed = _implement(flow, record, first)
    _review(flow, record, first)
    worktree = pathlib.Path(record["worktree"])
    git_repository.run_git(flow.repo, "merge", "--quiet", "--ff-only", reviewed)
    _advance_target(flow)
    git_repository.run_git(worktree, "merge", "--quiet", "--ff-only", "main")
    current = git_repository.git_output(worktree, "rev-parse", "HEAD")
    assert current != reviewed

    unrelated = git_repository.commit_all(flow.repo, "レビューしていない変更")
    code, _, err = _integrate(flow, record, unrelated, "--no-merge")
    assert code != 0, "レビューしていないHEADの記録は止める"
    code, result, err = _integrate(flow, record, reviewed, "--no-merge")
    assert code == 0 and result["phase"] == "finalized", err
    stored = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    assert stored["integration"]["input"]["reviewed_head"] == reviewed
    assert _state(flow, first) == "adopted"


def test_dry_run_reports_opening_when_draft_base_is_stale(flow: _Flow) -> None:
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    (flow.repo / "src" / "model.py").write_text("x = 2\n", encoding="utf-8")
    git_repository.commit_all(flow.repo, "基点より後の変更")
    body = flow.tmp / "draft.md"
    body.write_text(
        "# 下書きの題\n\n冒頭の説明。\n\n## 反映内容と反映先\n\n`src/model.py`を変更する。\n\n## 完成条件\n\n- 変わる\n",
        encoding="utf-8",
    )
    code, out, err = flow.atk(
        "wi",
        "add",
        "--dry-run",
        "--body-file",
        str(body),
        "--source",
        "agent",
        "--target-repo",
        str(flow.repo),
        "--draft-base",
        "main",
        base,
    )
    assert "# 下書きの題" in out, out + err
    assert "src/model.py" in out + err
