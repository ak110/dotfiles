"""選定からレーンの統合・採否・次回の選定までを、公開CLIだけでつないで通す。

前の段のコマンドが作った出力（候補原本、選定YAML、所有登録、レビュー表、WIの状態）をそのまま次の段へ渡し、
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

from agent_toolkit._atk import lane_integration_steps, lane_report
from agent_toolkit._testing import git_repository, plan_fixture, wi_entry_files
from agent_toolkit._testing.lane_support import allow_lanes
from agent_toolkit._testing.process_flow_support import _add_awi as _add_awi
from agent_toolkit._testing.process_flow_support import _adopt as _adopt
from agent_toolkit._testing.process_flow_support import _advance_target as _advance_target
from agent_toolkit._testing.process_flow_support import _candidates as _candidates
from agent_toolkit._testing.process_flow_support import _create_lane as _create_lane
from agent_toolkit._testing.process_flow_support import _fill as _fill
from agent_toolkit._testing.process_flow_support import _Flow as _Flow
from agent_toolkit._testing.process_flow_support import _flow as _flow
from agent_toolkit._testing.process_flow_support import _generate as _generate
from agent_toolkit._testing.process_flow_support import _help_lines as _help_lines
from agent_toolkit._testing.process_flow_support import _implement as _implement
from agent_toolkit._testing.process_flow_support import _initial_two_lanes as _initial_two_lanes
from agent_toolkit._testing.process_flow_support import _integrate as _integrate
from agent_toolkit._testing.process_flow_support import _judgment as _judgment
from agent_toolkit._testing.process_flow_support import _manifest as _manifest
from agent_toolkit._testing.process_flow_support import _merge as _merge
from agent_toolkit._testing.process_flow_support import _one_lane as _one_lane
from agent_toolkit._testing.process_flow_support import _review as _review
from agent_toolkit._testing.process_flow_support import _rows as _rows
from agent_toolkit._testing.process_flow_support import _state as _state
from agent_toolkit._testing.process_flow_support import _stem as _stem

# 実Gitとprivate-notesの送信、統合の子プロセスを段ごとに動かすため、既定の10秒では-n 2の並列で足りない。  pyfltr: allow-comment
pytestmark = pytest.mark.timeout(120)


@pytest.mark.cpu_limit(
    2.0, reason="WI投入から選定・レーン・統合・採否・追加の選定までを公開CLIで通す。Linuxの所有CPUの観測は0.95秒。"
)
def test_selection_lane_integration_and_next_selection(flow: _Flow) -> None:
    first, others, selection = _initial_two_lanes(flow)
    record = _create_lane(flow, selection, "lane-01")
    assert record["wis"] == [first]
    head = _implement(flow, record, first)
    _review(flow, record, first)

    # 統合先が前進した場合: 他レーンの先行統合をmergeして検証し、最終化でWIを採用する。  pyfltr: allow-comment
    (flow.repo / "README.md").write_text("先行統合\n", encoding="utf-8")
    git_repository.commit_all(flow.repo, "他レーンの先行統合")
    manifest = _manifest(flow, [{"name": first, "commands": [_adopt(flow, first, head)]}])
    code, result, err = _integrate(flow, record, head, manifest)
    assert code == 0, err
    assert result["phase"] == "finalized"
    assert (flow.repo / "src" / "first.py").is_file() and (flow.repo / "README.md").is_file()
    assert _rows(selection)[first]["統合状態"] == "統合済み"
    assert _state(flow, first) == "adopted"

    # 20261201-153138-001: 統合を終えたlane-01へ次のWIを合流させる。  pyfltr: allow-comment
    # 稼働中のlane-02と合わせて上限Bに達していても止めない。  pyfltr: allow-comment
    third = _add_awi(flow, "third")
    code, out, err = _merge(flow, selection, {third: "lane-01"}, "addition")
    assert code == 0, out + err
    assert _rows(selection)[third]["レーン"] == "lane-01"
    assert set(others) <= set(_rows(selection))


def _plan_check(flow: _Flow, plan: pathlib.Path, selection: pathlib.Path, lane: str) -> tuple[int, str]:
    code, out, err = flow.atk(
        "run-script",
        "wi-processing-list-check",
        "--",
        str(plan),
        "--work-dir",
        str(flow.repo),
        "--selection-file",
        str(selection),
        "--lane",
        lane,
    )
    return code, out + err


def _wi_list(flow: _Flow, name: str, wis: list[str]) -> pathlib.Path:
    """計画の対象WIを詳細化してから、そのWIを列挙した処理対象WI一覧を保存する。  pyfltr: allow-comment"""
    for wi in wis:
        body = flow.tmp / f"{_stem(flow, wi)}.md"
        flow.ok("wi", "edit", wi, "--detail", "--body-file", str(body), "--target-repo", str(flow.repo))
    flow.ok("wi", "commit")
    plan = flow.tmp / name
    plan.write_text(plan_fixture.wi_list_plan(repo=flow.repo, related_wi=tuple((wi, wi) for wi in wis)), encoding="utf-8")
    return plan


@pytest.mark.cpu_limit(2.0, reason="選定・レーン作成・計画検査・統合・追加の選定・次の計画検査を公開CLIで通す。")
@pytest.mark.parametrize("mixed", [False, True])
def test_plan_check_follows_generated_selection_through_integration(flow: _Flow, mixed: bool) -> None:
    """選定の生成物とレーンの所有登録が示すWI集合で計画を検査し、その計画を統合へ渡し、統合後の選定で次の計画を検査する。

    `mixed`では、別レーンのWIや統合済みのWIを計画へ取り違えると、計画検査がその段で止めることを確かめる。
    pyfltr: allow-comment
    """
    first, others, selection = _initial_two_lanes(flow)
    record = _create_lane(flow, selection, "lane-01")
    lane, lane_wis = record["lane"], record["wis"]
    plan = _wi_list(flow, "plan.md", [others[0]] if mixed else lane_wis)
    code, output = _plan_check(flow, plan, selection, lane)
    if mixed:
        # 別レーンのWIで書いた計画は、このレーンが担当しないWIを含むので止まる。  pyfltr: allow-comment
        assert code != 0 and others[0] in output, output
        return
    assert code == 0, output

    head = _implement(flow, record, first)
    _review(flow, record, first)
    manifest = _manifest(flow, [{"name": first, "commands": [_adopt(flow, first, head)]}])
    document = json.loads(manifest.read_text(encoding="utf-8"))
    saved = flow.notes / "plans" / "2026" / "10" / "23-0000_計画.md"
    saved.parent.mkdir(parents=True)
    saved.write_bytes(plan.read_bytes())
    git_repository.commit_all(flow.notes, "計画を保存")
    flow.ok("wi", "commit")
    document["plans"] = [{"name": saved.name, "commands": [], "saved": str(saved)}]
    manifest.write_text(json.dumps(document), encoding="utf-8")
    code, result, err = _integrate(flow, record, head, manifest)
    assert code == 0 and result["phase"] == "finalized", err
    assert _rows(selection)[first]["統合状態"] == "統合済み"

    # 統合で更新された選定原本へ次のWIを足し、同じレーンの次の計画を検査する。  pyfltr: allow-comment
    third = _add_awi(flow, "third")
    code, out, err = _merge(flow, selection, {third: lane}, "addition")
    assert code == 0, out + err
    code, output = _plan_check(flow, _wi_list(flow, "next.md", [third]), selection, lane)
    assert code == 0, output
    # 統合済みの前回の計画をそのまま次の計画に使うと、統合済みのWIを含むので止まる。  pyfltr: allow-comment
    code, output = _plan_check(flow, plan, selection, lane)
    assert code != 0 and first in output, output


@pytest.mark.cpu_limit(1.0, reason="選定の公開入口とUWI・元AWIの終了を通す。Linuxの所有CPUの観測は0.59秒。")
@pytest.mark.parametrize("finalization", ["lane", "manual"])
def test_answered_uwi_allocation_gap_is_visible_until_closed(
    flow: _Flow, finalization: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, selection, record, head = _one_lane(flow)
    follow = _add_awi(flow, "follow")
    uwi = "20261201-012345-001.md"
    unanswered = "20261201-012345-002.md"
    for name, answer in ((uwi, "反映する。"), (unanswered, "")):
        wi_entry_files.entry_path(flow.notes, name, state="inbox").write_text(
            "---\ntype: uwi\nstate: inbox\ntarget_repo: github.com/test/repo\n---\n"
            f"\n## 質問\n\n確認事項\n\n## 回答\n\n{answer}\n",
            encoding="utf-8",
        )
    git_repository.commit_all(flow.notes, "確認項目")
    git_repository.run_git(flow.notes, "push", "origin", "main")
    preflight = ("run-script", "pick-wi-check", "--", str(selection), "--work-dir", str(flow.repo))
    baseline = selection.read_bytes()
    notes_head = git_repository.git_output(flow.notes, "rev-parse", "HEAD")
    out = flow.ok(*preflight, "--unassigned-ready")
    records = {row["wi"]: row for row in json.loads(out)["unassigned"]}
    assert records[uwi]["type"] == "uwi" and "回答済みUWI" in records[uwi]["next_action"]
    assert unanswered not in records
    candidates = _candidates(flow, "answer-gap", initial=False)
    judgment = _judgment(flow, "answer-gap", {follow: "lane-01"}).read_text(encoding="utf-8")
    addition = (*preflight, "--merge", "-", "--candidate-file", str(candidates))
    for malformed in ("選定: [", "選定: @不正"):
        for mode in (("--unassigned-ready",), ("--output", str(selection))):
            code, out, err = flow.atk_with_stdin(malformed, *addition, *mode)
            assert code == 2 and not out and "判断YAMLの構文が不正:" in err, out + err
            assert "次の操作: コマンドへ渡した判断YAMLの構文を直し、同じコマンドを再実行する" in err
            assert "Traceback" not in err
    malformed_file, generation_output = (flow.tmp / name for name in ("malformed.yaml", "generated.yaml"))
    malformed_file.write_text("選定: [", encoding="utf-8")
    code, out, err = flow.atk(
        "run-script",
        "pick-wi-check",
        "--",
        str(malformed_file),
        "--generate",
        "--work-dir",
        str(flow.repo),
        "--candidate-file",
        str(candidates),
        "--output",
        str(generation_output),
    )
    assert code == 2 and not out and not generation_output.exists(), out + err
    assert "判断YAMLの構文が不正:" in err and "line 1" in err
    assert "次の操作: コマンドへ渡した判断YAMLの構文を直し、同じコマンドを再実行する" in err
    code, out, err = flow.atk_with_stdin(judgment, *addition, "--unassigned-ready")
    assert code == 0, err
    assert [row["wi"] for row in json.loads(out)["unassigned"]] == [uwi]
    code, out, err = flow.atk_with_stdin(judgment, *addition, "--unassigned-ready", "--wi", follow)
    assert code == 0 and json.loads(out)["unassigned"] == [], err
    code, _, err = flow.atk_with_stdin(judgment, *addition, "--output", str(selection))
    assert code == 2 and f"{uwi}: 着手できる候補に割当がない" in err
    assert selection.read_bytes() == baseline and _state(flow, uwi) == "inbox"
    assert _state(flow, unanswered) == "inbox"
    assert git_repository.git_output(flow.notes, "rev-parse", "HEAD") == notes_head

    flow.ok("wi", "start-processing", uwi, "--target-repo", str(flow.repo))
    ending = ("wi", "adopt", uwi, "--target-repo", str(flow.repo), "--note", "確認の回答を元の作業に反映した。")
    assert _state(flow, uwi) == _state(flow, first) == "processing"
    assert _rows(selection)[first].get("統合状態") != "統合済み"
    with monkeypatch.context() as patch:
        patch.setenv("AI_AGENT", "1")
        code, _, err = flow.atk(*ending)
        assert code == 1 and uwi in err and "--answer-dispositions" in err
        assert _state(flow, uwi) == "processing"
        disposition = json.dumps({uwi: {"reason": "今回の確認だけに適用する"}}, ensure_ascii=False)
        flow.ok(*ending, "--answer-dispositions", disposition)
    assert _state(flow, uwi) == "adopted"
    saved = flow.ok("wi", "show", uwi, "--skip-pull")
    assert saved.count("確認の回答を元の作業に反映した。") == 1
    assert "回答を保存対象外とした理由: 今回の確認だけに適用する" in saved
    if finalization == "lane":
        flow.ok("wi", "commit")
        manifest = _manifest(flow, [{"name": first, "commands": [_adopt(flow, first, head)]}])
        code, result, err = _integrate(flow, record, head, manifest)
        assert code == 0 and result["phase"] == "finalized", err
    else:
        git_repository.run_git(flow.repo, "merge", "--ff-only", head)
        flow.ok("wi", "adopt", first, "--target-repo", str(flow.repo), "--commit", head, "--note", "統合済み")
    assert _state(flow, first) == "adopted"
    code, _, err = _merge(flow, selection, {follow: "lane-01"}, "answer-closed", limit=False, start=False)
    assert code == 0, err
    assert _rows(selection)[follow]["レーン"] == "lane-01"


def test_lane_preflight_reports_independent_manifest_issues(flow: _Flow) -> None:
    wi, _, record, head = _one_lane(flow)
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


@pytest.mark.parametrize("example", ["saved-plan-and-adopt", "deferred"])
def test_integration_manifest_examples_from_help_are_accepted(flow: _Flow, example: str) -> None:
    """`atk lane integrate --help`のmanifestの例を実値で埋め、そのまま統合と最終化を通す。  pyfltr: allow-comment"""
    first, selection, record, head = _one_lane(flow)
    examples = [line for line in _help_lines(flow, "lane", "integrate") if line.startswith('{"plans"')]
    assert len(examples) == 2, examples
    saved = flow.notes / "plans" / "2026" / "10" / "23-0000_計画.md"
    if example == "saved-plan-and-adopt":
        saved.parent.mkdir(parents=True)
        saved.write_text("# 保存済み計画\n", encoding="utf-8")
        git_repository.commit_all(flow.notes, "計画を保存")
        flow.ok("wi", "commit")
    values = {
        "<計画ファイル名>": saved.name,
        "<保存済み計画の絶対パス>": str(saved),
        "<WIファイル名>": first,
        "<対象リポジトリの絶対パス>": str(flow.repo),
        "<レビュー済みHEAD>": head,
        "<採用の根拠>": "ヘルプの例で統合を検収した",
    }
    commands = {("<検証コマンド>", "<引数>"): [sys.executable, "-c", "pass"]}

    def concrete(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: concrete(item) for key, item in value.items()}
        if isinstance(value, list) and all(isinstance(item, str) for item in value) and tuple(value) in commands:
            return commands[tuple(value)]
        if isinstance(value, list) and value[:1] == ["atk"]:
            return lane_integration_steps.atk_script(*concrete(value[1:]))
        if isinstance(value, list):
            return [concrete(item) for item in value]
        return _fill(value, values) if isinstance(value, str) else value

    manifest = flow.tmp / "integration.json"
    document = concrete(json.loads(examples[["saved-plan-and-adopt", "deferred"].index(example)]))
    manifest.write_text(json.dumps(document), encoding="utf-8")
    code, result, err = _integrate(flow, record, head, manifest)
    assert code == 0 and result["phase"] == "finalized", err
    assert _rows(selection)[first]["統合状態"] == "統合済み"
    assert _state(flow, first) == ("adopted" if example == "saved-plan-and-adopt" else "processing")


@pytest.mark.cpu_limit(2.0, reason="選定・統合・延期adopt・追加の選定を公開CLIで通す。Linuxの所有CPUの観測は0.90秒。")
def test_deferred_adopt_does_not_block_next_selection(flow: _Flow) -> None:
    first, others, selection = _initial_two_lanes(flow)
    record = _create_lane(flow, selection, "lane-01")
    head = _implement(flow, record, first)
    _review(flow, record, first)
    # 公開後の観測まで採否を延期する: 終了操作を持たず、処置済みとして統合する。  pyfltr: allow-comment
    manifest = _manifest(flow, [{"name": first, "commands": []}], processed_wis=[first])
    code, result, err = _integrate(flow, record, head, manifest)
    assert code == 0 and result["phase"] == "finalized", err
    assert _rows(selection)[first]["統合状態"] == "統合済み"
    assert _state(flow, first) == "processing"

    # 常駐の巡回が処理可能な候補を全て取り直して追加する（--wiで限定しない）。  pyfltr: allow-comment
    third = _add_awi(flow, "third")
    code, out, err = _merge(flow, selection, {third: "lane-02"}, "addition", limit=False)
    assert code == 0, out + err
    assert _rows(selection)[third]["レーン"] == "lane-02"
    assert set(others) <= set(_rows(selection))


@pytest.mark.cpu_limit(2.0, reason="統合の中断と世代交代の後の再開を公開CLIで通す。")
def test_integration_resumes_after_generation_change(flow: _Flow) -> None:
    first, selection, record, head = _one_lane(flow)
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
    assert _rows(selection)[first]["統合状態"] == "統合済み"


@pytest.mark.cpu_limit(2.0, reason="一時的なロックの下での統合を公開CLIで通す。")
def test_integration_waits_for_transient_packed_refs_lock(flow: _Flow) -> None:
    first, selection, record, head = _one_lane(flow)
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
    assert _rows(selection)[first]["統合状態"] == "統合済み"


@pytest.mark.cpu_limit(2.0, reason="統合先branchを別のworktreeに持つリポジトリでの統合を公開CLIで通す。")
def test_integration_uses_worktree_with_target_branch(flow: _Flow) -> None:
    first, selection, record, head = _one_lane(flow)
    # 主checkoutは作業用のbranchへ移り、統合先のmainは別のworktreeにある。  pyfltr: allow-comment
    git_repository.run_git(flow.repo, "switch", "--quiet", "-c", "work")
    target = flow.tmp / "main-worktree"
    git_repository.run_git(flow.repo, "worktree", "add", "--quiet", str(target), "main")
    manifest = _manifest(flow, [{"name": first, "commands": [_adopt(flow, first, head)]}])
    code, result, err = _integrate(flow, record, head, manifest)
    assert code == 0 and result["phase"] == "finalized", err
    assert (target / "src" / "first.py").is_file()
    assert _rows(selection)[first]["統合状態"] == "統合済み"


@pytest.mark.cpu_limit(2.0, reason="検証の失敗・候補の作り直し・再レビュー・再開を公開CLIで通す。")
def test_restart_review_accepts_candidate_without_previous_merge(flow: _Flow) -> None:
    first, selection, record, head = _one_lane(flow)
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
    selection, _ = _generate(flow, {first: "lane-01", second: "lane-01"})
    record = _create_lane(flow, selection, "lane-01")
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


@pytest.mark.cpu_limit(2.0, reason="他レーンによる先行統合の後のマージなしの統合を公開CLIで通す。")
def test_no_merge_after_other_lane_integrated_previous_work(flow: _Flow) -> None:
    first = _add_awi(flow, "first")
    second = _add_awi(flow, "second")
    selection, _ = _generate(flow, {first: "lane-01", second: "lane-01"})
    record = _create_lane(flow, selection, "lane-01")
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


@pytest.mark.cpu_limit(3.0, reason="実Gitで部分統合し、同じ候補の読み取り専用検査を正負で対照する。")
def test_publication_checks_partial_lane_without_selection(flow: _Flow) -> None:
    prior, transitive, first, pending = (_add_awi(flow, title) for title in ("先行", "間接の先行", "今回", "未処置"))
    flow.ok("wi", "set-dependencies", prior, "--add", transitive, "--target-repo", str(flow.repo))
    flow.ok("wi", "set-dependencies", first, "--add", prior, "--target-repo", str(flow.repo))
    repo = str(flow.repo)
    external = "20261210-000000-001.md"
    external_entry = wi_entry_files.entry_path(flow.notes, external, state="inbox")
    external_entry.write_text(
        "---\ntype: awi\nstate: inbox\ntarget_repo: github.com/test/other\n---\n# 先行の反映\n",
        encoding="utf-8",
    )
    no_code = _add_awi(flow, "差分なしの先行")
    for dependency in (external, no_code):
        flow.ok("wi", "set-dependencies", first, "--add", dependency, "--target-repo", repo)
    published = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    commits = {}
    for wi in (transitive, prior):
        git_repository.run_git(flow.repo, "commit", "--allow-empty", "-m", f"feat: 先行\n\nWI: {wi}")
        commits[wi] = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    lane = json.loads(
        flow.ok(
            "lane",
            "create",
            "--repo",
            repo,
            "--base-branch",
            "main",
            "--lane",
            f"lane-{pathlib.Path(first).stem}",
            "--wi",
            first,
            "--wi",
            pending,
        )
    )
    assert lane["selection_file"] is None
    flow.ok("wi", "start-processing", first, "--target-repo", repo)
    flow.ok("wi", "commit")
    head = _implement(flow, lane, first)
    manifest = _manifest(
        flow,
        [{"name": first, "commands": [_adopt(flow, first, head)]}, {"name": pending, "commands": []}],
        processed_wis=[first],
    )
    code, result, error = _integrate(flow, lane, head, manifest)
    assert code == 0 and result["phase"] == "finalized", error
    assert _state(flow, pending) == "inbox"
    owner = pathlib.Path(lane["record_path"])
    before = owner.read_bytes()

    def check(candidate: str, *names: str) -> tuple[int, str, str]:
        return _check_publication(
            flow, base, candidate, "--record", str(owner), *[arg for name in names for arg in ("--wi", name)]
        )

    code, _, error = check(head, first)
    assert code == 1 and prior in error
    for wi in (prior, transitive):
        flow.ok("wi", "start-processing", wi, "--target-repo", repo)
        flow.ok("wi", "adopt", wi, "--commit", commits[wi], "--target-repo", str(flow.repo))
        flow.ok("wi", "commit")
        if wi == prior:
            code, _, error = check(head, first)
            assert code == 1 and transitive in error
    code, _, error = check(head, first)
    assert code == 1 and external in error
    flow.ok("wi", "start-processing", external, "--target-repo", "github.com/test/other")
    flow.ok("wi", "adopt", external, "--target-repo", "github.com/test/other", "--note", "別リポジトリで反映済み")
    flow.ok("wi", "commit")
    code, _, error = check(head, first)
    assert code == 1 and no_code in error
    flow.ok("wi", "start-processing", no_code, "--target-repo", repo)
    flow.ok("wi", "adopt", no_code, "--target-repo", repo, "--note", "既存の結果で充足した")
    flow.ok("wi", "commit")
    code, out, error = check(head, first)
    assert code == 0, error
    assert json.loads(out)["candidate"] == head and json.loads(out)["wis"] == [first]
    assert owner.read_bytes() == before
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", published)
    code, _, error = check(head, first)
    assert code == 1 and "公開先の基点" in error
    code, _, error = _check_publication(flow, published, head, "--record", str(owner), "--wi", first)
    assert code == 1 and "実送信範囲に最終化を証明できないcommit" in error and commits[prior] in error
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    assert check(head, first, pending)[0] == 1
    assert check(base, first)[0] == 1
    git_repository.run_git(flow.repo, "commit", "--allow-empty", "-m", "他レーンの統合")
    code, _, error = check(head, first)
    assert code == 1 and "先端" in error


def _check_publication(flow: _Flow, base: str, candidate: str, *args: str) -> tuple[int, str, str]:
    return flow.atk(*_publication_args(flow, base, candidate, *args))


def _publication_args(flow: _Flow, base: str, candidate: str, *args: str) -> tuple[str, ...]:
    return (
        "run-script",
        "check-lane-publication",
        "--",
        "--work-dir",
        str(flow.repo),
        "--branch",
        "main",
        "--repository",
        "github.com/test/repo",
        "--base",
        base,
        "--candidate",
        candidate,
        *args,
    )


@pytest.mark.cpu_limit(3.0, reason="同じ2レーンの送信前後で、実送信に対応する所有登録の過不足を対照する。")
def test_publication_requires_exactly_the_records_for_the_outgoing_range(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    allow_lanes(monkeypatch, 2)
    repo = str(flow.repo)
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    first, second = (_add_awi(flow, title) for title in ("先に統合", "後で統合"))
    heads = []
    groups = []
    for wi in (first, second):
        record = json.loads(
            flow.ok(
                "lane", "create", "--repo", repo, "--base-branch", "main", "--lane", f"lane-{pathlib.Path(wi).stem}", "--wi", wi
            )
        )
        flow.ok("wi", "start-processing", wi, "--target-repo", repo)
        flow.ok("wi", "commit")
        head = _implement(flow, record, wi)
        manifest = _manifest(flow, [{"name": wi, "commands": [_adopt(flow, wi, head)]}])
        code, result, error = _integrate(flow, record, head, manifest)
        assert code == 0 and result["phase"] == "finalized", error
        heads.append(head)
        groups.append(("--record", record["record_path"], "--wi", wi))

    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    code, _, error = _check_publication(flow, base, heads[1], *groups[1])
    assert code == 1 and "実送信範囲に最終化を証明できないcommit" in error and heads[0] in error
    code, out, error = _check_publication(flow, base, heads[1], *groups[0], *groups[1])
    assert code == 0, error
    assert json.loads(out)["wis"] == [first, second]

    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", heads[0])
    code, out, error = _check_publication(flow, heads[0], heads[1], *groups[1])
    assert code == 0, error
    assert json.loads(out)["wis"] == [second]
    code, _, error = _check_publication(flow, heads[0], heads[1], *groups[0], *groups[1])
    assert code == 1 and "実送信範囲に当回の変更がない" in error and first in error

    fetch_url = git_repository.git_output(flow.repo, "remote", "get-url", "origin")
    git_repository.run_git(flow.repo, "remote", "set-url", "--push", "origin", "https://github.com/test/push-only.git")
    code, _, error = _check_publication(flow, heads[0], heads[1], *groups[1])
    assert code == 1 and "取得先と送信先が同じ公開先ではない" in error
    git_repository.run_git(flow.repo, "remote", "set-url", "--push", "origin", fetch_url)
    git_repository.run_git(flow.repo, "config", "--unset-all", "remote.origin.fetch")
    git_repository.run_git(flow.repo, "config", "--add", "remote.origin.fetch", "+refs/heads/other:refs/remotes/origin/main")
    code, _, error = _check_publication(flow, heads[0], heads[1], *groups[1])
    assert code == 1 and "同名branch" in error


@pytest.mark.cpu_limit(3.0, reason="集約候補のfast-forwardと代表以外のマージなし最終化を実Gitで対照する。")
def test_publication_checks_finalized_aggregate(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    allow_lanes(monkeypatch, 2)
    first, second = (_add_awi(flow, title) for title in ("代表", "合成する変更"))
    repo = str(flow.repo)
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    records = []
    for wi in (first, second):
        record = json.loads(
            flow.ok(
                "lane", "create", "--repo", repo, "--base-branch", "main", "--lane", f"lane-{pathlib.Path(wi).stem}", "--wi", wi
            )
        )
        records.append(record)
        flow.ok("wi", "start-processing", wi, "--target-repo", repo)
    first_head = _implement(flow, records[0], first)
    second_head = _implement(flow, records[1], second)
    worktree = pathlib.Path(records[0]["worktree"])
    git_repository.run_git(worktree, "merge", "--no-ff", "-m", "レーンを集約", second_head)
    candidate = git_repository.git_output(worktree, "rev-parse", "HEAD")
    flow.ok("wi", "commit")
    manifest = _manifest(flow, [{"name": first, "commands": [_adopt(flow, first, first_head)]}])
    code, result, error = _integrate(flow, records[0], candidate, manifest)
    assert code == 0 and result["phase"] == "finalized", error

    def check(*pairs: tuple[str, str]) -> tuple[int, str, str]:
        return _check_publication(flow, base, candidate, *[arg for rec, wi in pairs for arg in ("--record", rec, "--wi", wi)])

    primary = (records[0]["record_path"], first)
    secondary = (records[1]["record_path"], second)
    assert check(primary)[0] == 1
    assert check(primary, secondary)[0] == 1
    manifest = _manifest(flow, [{"name": second, "commands": [_adopt(flow, second, second_head)]}])
    code, result, error = _integrate(flow, records[1], second_head, manifest, "--no-merge")
    assert code == 0 and result["phase"] == "finalized", error
    code, out, error = check(primary, secondary)
    assert code == 0, error
    assert json.loads(out)["candidate"] == candidate and json.loads(out)["wis"] == [first, second]


def _publication_lane(flow: _Flow, first: str, *other: str) -> dict[str, Any]:
    return json.loads(
        flow.ok(
            "lane",
            "create",
            "--repo",
            str(flow.repo),
            "--base-branch",
            "main",
            "--lane",
            f"lane-{pathlib.Path(first).stem}",
            *[arg for wi in (first, *other) for arg in ("--wi", wi)],
        )
    )


def _observation_resume(flow: _Flow, wi: str, commit: str, *, mode: str = "反映後の観測だけが残る") -> None:
    draft = flow.tmp / "resume.md"
    draft.write_text(
        f"## 反映後の観測の再開記録\n\n- 再開区分: {mode}\n- 実装commit: {commit}\n- 確認期限: 2099-01-01T00:00:00+09:00\n",
        encoding="utf-8",
    )
    flow.ok("wi", "edit", wi, "--append", "--body-file", str(draft), "--target-repo", str(flow.repo))
    flow.ok("wi", "commit")


def _integrated_report(flow: _Flow, owner: pathlib.Path, lane: str, head: str, deferred: str, commit: str) -> pathlib.Path:
    payload = {
        "lane_id": lane,
        "phase": "integrated",
        "head": head,
        "integrated_head": head,
        "summary": "観測の再開を残す",
        "outcome": {
            "plans": [],
            "adopted": [],
            "rejected": [],
            "deferred": [{"awi": deferred, "commit": commit}],
            "agent_docs": [],
            "agent_docs_total": [],
        },
    }
    path = flow.tmp / "integrated.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    output = flow.ok("lane", "report", "--record", str(owner), "--file", str(path))
    return pathlib.Path(json.loads(output)["report"])


@pytest.mark.parametrize("mixed", [False, True], ids=["deferred-only", "mixed"])
@pytest.mark.cpu_limit(4.0, reason="正規CLIで延期の統合と報告、次の通常統合、公開前照合までを対照する。")
def test_publication_checks_deferred_adopt_without_selection(flow: _Flow, monkeypatch: pytest.MonkeyPatch, mixed: bool) -> None:
    allow_lanes(monkeypatch, 2)
    repo = str(flow.repo)
    deferred, regular, idle, correction = (_add_awi(flow, title) for title in ("延期", "採用", "未処置", "後続の修正"))
    lane = _publication_lane(flow, deferred, regular, idle)
    for wi in (deferred, regular) if mixed else (deferred,):
        flow.ok("wi", "start-processing", wi, "--target-repo", repo)
    flow.ok("wi", "commit")
    reviewed = _implement(flow, lane, deferred)
    processed = []
    if mixed:
        reviewed = _implement(flow, lane, regular)
        processed = [_adopt(flow, regular, reviewed)]
    _advance_target(flow)
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    manifest = _manifest(
        flow,
        [{"name": deferred, "commands": []}, {"name": regular, "commands": processed}, {"name": idle, "commands": []}],
        processed_wis=[regular] if mixed else [],
    )
    owner = pathlib.Path(lane["record_path"])
    names = [regular, deferred] if mixed else [deferred]
    args = ("--record", str(owner), *[arg for name in names for arg in ("--wi", name)])
    assert _check_publication(flow, base, reviewed, *args)[0] == 1
    code, integrated, err = _integrate(flow, lane, reviewed, manifest)
    assert code == 0 and integrated["phase"] == "finalized", err
    head = integrated["integrated_head"]
    assert reviewed != head
    assert not git_repository.git_output(flow.repo, "show", "-s", "--format=%(trailers:key=WI,valueonly)", head)
    code, out, err = _check_publication(flow, base, head, *args)
    assert code == 1 and not out and "当回の統合報告と対象AWIの最新の観測再開記録" in err
    assert "選定原本のある割当はpick-wi-check" in err
    _observation_resume(flow, deferred, head)
    report = _integrated_report(flow, owner, lane["lane"], head, deferred, head)

    paths = (owner, report, wi_entry_files.entry_path(flow.notes, deferred, state="processing"))
    snapshot = [path.read_bytes() for path in paths]
    notes = git_repository.git_output(flow.notes, "show-ref")
    refs = git_repository.git_output(flow.repo, "show-ref")
    code, out, err = _check_publication(flow, base, head, *args)
    assert code == 0, err
    assert json.loads(out)["wis"] == names and json.loads(out)["candidate"] == head
    assert [path.read_bytes() for path in paths] == snapshot
    assert git_repository.git_output(flow.notes, "show-ref") == notes
    assert git_repository.git_output(flow.repo, "show-ref") == refs
    assert _check_publication(flow, base, head, *args, "--wi", idle)[0] == 1

    if mixed:
        return

    later = _publication_lane(flow, correction)
    flow.ok("wi", "start-processing", correction, "--target-repo", repo)
    flow.ok("wi", "commit")
    candidate = _implement(flow, later, correction)
    manifest = _manifest(flow, [{"name": correction, "commands": [_adopt(flow, correction, candidate)]}])
    code, integrated, err = _integrate(flow, later, candidate, manifest)
    assert code == 0 and integrated["phase"] == "finalized", err
    later_args = ("--record", later["record_path"], "--wi", correction)
    assert _check_publication(flow, base, candidate, *later_args)[0] == 1
    argv = _publication_args(flow, base, candidate, *args, *later_args)
    launcher = pathlib.Path(__file__).parents[1] / "atk.py"
    run = subprocess.run([sys.executable, str(launcher), *argv], capture_output=True, text=True, check=False)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout)["wis"] == [deferred, correction]
    assert json.loads(run.stdout)["candidate"] == candidate
    assert [path.read_bytes() for path in paths] == snapshot
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", head)
    code, out, err = _check_publication(flow, head, candidate, *args, *later_args)
    assert code == 1 and not out and "実送信範囲に当回の変更がない" in err
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)

    saved = json.loads(snapshot[0])
    data = json.loads(snapshot[1])
    for path, bad, expected in (
        (owner, {**saved, "integration": {**saved["integration"], "phase": "verified"}}, "最終化されていない"),
        (owner, {**saved, "integration": {**saved["integration"], "integrated_head": candidate}}, "公開対象"),
        (owner, {**saved, "wis": [idle]}, "帰属しない"),
        (report, {**data, "lane_id": later["lane"]}, "統合報告"),
        (report, {**data, "integrated_head": candidate}, "公開対象"),
        (report, {**data, "outcome": {**data["outcome"], "deferred": [{"awi": deferred, "commit": candidate}]}}, "帰属しない"),
    ):
        original = path.read_bytes()
        path.write_text(json.dumps(bad), encoding="utf-8")
        code, out, err = _check_publication(flow, base, candidate, *args, *later_args)
        assert code == 1 and not out and expected in err, (expected, err)
        path.write_bytes(original)

    def change_report(value: lane_report.LaneReport) -> list[str]:
        report.write_text(json.dumps({**data, "summary": "更新"}), encoding="utf-8")
        return original_fields(value)

    def change_notes(value: lane_report.LaneReport) -> list[str]:
        git_repository.run_git(flow.notes, "commit", "--allow-empty", "-m", "照合中にnotesを進める")
        return original_fields(value)

    original_fields = lane_report.field_problems
    for change, diagnostic in ((change_report, "統合報告が変わった"), (change_notes, "private-notesの先端が変わった")):
        with monkeypatch.context() as patch:
            patch.setattr(lane_report, "field_problems", change)
            code, out, err = _check_publication(flow, base, candidate, *args, *later_args)
            assert code == 1 and not out and diagnostic in err
            assert "記録やrefが変わったら入力を取り直す" in err
        report.write_bytes(snapshot[1])
    flow.ok("wi", "commit")

    for replacement in ("a" * 40, candidate):
        _observation_resume(flow, deferred, replacement)
        code, out, err = _check_publication(flow, base, candidate, *args, *later_args)
        assert code == 1 and not out and "最新の観測再開記録" in err
    _observation_resume(flow, deferred, head, mode="再実装へ戻す")
    code, out, err = _check_publication(flow, base, candidate, *args, *later_args)
    assert code == 1 and not out and "最新の観測再開記録" in err
    _observation_resume(flow, deferred, head)
    flow.ok("wi", "adopt", deferred, "--commit", head, "--target-repo", repo)
    flow.ok("wi", "commit")
    code, out, err = _check_publication(flow, base, candidate, *args, *later_args)
    assert code == 1 and not out and "最新の観測再開記録" in err


@pytest.mark.parametrize("extra", ["", "unknown", "missing", "mixed"])
@pytest.mark.cpu_limit(4.0, reason="採用・公開済みの同じAWIを再統合し、修正単独と通常の統合を重ねた候補を照合する。")
def test_publication_checks_ci_fix(flow: _Flow, monkeypatch: pytest.MonkeyPatch, extra: str) -> None:
    allow_lanes(monkeypatch, 2)
    wi, idle, later = (_add_awi(flow, title) for title in ("既採用", "未処置", "次の通常処置"))
    lane = _publication_lane(flow, wi, idle)
    flow.ok("wi", "start-processing", wi, "--target-repo", str(flow.repo))
    flow.ok("wi", "commit")
    base = _implement(flow, lane, wi)
    rows = [{"name": wi, "commands": []}, {"name": idle, "commands": []}]
    initial = [{"name": wi, "commands": [_adopt(flow, wi, base)]}, rows[1]]
    code, result, err = _integrate(flow, lane, base, _manifest(flow, initial, processed_wis=[wi]))
    assert code == 0 and result["phase"] == "finalized", err
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    work = pathlib.Path(lane["worktree"])
    if extra in {"missing", "mixed"}:
        git_repository.run_git(work, "commit", "--allow-empty", "-m", "fix: 出所不明")
    if extra != "missing":
        name = "20261201-000000-099.md" if extra == "unknown" else wi
        git_repository.run_git(work, "commit", "--allow-empty", "-m", f"fix: CI修正\n\nWI: {name}")
    head = git_repository.git_output(work, "rev-parse", "HEAD")
    manifest = _manifest(flow, rows, processed_wis=[])
    code, result, err = _integrate(flow, lane, head, manifest, "--restart-review")
    assert code == 0 and result["phase"] == "finalized", err
    owner = pathlib.Path(lane["record_path"])
    args = ("--record", str(owner), "--wi", wi)
    paths = (owner, wi_entry_files.entry_path(flow.notes, wi, state="adopted"))
    snapshot = [path.read_bytes() for path in paths]
    refs = [git_repository.git_output(repo, "show-ref") for repo in (flow.repo, flow.notes)]
    code, out, err = _check_publication(flow, base, head, *args)
    assert [path.read_bytes() for path in paths] == snapshot
    assert [git_repository.git_output(repo, "show-ref") for repo in (flow.repo, flow.notes)] == refs
    if extra:
        assert code == 1 and not out, (out, err)
        return
    assert code == 0, err
    data = json.loads(out)
    assert (data["base"], data["candidate"], data["wis"]) == (base, head, [wi])
    saved = json.loads(snapshot[0])
    state = saved["integration"]
    inputs = state["input"]
    incomplete = {**inputs, "manifest": {**inputs["manifest"], "wis": rows[1:]}}
    for change in (
        {"wis": [idle]},
        {"integration": {**state, "input": incomplete}},
        {"integration": {**state, "phase": "verified"}},
        {"integration": {**state, "input": {**inputs, "branch": "other"}}},
    ):
        owner.write_text(json.dumps({**saved, **change}), encoding="utf-8")
        code, out, err = _check_publication(flow, base, head, *args)
        assert code == 1 and not out, (out, err)
    owner.write_bytes(snapshot[0])

    second = _publication_lane(flow, later)
    flow.ok("wi", "start-processing", later, "--target-repo", str(flow.repo))
    flow.ok("wi", "commit")
    candidate = _implement(flow, second, later)
    manifest = _manifest(flow, [{"name": later, "commands": [_adopt(flow, later, candidate)]}])
    code, result, err = _integrate(flow, second, candidate, manifest)
    assert code == 0 and result["phase"] == "finalized", err
    both = (*args, "--record", second["record_path"], "--wi", later)
    launcher = pathlib.Path(__file__).parents[1] / "atk.py"
    argv = _publication_args(flow, base, candidate, *both)
    run = subprocess.run([sys.executable, str(launcher), *argv], capture_output=True, text=True, check=False)
    assert run.returncode == 0, run.stderr
    data = json.loads(run.stdout)
    assert (data["base"], data["candidate"], data["wis"]) == (base, candidate, [wi, later])
    assert [path.read_bytes() for path in paths] == snapshot
    original = snapshot[1].decode()
    missing = "20261201-000000-099.md"
    paths[1].write_text(original.replace("state: adopted", f"state: adopted\ndepends_on: [{missing}]"), encoding="utf-8")
    git_repository.run_git(flow.notes, "commit", "-am", "先行欠落の対照")
    code, out, err = _check_publication(flow, base, candidate, *both)
    assert code == 1 and not out and missing in err, err
    line = next(line for line in original.splitlines() if line.startswith("- 対応commit: "))
    for replacement in ("", f"- 対応commit: {head}", f"{line}\n- 対応commit: {candidate}"):
        paths[1].write_text(original.replace(line, replacement), encoding="utf-8")
        git_repository.run_git(flow.notes, "commit", "-am", "採用記録の対照")
        code, out, err = _check_publication(flow, base, candidate, *both)
        assert code == 1 and not out, (out, err)
