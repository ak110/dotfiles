"""候補の一覧からレーンの統合・採否・次の割り当てまでを、公開CLIだけでつないで通す。

前の段のコマンドが作った出力（候補の一覧、所有登録、レビュー表、WIの状態）をそのまま次の段へ渡し、
段どうしの受け渡しの食い違いを統合の前に検出する。段ごとの分岐の網羅は各モジュールの試験が持つ。
2026-12-01に巡回を止めた事例を回帰の入力にし、未修正の事例は担当のAWIが直すまで`xfail(strict=True)`で置く。
WIの背景同期は個別の試験で扱い、この通し試験では公開CLIの明示同期で送り先を更新する。
実Gitとシェルスクリプトの起動を含むため、CIのLinuxのpytestジョブで実行する（Windowsの試験ジョブは`windows`マーカーだけを選ぶ）。
pyfltr: allow-comment
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import threading
from typing import Any

import pytest

from agent_toolkit._atk import lane_activity, lane_integration_steps
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.process_flow_publication_support import _observation_resume as _observation_resume
from agent_toolkit._testing.process_flow_support import _add_awi as _add_awi
from agent_toolkit._testing.process_flow_support import _adopt as _adopt
from agent_toolkit._testing.process_flow_support import _advance_target as _advance_target
from agent_toolkit._testing.process_flow_support import _candidates as _candidates
from agent_toolkit._testing.process_flow_support import _create_lane as _create_lane
from agent_toolkit._testing.process_flow_support import _fill as _fill
from agent_toolkit._testing.process_flow_support import _Flow as _Flow
from agent_toolkit._testing.process_flow_support import _flow as _flow
from agent_toolkit._testing.process_flow_support import _help_lines as _help_lines
from agent_toolkit._testing.process_flow_support import _implement as _implement
from agent_toolkit._testing.process_flow_support import _initial_two_lanes as _initial_two_lanes
from agent_toolkit._testing.process_flow_support import _integrate as _integrate
from agent_toolkit._testing.process_flow_support import _manifest as _manifest
from agent_toolkit._testing.process_flow_support import _one_lane as _one_lane
from agent_toolkit._testing.process_flow_support import _review as _review
from agent_toolkit._testing.process_flow_support import _state as _state
from agent_toolkit._testing.process_flow_support import _stem as _stem

# 実Gitとprivate-notesの送信、統合の子プロセスを段ごとに動かすため、既定の10秒では-n 2の並列で足りない。  pyfltr: allow-comment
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

    # 統合先が前進した場合: 他レーンの先行統合をmergeして検証し、最終化でWIを採用する。  pyfltr: allow-comment
    _advance_target(flow)
    manifest = _manifest(flow, [{"name": first, "commands": [_adopt(flow, first, head)]}])
    flow.ok("wi", "commit")
    code, result, err = _integrate(flow, record, head, manifest)
    assert code == 0, err
    assert result["phase"] == "finalized"
    assert (flow.repo / "src" / "first.py").is_file() and (flow.repo / "README.md").is_file()
    assert _stored(record)["processed_wis"] == [first]
    assert _state(flow, first) == "adopted"

    # 20261201-153138-001: 統合を終えたlane-01へ次のWIを合流させる。  pyfltr: allow-comment
    # 稼働中のlane-02と合わせて上限に達していても止めない。  pyfltr: allow-comment
    added = _create_lane(flow, "lane-01", first, third)
    assert added["reused"] and added["started_wis"] == [third]
    assert _stored(record)["wis"] == [first, third] and _stored(waiting)["wis"] == others

    # 並べなかったWIは割当から外れ、別のレーンで始められるinboxへ戻る。  pyfltr: allow-comment
    shrunk = _create_lane(flow, "lane-02", *others[:-1])
    assert shrunk["returned_wis"] == [others[-1]] and _stored(waiting)["wis"] == others[:-1]
    assert _state(flow, others[-1]) == "inbox" and _state(flow, others[0]) == "processing"


def _stored(record: dict[str, Any]) -> dict[str, Any]:
    return json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))


def test_lane_preflight_reports_independent_manifest_issues(flow: _Flow) -> None:
    wi, record, head = _one_lane(flow)
    _advance_target(flow)
    manifest = _manifest(
        flow,
        [{"name": wi, "commands": [_adopt(flow, wi, head)]}],
        plans=[{"name": "saved.md", "commands": []}],
        verification=[],
        verification_timeout=-1,
    )
    notes_head = git_repository.git_output(flow.notes, "rev-parse", "HEAD")
    target_head = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    code, out, err = _integrate(flow, record, head, manifest)
    assert code != 0 and not out
    for field in ("verification_timeout", "保存済み計画の所在をsaved", "merge後の検証argvがmanifestに無い"):
        assert field in err
    assert git_repository.git_output(flow.notes, "rev-parse", "HEAD") == notes_head
    assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == target_head


@pytest.mark.cpu_limit(2.0, reason="3件の割当の統合と採否までを公開CLIで通す。")
def test_integration_manifest_example_from_help_is_accepted(flow: _Flow) -> None:
    """`atk lane integrate --help`の入力の例を実値で埋めると、採用・不採用・未完の3件をそのまま処置できる。

    20261222-114312-004: レビュー済みHEADを全件へ渡す例が、他のWIのcommitを対応commitに残した。  pyfltr: allow-comment
    """
    first, rejected, unfinished = (_add_awi(flow, name) for name in ("first", "rejected", "unfinished"))
    record = _create_lane(flow, "lane-01", first, rejected, unfinished)
    commits = {wi: _implement(flow, record, wi) for wi in (first, rejected)}
    _review(flow, record, first)
    [example] = [line for line in _help_lines(flow, "lane", "integrate") if line.startswith('{"wis"')]
    values = {"<WI1>": first, "<WI2>": rejected, "<WI3>": unfinished, "<根拠>": "検収した", "<理由>": "効果がない"}

    def concrete(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: concrete(item) for key, item in value.items()}
        if isinstance(value, list) and value[:1] == ["atk"]:
            return lane_integration_steps.atk_script(*concrete(value[1:]))
        if isinstance(value, list):
            return [concrete(item) for item in value]
        return _fill(value, values)

    manifest = flow.tmp / "integration.json"
    manifest.write_text(json.dumps(concrete(json.loads(example))), encoding="utf-8")
    code, result, err = _integrate(flow, record, commits[rejected], manifest)
    assert code == 0 and result["phase"] == "finalized", err
    states = {wi: _state(flow, wi) for wi in (first, rejected, unfinished)}
    assert states == {first: "adopted", rejected: "rejected", unfinished: "processing"}
    shown = flow.ok("wi", "show", first, "--skip-pull")
    recorded = {
        wi: git_repository.git_output(flow.repo, "rev-parse", "--short", commit) in shown for wi, commit in commits.items()
    }
    assert recorded == {first: True, rejected: False}, shown


@pytest.mark.cpu_limit(3.0, reason="部分統合・延期adopt・観測の引き渡し・残りの統合・回収を公開CLIで通す。")
def test_partial_integration_observation_handoff_and_delete(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lane_activity, "process_activity", lambda _worktree: None)
    first, second = (_add_awi(flow, name) for name in ("first", "second"))
    record = _create_lane(flow, "lane-01", first, second)
    head = _implement(flow, record, first)
    _review(flow, record, first)
    # 公開後の観測まで採否を延期し、未着手のWIはレーンに残して、終えた成果だけを統合する。  pyfltr: allow-comment
    _observation_resume(flow, first, head)
    rows: list[dict[str, Any]] = [{"name": first, "commands": []}, {"name": second, "commands": []}]
    code, result, err = _integrate(flow, record, head, _manifest(flow, rows, processed_wis=[]))
    assert code == 0 and result["phase"] == "finalized", err
    assert _state(flow, first) == _state(flow, second) == "processing"

    # 観測を引き渡したWIは割当から外れ、残りのWIのためにレーンを保つ。  pyfltr: allow-comment
    delete = ("lane", "delete", "--lane", "lane-01")
    code, out, err = flow.atk(*delete, "--handoff-observation", first)
    assert code == 1 and not json.loads(out)["removed"], out + err
    assert _stored(record)["wis"] == [second] and _state(flow, first) == "processing"
    head = _implement(flow, record, second)
    _review(flow, record, second)
    manifest = _manifest(flow, [{"name": second, "commands": [_adopt(flow, second, head)]}])
    code, result, err = _integrate(flow, record, head, manifest)
    assert code == 0 and result["phase"] == "finalized", err
    assert json.loads(flow.ok(*delete))["removed"] == ["lane-01"]
    assert _state(flow, second) == "adopted" and _state(flow, first) == "processing"


@pytest.mark.cpu_limit(2.0, reason="統合の中断と世代交代の後の再開を公開CLIで通す。")
def test_integration_resumes_after_generation_change(flow: _Flow) -> None:
    first, record, head = _one_lane(flow)
    # レーン担当が配布物の`<plugin root>/scripts/atk`で終了の操作を組む。この配布物は世代交代で消える。  pyfltr: allow-comment
    generation = flow.tmp / "generation-old"
    launcher = generation / "scripts" / "atk"
    launcher.parent.mkdir(parents=True)
    launcher.write_text(
        "#!/bin/sh\nexec " + " ".join(f"'{part}'" for part in lane_integration_steps.atk_script()) + ' "$@"\n',
        encoding="utf-8",
    )
    launcher.chmod(0o755)
    # Git統合の後、最終化の途中で統合が止まる（計画の保存の失敗を代わりに使う）。  pyfltr: allow-comment
    resumed = flow.tmp / "resumed"
    plan_step = [
        sys.executable,
        "-c",
        "import pathlib,sys; sys.exit(0 if pathlib.Path(sys.argv[1]).exists() else 3)",
        str(resumed),
    ]
    manifest = _manifest(flow, [{"name": first, "commands": [_adopt(flow, first, head, [str(launcher)])]}])
    value = json.loads(manifest.read_text(encoding="utf-8"))
    value["plans"] = [{"name": "plan.md", "commands": [plan_step]}]
    manifest.write_text(json.dumps(value), encoding="utf-8")
    code, _, err = _integrate(flow, record, head, manifest)
    assert code != 0, err
    assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == head

    for path in sorted(generation.rglob("*"), reverse=True):
        path.rmdir() if path.is_dir() else path.unlink()
    generation.rmdir()
    resumed.touch()
    code, result, err = _integrate(flow, record, head, manifest)
    assert code == 0 and result["phase"] == "finalized", err
    assert _state(flow, first) == "adopted"
    assert _stored(record)["processed_wis"] == [first]


@pytest.mark.cpu_limit(2.0, reason="一時的なロックの下での統合を公開CLIで通す。")
def test_integration_waits_for_transient_packed_refs_lock(flow: _Flow) -> None:
    first, record, head = _one_lane(flow)
    manifest = _manifest(flow, [{"name": first, "commands": [_adopt(flow, first, head)]}])
    common = pathlib.Path(git_repository.git_output(flow.repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    lock = common / "packed-refs.lock"
    lock.touch()
    # 他のworktreeの`git pack-refs`などが短い間だけ持つロックを模し、統合の開始後に消す。  pyfltr: allow-comment
    release = threading.Timer(1.5, lock.unlink)
    release.start()
    try:
        code, result, err = _integrate(flow, record, head, manifest)
    finally:
        release.join()
    assert code == 0 and result["phase"] == "finalized", err
    assert _stored(record)["processed_wis"] == [first]


@pytest.mark.cpu_limit(2.0, reason="統合先branchを別のworktreeに持つリポジトリでの統合を公開CLIで通す。")
def test_integration_uses_worktree_with_target_branch(flow: _Flow) -> None:
    first, record, head = _one_lane(flow)
    # 主checkoutは作業用のbranchへ移り、統合先のmainは別のworktreeにある。  pyfltr: allow-comment
    git_repository.run_git(flow.repo, "switch", "--quiet", "-c", "work")
    target = flow.tmp / "main-worktree"
    git_repository.run_git(flow.repo, "worktree", "add", "--quiet", str(target), "main")
    manifest = _manifest(flow, [{"name": first, "commands": [_adopt(flow, first, head)]}])
    code, result, err = _integrate(flow, record, head, manifest)
    assert code == 0 and result["phase"] == "finalized", err
    assert (target / "src" / "first.py").is_file()
    assert _stored(record)["processed_wis"] == [first]


@pytest.mark.cpu_limit(2.0, reason="検証の失敗・候補の作り直し・再レビュー・再開を公開CLIで通す。")
def test_restart_review_accepts_candidate_without_previous_merge(flow: _Flow) -> None:
    first, record, head = _one_lane(flow)
    _advance_target(flow)
    ready = flow.tmp / "verification-ready"
    check = [sys.executable, "-c", "import pathlib,sys; sys.exit(0 if pathlib.Path(sys.argv[1]).exists() else 3)", str(ready)]
    manifest = _manifest(flow, [{"name": first, "commands": [_adopt(flow, first, head)]}], verification=[check])
    code, _, err = _integrate(flow, record, head, manifest)
    assert code != 0 and "verification-0" in err, err
    worktree = pathlib.Path(record["worktree"])
    merged = git_repository.git_output(worktree, "rev-parse", "HEAD")
    assert merged != head

    # 候補を作り直す: 前回のmergeを外し、レビューした成果だけのHEADへ戻して再レビューする。  pyfltr: allow-comment
    git_repository.run_git(worktree, "reset", "--quiet", "--hard", head)
    ready.touch()
    code, result, err = _integrate(flow, record, head, manifest, "--restart-review")
    assert code == 0 and result["phase"] == "finalized", err
    # 統合先に入るcommitと、最終化で処置したWIの対応が保たれる。  pyfltr: allow-comment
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
    both = [
        {"name": first, "commands": [_adopt(flow, first, kept)]},
        {"name": second, "commands": [_adopt(flow, second, head)]},
    ]
    code, _, err = _integrate(flow, record, head, _manifest(flow, both, verification=[check]))
    assert code != 0 and "verification-0" in err, err
    worktree = pathlib.Path(record["worktree"])
    # 候補を作り直す: secondの成果を外し、firstだけのHEADへ戻して再レビューする。  pyfltr: allow-comment
    git_repository.run_git(worktree, "reset", "--quiet", "--hard", kept)
    ready.touch()
    code, _, err = _integrate(flow, record, kept, _manifest(flow, both, verification=[check]), "--restart-review")
    assert code != 0 and second in err and "--restart-review" in err, err
    assert not (flow.repo / "src" / f"{_stem(flow, first)}.py").exists()
    only_first: list[dict[str, Any]] = [
        {"name": first, "commands": [_adopt(flow, first, kept)]},
        {"name": second, "commands": []},
    ]
    manifest = _manifest(flow, only_first, verification=[check], processed_wis=[first])
    code, result, err = _integrate(flow, record, kept, manifest, "--restart-review")
    assert code == 0 and result["phase"] == "finalized", err
    # 統合先に入るのはfirstの成果だけで、最終化で採用したのもfirstだけである。  pyfltr: allow-comment
    assert (flow.repo / "src" / f"{_stem(flow, first)}.py").is_file()
    assert not (flow.repo / "src" / f"{_stem(flow, second)}.py").exists()
    assert _state(flow, first) == "adopted" and _state(flow, second) == "processing"


@pytest.mark.skipif(sys.platform == "win32", reason="Gitのhookから統合のプロセスを強制終了する準備がPOSIXのシグナルを使う")
@pytest.mark.cpu_limit(5.0, reason="統合先の更新の直後に別プロセスの統合を強制終了し、同じコマンドで採用まで再開する。")
def test_integration_resumes_after_kill_just_after_target_update(flow: _Flow) -> None:
    first, record, head = _one_lane(flow)
    manifest = _manifest(flow, [{"name": first, "commands": [_adopt(flow, first, head)]}])
    pid = flow.tmp / "pid"
    hook = flow.repo / ".git" / "hooks" / "post-merge"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\nkill -9 $(cat '{pid}')\n", encoding="utf-8")
    hook.chmod(0o755)
    argv = ("lane", "integrate", "--record", record["record_path"], "--reviewed-head", head, "--manifest", str(manifest))
    with subprocess.Popen(
        lane_integration_steps.atk_script(*argv, "--run-verification"), stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    ) as process:
        pid.write_text(str(process.pid), encoding="utf-8")
        output, _ = process.communicate(timeout=60)
    hook.unlink()
    assert process.returncode == -9, output
    assert git_repository.git_output(flow.repo, "rev-parse", "HEAD") == head
    assert json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))["integration"]["phase"] == "verified"

    code, result, err = _integrate(flow, record, head, manifest)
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
    # 合成候補を統合した別のレーンが、このレーンの前回分を統合先へ入れた。  pyfltr: allow-comment
    git_repository.run_git(flow.repo, "merge", "--quiet", "--ff-only", reviewed)
    _advance_target(flow)
    git_repository.run_git(worktree, "merge", "--quiet", "--ff-only", "main")
    current = git_repository.git_output(worktree, "rev-parse", "HEAD")
    assert current != reviewed

    manifest = _manifest(
        flow,
        [
            {"name": first, "commands": [_adopt(flow, first, reviewed)]},
            {"name": second, "commands": [], "no_merge": True},
        ],
    )
    unrelated = git_repository.commit_all(flow.repo, "レビューしていない変更")
    code, _, err = _integrate(flow, record, unrelated, manifest, "--no-merge")
    assert code != 0, "レビューしていないHEADの記録は止める"
    code, result, err = _integrate(flow, record, reviewed, manifest, "--no-merge")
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
    # 基点の食い違いは警告と原因で示し、投入前レビューに要る冒頭の抽出は出す。  pyfltr: allow-comment
    assert "# 下書きの題" in out, out + err
    assert "src/model.py" in out + err
