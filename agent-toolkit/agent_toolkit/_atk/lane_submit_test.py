"""`atk lane submit`が対象・渡し方・レビューの有無を決めることを、実GitとWIの保存先で確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
import json
import pathlib
from typing import Any

import pytest

from agent_toolkit._atk import lane_integration, lane_result, publisher_gate, runner_records_port
from agent_toolkit._atk.loop import lane_review_rounds
from agent_toolkit._atk.wi import entries, uwi_thread
from agent_toolkit._common import session_registry, state_paths
from agent_toolkit._common.session_registry_records import LaunchInfo
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.process_flow_support import (
    _add_awi,
    _advance_target,
    _answer_options,
    _answered_uwi,
    _create_lane,
    _edit_elsewhere,
    _finalization_stopped,
    _Flow,
    _implement,
    _state,
)
from agent_toolkit._testing.process_flow_support import _flow as _flow
from agent_toolkit._testing.runner_review_support import record_review

pytestmark = [
    pytest.mark.usefixtures("own_process_tree"),
    pytest.mark.cpu_limit(6.0, reason="実Gitのレーンを作り、レビューの記録・取り込み・WIの採否までを公開操作で通す。"),
]


def _return(head: str, remaining: str = "0") -> str:
    return f"状態: completed\nレビューHEAD: {head}\n未解決の指摘数: {remaining}\n再レビュー: 不要"


def _reviewed(lane: dict[str, Any], head: str, *, name: str = "review", turn: int = 1) -> None:
    """レーンの作業ツリーで動いた実行レビューの返却を、担当の登録簿へ置く。  pyfltr: allow-comment"""
    body = _return(head)
    session_registry.publish(
        name,
        state=session_registry.PublicationState.RESULT_COMPLETED,
        cwd=lane["worktree"],
        turn_seq=turn,
        launch_info=LaunchInfo(
            prompt="次の文書の手順を実行せよ。\n",
            task_role="exec-review.subagent.md",
            created_at="2099-01-01T00:00:00+00:00",
            final_responses=((1, body),),
        ),
    )


def _lane(flow: _Flow) -> tuple[str, dict[str, Any], str]:
    wi = _add_awi(flow, "first")
    lane = _create_lane(flow, "lane-01", wi)
    return wi, lane, _implement(flow, lane, wi)


def test_submit_without_arguments_uses_the_worktree_it_runs_in(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    wi, lane, head = _lane(flow)
    _reviewed(lane, head)
    monkeypatch.chdir(flow.repo)
    code, _, err = flow.atk("lane", "submit")
    assert code == 2 and "`atk lane submit --lane <名前>`" in err and _state(flow, wi) == "processing", err

    monkeypatch.chdir(pathlib.Path(lane["worktree"]) / "src")
    result = json.loads(flow.ok("lane", "submit"))
    assert (result["lane_id"], result["phase"], result["integrated_head"]) == ("lane-01", "integrated", head)
    assert result["treatments"] == [f"{wi}: 採用"] and _state(flow, wi) == "adopted"
    assert git_repository.git_output(flow.repo, "rev-parse", "main") == head
    saved = lane_result.read_report(pathlib.Path(result["report"]))
    assert (saved.phase, saved.head, saved.integrated_head) == ("integrated", head, head)
    assert json.loads(flow.ok("lane", "submit"))["report"] == result["report"], "再実行は同じ結果を返す"


def test_changes_after_the_review_stop_until_confirmed(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    wi, lane, head = _lane(flow)
    tree = pathlib.Path(lane["worktree"])
    monkeypatch.chdir(tree)
    code, _, err = flow.atk("lane", "submit")
    assert code == 2 and "実行レビューの結果から、レビューした先端を1つに決められない" in err, err

    _reviewed(lane, head)
    (tree / "late.py").write_text("LATE = 1\n", encoding="utf-8")
    changed = git_repository.commit_all(tree, f"feat: 後から足した\n\nWI: {wi}")
    base = git_repository.git_output(flow.repo, "rev-parse", "main")
    code, _, err = flow.atk("lane", "submit")
    assert code == 2 and "late.py" in err and f"--reviewed-head {changed}" in err, err
    code, _, err = flow.atk("lane", "submit", "--reviewed-head", head)
    assert code == 2 and "late.py" in err, err
    assert git_repository.git_output(flow.repo, "rev-parse", "main") == base and _state(flow, wi) == "processing"
    assert "late.py" in json.loads(flow.ok("lane", "submit", "--check-only"))["review"]

    assert json.loads(flow.ok("lane", "submit", "--reviewed-head", changed))["integrated_head"] == changed


def test_a_running_rereview_is_not_replaced_by_the_previous_result(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    _, lane, head = _lane(flow)
    _reviewed(lane, head, turn=2)
    monkeypatch.chdir(lane["worktree"])
    code, _, err = flow.atk("lane", "submit")
    assert code == 2 and "1つに決められない" in err, err


@pytest.mark.parametrize("remaining", ["0", "2（指摘管理表: /tmp/table.tsv）"])
def test_the_last_return_of_a_runner_review_decides_the_reviewed_head(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, remaining: str
) -> None:
    wi, lane, head = _lane(flow)
    tree = pathlib.Path(lane["worktree"])
    (tree / "late.py").write_text("LATE = 1\n", encoding="utf-8")
    fixed = git_repository.commit_all(tree, f"fix: 指摘を直した\n\nWI: {wi}")
    record_review(lane["worktree"], _return(head, "1"), _return(fixed, remaining))
    records = runner_records_port.launch_records(state_paths.state_dir())
    assert lane_review_rounds.count(list(records.items())) == (2 if remaining == "0" else None)
    monkeypatch.chdir(tree)
    (tree / "later.py").write_text("LATER = 1\n", encoding="utf-8")
    git_repository.commit_all(tree, f"feat: レビューの後に足した\n\nWI: {wi}")
    code, _, err = flow.atk("lane", "submit")
    assert code == 2 and "later.py" in err and "late.py" not in err, err
    git_repository.run_git(tree, "reset", "--quiet", "--hard", fixed)
    assert json.loads(flow.ok("lane", "submit"))["integrated_head"] == fixed


@pytest.mark.parametrize(
    "body",
    [
        "状態: completed\n結果: 直すべき点は3件",
        "続行できない区分: owner_input\n続行できない理由: 対象がない\nレビューHEAD: {head}",
        "状態: completed\nレビューHEAD: {head}\nレビューHEAD: {base}\n未解決の指摘数: 0\n再レビュー: 不要",
    ],
)
def test_a_return_without_one_reviewed_head_stops(flow: _Flow, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    _, lane, head = _lane(flow)
    base = git_repository.git_output(flow.repo, "rev-parse", "main")
    record_review(lane["worktree"], body.format(head=head, base=base))
    monkeypatch.chdir(lane["worktree"])
    code, _, err = flow.atk("lane", "submit")
    assert code == 2 and "1つに決められない" in err, err


@pytest.mark.parametrize("extra", [None, "commit", "merge"])
def test_separately_reviewed_changes_need_no_review_of_their_automatic_merge(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, extra: str | None
) -> None:
    """WIごとに別の作業ツリーでレビューを受けた変更は、合流だけなら止めず、ほかの変更があれば示す。  pyfltr: allow-comment"""
    wis = [_add_awi(flow, title) for title in ("first", "second")]
    lane = _create_lane(flow, "lane-01", *wis)
    tree = pathlib.Path(lane["worktree"])
    base = git_repository.git_output(tree, "rev-parse", "HEAD")
    heads = []
    for wi in wis:
        git_repository.run_git(tree, "checkout", "--quiet", "--detach", base)
        heads.append(_implement(flow, lane, wi))
    git_repository.run_git(tree, "checkout", "--quiet", lane["branch"])
    git_repository.run_git(tree, "merge", "--quiet", "--ff-only", heads[0])
    git_repository.run_git(tree, "merge", "--quiet", "--no-edit", heads[1])
    record_review(lane["worktree"], _return(heads[0]), name="one")
    record_review(lane["worktree"], _return(heads[1]), name="two", active="2099-01-02")
    if extra is not None:
        (tree / "late.py").write_text("LATE = 1\n", encoding="utf-8")
        git_repository.run_git(tree, "add", "late.py")
        amend = ["--amend", "--no-edit"] if extra == "merge" else ["-m", f"feat: 後から足した\n\nWI: {wis[0]}"]
        git_repository.run_git(tree, "commit", "--quiet", *amend)
    monkeypatch.chdir(tree)
    code, out, err = flow.atk("lane", "submit")
    if extra is None:
        assert code == 0 and json.loads(out)["phase"] == "integrated", err
    else:
        assert code == 2 and "late.py" in err and "second" not in err.partition("late.py")[0], err


@pytest.mark.parametrize("difference", ["merged", "reworded"])
def test_differences_git_can_explain_need_no_new_review(flow: _Flow, monkeypatch: pytest.MonkeyPatch, difference: str) -> None:
    wi, lane, head = _lane(flow)
    _reviewed(lane, head)
    tree = pathlib.Path(lane["worktree"])
    if difference == "merged":
        _advance_target(flow)
        git_repository.run_git(tree, "merge", "--quiet", "--no-edit", "main")
    else:
        git_repository.run_git(tree, "commit", "--quiet", "--amend", "-m", f"feat: 件名の訂正\n\nWI: {wi}")
    monkeypatch.chdir(tree)
    result = json.loads(flow.ok("lane", "submit"))
    assert result["integrated_head"] == git_repository.git_output(tree, "rev-parse", "HEAD") != head


def test_an_advanced_target_is_merged_and_waits_for_verification(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    """統合先を取り込んだ先端は、検証したと示されるまで統合先へ入れない。  pyfltr: allow-comment"""
    wi, lane, head = _lane(flow)
    _reviewed(lane, head)
    _advance_target(flow)
    base = git_repository.git_output(flow.repo, "rev-parse", "main")
    monkeypatch.chdir(lane["worktree"])
    for _ in range(2):
        code, out, err = flow.atk("lane", "submit")
        merged = git_repository.git_output(pathlib.Path(lane["worktree"]), "rev-parse", "HEAD")
        assert code == 1 and json.loads(out)["merge_verification_required"] == merged and merged in err, err
        assert git_repository.git_output(flow.repo, "rev-parse", "main") == base
    flow.ok("lane", "submit", "--reviewed-head", merged)
    assert _state(flow, wi) == "adopted"


def test_the_target_advancing_during_submit_is_retried(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    wi, lane, head = _lane(flow)
    _reviewed(lane, head)
    monkeypatch.chdir(lane["worktree"])
    freeze = lane_integration._freeze_observations  # pylint: disable=protected-access
    advanced = []

    def advance(*args: Any, **kwargs: Any) -> None:
        if not advanced:
            advanced.append(True)
            _advance_target(flow)
        freeze(*args, **kwargs)

    monkeypatch.setattr(lane_integration, "_freeze_observations", advance)
    result = json.loads(flow.ok("lane", "submit", "--run-verification", "git diff --check HEAD"))
    assert result["phase"] == "integrated" and _state(flow, wi) == "adopted"
    assert (flow.repo / "README.md").read_text(encoding="utf-8") == "先行統合\n"


@pytest.mark.parametrize("moment", ["before-merge", "after-merge", "verifying"])
def test_a_commit_added_while_submitting_is_not_integrated(flow: _Flow, monkeypatch: pytest.MonkeyPatch, moment: str) -> None:
    """確かめた後にほかの担当が足したcommitを、統合先が進んだ時も取り込まない。  pyfltr: allow-comment"""
    wi, lane, head = _lane(flow)
    _reviewed(lane, head)
    tree = pathlib.Path(lane["worktree"])
    monkeypatch.chdir(tree)

    def add() -> None:
        if not (tree / "late.py").exists():
            (tree / "late.py").write_text("LATE = 1\n", encoding="utf-8")
            git_repository.commit_all(tree, f"feat: 後から足した\n\nWI: {wi}")

    if moment == "verifying":
        real_freeze = lane_integration._freeze_observations  # pylint: disable=protected-access

        def freeze(*args: Any, **kwargs: Any) -> None:
            real_freeze(*args, **kwargs)
            if not (tree / "late.py").exists():
                _advance_target(flow)
                add()

        monkeypatch.setattr(lane_integration, "_freeze_observations", freeze)
    else:
        _advance_target(flow)
        real_git = lane_integration._lane_records.git  # pylint: disable=protected-access

        def git(repo: pathlib.Path, *argv: str) -> str:
            merging = "merge" in argv and "--no-edit" in argv
            if merging and moment == "before-merge":
                add()
            output = real_git(repo, *argv)
            if merging and moment == "after-merge":
                add()
            return output

        monkeypatch.setattr(lane_integration._lane_records, "git", git)  # pylint: disable=protected-access
    base = git_repository.git_output(flow.repo, "rev-parse", "main")
    code, _, err = flow.atk("lane", "submit", "--reviewed-head", head, "--run-verification", "git diff --check HEAD")
    assert code == 2 and "レーンの先端が" in err and "変わった" in err, err
    target = git_repository.git_output(flow.repo, "ls-tree", "-r", "--name-only", "main")
    assert "late.py" not in target and "first.py" not in target and _state(flow, wi) == "processing"
    assert (git_repository.git_output(flow.repo, "rev-parse", "main") == base) is (moment != "verifying")
    code, _, err = flow.atk("lane", "submit", "--reviewed-head", head)
    assert code == 2 and "late.py" in err, err


@pytest.mark.parametrize("stopped", [False, True])
def test_the_lane_is_kept_until_the_result_is_saved(flow: _Flow, monkeypatch: pytest.MonkeyPatch, stopped: bool) -> None:
    """取り込みの直後に回収が来ても、仕上がりの記録は回収より先に残り、回収結果へ移る。  pyfltr: allow-comment"""
    wi, lane, head = _lane(flow)
    submit = ("lane", "submit", "--lane", "lane-01", "--reviewed-head", head)
    delete = ("lane", "delete", "--lane", "lane-01")
    if stopped:
        with _finalization_stopped(monkeypatch, wi):
            assert flow.atk(*submit)[0] == 2
        assert git_repository.git_output(flow.repo, "rev-parse", "main") == head and _state(flow, wi) == "processing"
    integrate = lane_integration.integrate
    kept = []

    def integrated(*args: Any) -> dict[str, Any]:
        result = integrate(*args)
        kept.append(json.loads(flow.atk(*delete)[1]))
        return result

    with monkeypatch.context() as patch:
        patch.setattr(lane_integration, "integrate", integrated)
        result = json.loads(flow.ok(*submit))
    assert not kept[0]["removed"] and result["phase"] == "integrated" and _state(flow, wi) == "adopted"
    assert pathlib.Path(result["report"]).is_file()
    deleted = json.loads(flow.ok(*delete))
    assert deleted["removed"] == ["lane-01"] and not pathlib.Path(result["report"]).exists()
    assert (pathlib.Path(deleted["reports"]["lane-01"]) / pathlib.Path(result["report"]).name).is_file()


def test_other_publishers_repository_is_submitted_by_push(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    _, lane, head = _lane(flow)
    _reviewed(lane, head)
    monkeypatch.setattr(publisher_gate, "can_publish", lambda _repo: False)
    monkeypatch.chdir(lane["worktree"])
    code, _, err = flow.atk("lane", "submit")
    assert code == 2 and "git fetch" in err, "枝で渡すため、公開済みの統合先を取得しに行く"


def test_an_answered_uwi_stops_before_the_target_changes_until_it_is_read(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    """読んだ判定がなければ、事前の確認でも本実行でも、統合先を変える前に投稿と再実行の形を示す。  pyfltr: allow-comment"""
    wi, uwi = _add_awi(flow, "first"), _answered_uwi(flow, "Bを少し変えた形でお願いします")
    lane = _create_lane(flow, "lane-01", wi, uwi)
    head = _implement(flow, lane, wi)
    _reviewed(lane, head)
    base = git_repository.git_output(flow.repo, "rev-parse", "main")
    monkeypatch.chdir(lane["worktree"])
    monkeypatch.setenv("AI_AGENT", "1")
    for options in (["--check-only"], []):
        code, _, err = flow.atk("lane", "submit", "--adopt", uwi, *options)
        assert code == 2 and "Bを少し変えた形でお願いします" in err, err
        assert git_repository.git_output(flow.repo, "rev-parse", "main") == base and _state(flow, uwi) == "processing"
    answered = _answer_options(err, "src/first.pyの値")
    flow.ok("lane", "submit", "--adopt", uwi, *answered, "--check-only")
    result = json.loads(flow.ok("lane", "submit", "--adopt", uwi, *answered))
    assert result["integrated_head"] == head and (_state(flow, wi), _state(flow, uwi)) == ("adopted", "adopted")
    assert "回答の反映先: src/first.pyの値" in entries.entry_path(flow.notes, uwi).read_text(encoding="utf-8")


def test_an_answer_rewritten_after_the_target_changed_is_read_before_closing(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    wi, uwi = _add_awi(flow, "first"), _answered_uwi(flow, "A")
    lane = _create_lane(flow, "lane-01", wi, uwi)
    head = _implement(flow, lane, wi)
    _reviewed(lane, head)
    monkeypatch.chdir(lane["worktree"])
    monkeypatch.setenv("AI_AGENT", "1")
    answered = _answer_options(flow.atk("lane", "submit", "--adopt", uwi)[2], "src/first.pyの値")
    finalize = lane_integration._finalize  # pylint: disable=protected-access

    def rewritten(*args: Any) -> None:
        def add(_data: dict[str, Any], body: str) -> str:
            thread = uwi_thread.parse(body)
            return dataclasses.replace(thread, posts=(*thread.posts, uwi_thread.user_post("やはりBにします"))).render()

        _edit_elsewhere(flow, uwi, add)
        finalize(*args)

    with monkeypatch.context() as patch:
        patch.setattr(lane_integration, "_finalize", rewritten)
        code, _, err = flow.atk("lane", "submit", "--adopt", uwi, *answered)
    assert code == 2 and "やはりBにします" in err, err
    assert git_repository.git_output(flow.repo, "rev-parse", "main") == head
    assert (_state(flow, wi), _state(flow, uwi)) == ("processing", "processing"), "1件も閉じずに止まる"
    result = json.loads(flow.ok("lane", "submit", "--adopt", uwi, *_answer_options(err, "")))
    assert result["phase"] == "integrated" and (_state(flow, wi), _state(flow, uwi)) == ("adopted", "adopted")


@pytest.mark.parametrize("command", ["report", "integrate", "handoff", "recover", "merge-release"])
def test_removed_commands_name_their_replacement(flow: _Flow, command: str) -> None:
    code, _, err = flow.atk("lane", command, "--record", "/tmp/record.json")
    assert code == 2 and "何も変えていない" in err, err
    assert "atk lane submit" in err or "atk lane delete --suspend" in err or "atk run-script merge-release" in err
