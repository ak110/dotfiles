import json
import pathlib
import shutil
import subprocess
from typing import Any

import pytest

from agent_toolkit._atk import (
    lane_claims,
    lane_merge_queue,
    lane_push,
    lane_records,
    lane_stage,
    plans_wi_review,
)
from agent_toolkit._atk.wi import entries, frontmatter, merge_verification, partial_record, sync
from agent_toolkit._plan import locations
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_push_support import (
    _advance_base,
    _bare_origin,
    _delete,
    _finished,
    _queued_lane_with_two_wis,
    _ready_handoff,
    _states,
    _submit,
    _use_queue,
)
from agent_toolkit._testing.process_flow_support import (
    _add_awi,
    _answer_options,
    _answered_uwi,
    _claim,
    _create_lane,
    _edit_elsewhere,
    _Flow,
    _implement,
)
from agent_toolkit._testing.process_flow_support import _flow as _flow

pytestmark = [
    pytest.mark.usefixtures("own_process_tree"),
    pytest.mark.cpu_limit(4.0, reason="実Gitで3件を割り当て、送信・CI待ち・再開・一括返却までを試す。"),
]


@pytest.mark.parametrize("failing", [False, True])
def test_the_review_table_is_saved_for_the_worker_who_continues_a_returned_branch(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, failing: bool
) -> None:
    wi, record, _, _, args = _ready_handoff(flow, monkeypatch)
    table = locations.working_plans_root() / f"wi-{record['initial_head'][:10]}-{pathlib.Path(wi).stem}.exec-review.tsv"
    table.parent.mkdir(parents=True, exist_ok=True)
    table.write_bytes(b"review\n")
    if failing:
        unreachable = subprocess.CalledProcessError(128, ["git", "pull"])
        monkeypatch.setattr(plans_wi_review, "archive_review", lambda *_args: (_ for _ in ()).throw(unreachable))
    code, out, err = flow.atk(*args)
    assert code == 0 and json.loads(out)["phase"] == "submitted", err
    assert _states(flow, [wi]) == ["inbox"] and _finished(record) == [wi]
    saved = list(flow.notes.glob(f"plans/*/*/{table.name}"))
    if failing:
        assert saved == [] and table.read_bytes() == b"review\n"
        assert "atk review-records commit" in err
        return
    flow.assert_notes_synced()
    assert not table.exists() and [path.read_bytes() for path in saved] == [b"review\n"]
    flow.ok("review-records", "checkout", str(saved[0]))
    assert table.read_bytes() == b"review\n"


def test_next_part_is_handed_off_after_the_previous_one_is_published(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    _, record, bare, head, args = _ready_handoff(flow, monkeypatch)
    flow.ok(*args)
    following = _add_awi(flow, "second")
    flow.ok("wi", "start-processing", following, "--target-repo", str(flow.repo))
    path = pathlib.Path(record["record_path"])
    saved = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps(saved | {"wis": [following]}), encoding="utf-8")
    tree = pathlib.Path(record["worktree"])
    (tree / "second").write_text("続き", encoding="utf-8")
    args[args.index("--reviewed-head") + 1] = successor = git_repository.commit_all(tree, f"feat: 続き\n\nWI: {following}")
    code, _, err = flow.atk(*args)
    assert code == 2 and "まだ取り込まれていない" in err, err
    checked = json.loads(flow.ok(*args, "--check-only"))
    assert "まだ取り込まれていない" in checked["waiting"] and "report" not in checked
    assert [row.partition(":")[0] for row in checked["treatments"]] == [following]
    _advance_base(flow, bare, "elsewhere", message="feat: 別のレーン\n\nWI: 20261001-000000-009.md")
    git_repository.git_output(tree, "fetch", "--quiet", str(bare), "main")
    git_repository.git_output(tree, "merge", "--quiet", "--no-edit", "FETCH_HEAD")
    merged = _submit(flow, git_repository.git_output(tree, "rev-parse", "HEAD"))
    assert json.loads(flow.ok(*merged, "--check-only"))["treatments"] == checked["treatments"]
    landed = git_repository.git_output(bare, "rev-parse", "refs/heads/main")
    elsewhere = _add_awi(flow, "third")
    flow.ok("wi", "start-processing", elsewhere, "--target-repo", str(flow.repo))
    path.write_text(
        json.dumps(json.loads(path.read_text(encoding="utf-8")) | {"wis": [following, elsewhere]}), encoding="utf-8"
    )
    adopted = json.loads(flow.ok(*merged, "--check-only", "--adopt", f"{elsewhere}={landed}"))["treatments"]
    assert any(row.startswith(f"{elsewhere}: 採用") for row in adopted)
    path.write_text(json.dumps(json.loads(path.read_text(encoding="utf-8")) | {"wis": [following]}), encoding="utf-8")
    git_repository.run_git(tree, "reset", "--quiet", "--hard", successor)
    git_repository.run_git(bare, "update-ref", "refs/heads/main", head)
    assert json.loads(flow.ok(*args))["branch"] == f"handoff/lane-01-{successor}"
    assert json.loads(path.read_text(encoding="utf-8"))["handoff"]["finished"] == [following]


@pytest.mark.parametrize("interrupted", [False, True])
@pytest.mark.parametrize("merged", [False, True])
def test_work_without_commits_ends_while_the_previous_branch_waits(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, *, merged: bool, interrupted: bool
) -> None:
    first, second, third = (_add_awi(flow, title) for title in ("first", "second", "third"))
    record = _create_lane(flow, "lane-01", first, second, third)
    bare = _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
    head = _implement(flow, record, first)
    handed = json.loads(flow.ok(*_submit(flow, head, "--continue", second, "--continue", third)))
    tree, path = pathlib.Path(record["worktree"]), pathlib.Path(record["record_path"])
    following = _implement(flow, record, second)
    code, _, err = flow.atk(*_submit(flow, following, "--reject", f"{third}=不要になった"))
    assert code == 2 and "まだ取り込まれていない" in err, err
    assert _states(flow, [first, second, third]) == ["inbox", "processing", "processing"]
    git_repository.run_git(tree, "reset", "--quiet", "--hard", head)
    if merged:
        _advance_base(flow, bare, "elsewhere", message="feat: 別のレーン\n\nWI: 20261001-000000-009.md")
        git_repository.git_output(tree, "fetch", "--quiet", str(bare), "main")
        git_repository.git_output(tree, "merge", "--quiet", "--no-edit", "FETCH_HEAD")
    tip = git_repository.git_output(tree, "rev-parse", "HEAD")
    code, _, err = flow.atk(*_submit(flow, tip, "--continue", second, "--continue", third))
    assert merged is (code == 2 and "まだ取り込まれていない" in err), err

    args = _submit(flow, tip, "--reject", f"{second}=不要になった", "--continue", third)
    if interrupted:
        with monkeypatch.context() as patch:
            patch.setattr(lane_push, "_return", lambda *_args: (_ for _ in ()).throw(OSError("返却の前に停止")))
            assert flow.atk(*args)[0] == 2
    result = json.loads(flow.ok(*args))
    assert result["branch"] == handed["branch"] and result["head"] == head
    assert third in result["next_action"]
    assert json.loads(flow.ok(*args)) == result
    assert _states(flow, [first, second, third]) == ["inbox", "rejected", "processing"]
    assert _delete(flow, record)[0] != 0, "続けるWIがあるレーンは回収しない"

    flow.ok(*_submit(flow, tip, "--leave", third))
    assert _states(flow, [first, second, third]) == ["inbox", "rejected", "inbox"]
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert _finished(record) == [first] and lane_claims.waiting(saved) == {first: handed["branch"]}
    assert lane_stage.stage(saved) is lane_stage.Stage.SUBMITTED
    assert (
        git_repository.git_output(bare, "for-each-ref", "--format=%(refname:short)", "refs/heads/handoff") == handed["branch"]
    )
    code, deleted = _delete(flow, record)
    assert code == 0 and deleted["removed"] == ["lane-01"], deleted


def test_merge_naming_a_wi_is_handed_over_only_after_the_previous_branch_lands(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second, third = (_add_awi(flow, title) for title in ("first", "second", "third"))
    record = _create_lane(flow, "lane-01", first, second, third)
    bare = _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
    handed = json.loads(flow.ok(*_submit(flow, _implement(flow, record, first), "--continue", second, "--continue", third)))
    tree, path = pathlib.Path(record["worktree"]), pathlib.Path(record["record_path"])
    _advance_base(flow, bare, "elsewhere", message="feat: 別のレーン\n\nWI: 20261001-000000-009.md")
    git_repository.git_output(tree, "fetch", "--quiet", str(bare), "main")
    git_repository.git_output(tree, "merge", "--quiet", "--no-ff", "-m", f"Merge develop\n\nWI: {second}", "FETCH_HEAD")
    saved = path.read_text(encoding="utf-8")

    merged = _submit(flow, git_repository.git_output(tree, "rev-parse", "HEAD"), "--adopt", second, "--continue", third)
    code, _, err = flow.atk(*merged)

    assert code == 2 and "まだ取り込まれていない" in err, err
    assert _states(flow, [first, second, third]) == ["inbox", "processing", "processing"]
    assert path.read_text(encoding="utf-8") == saved
    assert (
        git_repository.git_output(bare, "for-each-ref", "--format=%(refname:short)", "refs/heads/handoff") == handed["branch"]
    )


@pytest.mark.parametrize("gone", ["unassigned", "rejected"])
def test_ended_lane_does_not_continue_a_wi_that_left_it(flow: _Flow, monkeypatch: pytest.MonkeyPatch, gone: str) -> None:
    first, second, third = (_add_awi(flow, title) for title in ("first", "second", "third"))
    record = _create_lane(flow, "lane-01", first, second, third)
    _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
    head = _implement(flow, record, first)
    flow.ok(*_submit(flow, head, "--continue", second, "--continue", third))
    if gone == "unassigned":
        _create_lane(flow, "lane-01", first, second)
    else:
        flow.ok("wi", "reject", third, "--note", "不要になった", "--target-repo", str(flow.repo))
    states = _states(flow, [third])

    args = _submit(flow, head, "--reject", f"{second}=不要になった")
    result = json.loads(flow.ok(*args))

    assert third not in result["next_action"] and "取り込み待ち" in result["next_action"]
    assert json.loads(flow.ok(*args)) == result
    assert _states(flow, [third]) == states == ["inbox" if gone == "unassigned" else "rejected"]


def test_previous_branch_that_lands_before_the_rerun_of_a_stopped_submission_stays_recorded(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second, record, bare = _queued_lane_with_two_wis(flow, monkeypatch)
    head = _implement(flow, record, first)
    handed = json.loads(flow.ok(*_submit(flow, head, "--continue", second)))
    args = _submit(flow, head, "--reject", f"{second}=不要になった")
    with monkeypatch.context() as patch:
        patch.setattr(lane_push, "_finish", lambda *_args: (_ for _ in ()).throw(OSError("記録の前に停止")))
        assert flow.atk(*args)[0] == 2
    assert _states(flow, [first, second]) == ["inbox", "rejected"]
    git_repository.run_git(bare, "update-ref", "refs/heads/main", head)
    git_repository.run_git(flow.repo, "merge", "--quiet", "--ff-only", head)
    flow.ok("wi", "start-processing", first, "--target-repo", str(flow.repo))
    flow.ok("wi", "adopt", first, "--note", "取り込んだ", "--commit", head, "--target-repo", str(flow.repo))

    flow.ok(*args)

    handoff = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))["handoff"]
    assert (handoff["merge_branch"], handoff["finished"]) == (handed["branch"], [first])
    code, deleted = _delete(flow, record)
    assert code == 0 and deleted["removed"] == ["lane-01"], deleted


def test_a_change_of_another_lane_is_kept_until_it_is_published(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    wi = _add_awi(flow, "first")
    record = _create_lane(flow, "lane-01", wi)
    bare = _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
    tree = pathlib.Path(record["worktree"])
    (tree / "other").write_text("別のレーンの変更", encoding="utf-8")
    other = git_repository.commit_all(tree, "feat: 別のレーン\n\nWI: 20261001-000000-009.md")
    args = _submit(flow, _implement(flow, record, wi))
    for options in (["--check-only"], []):
        code, _, err = flow.atk(*args, *options)
        assert code == 2 and "20261001-000000-009.md" in err, err
        assert "origin/main）に入るまで待つ" in err and "誤って含めたなら" in err, err
        assert "直して" not in err and err.count("`atk lane submit`を再実行") == 1, err
    assert not git_repository.git_output(bare, "for-each-ref", "refs/heads/handoff")
    git_repository.run_git(tree, "push", "--quiet", str(bare), f"{other}:refs/heads/main")
    assert [row.partition(":")[0] for row in json.loads(flow.ok(*args, "--check-only"))["treatments"]] == [wi]


def test_a_recorded_partial_result_of_an_unassigned_wi_is_handed_off(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    wi, original = (_add_awi(flow, title) for title in ("split", "original"))
    record = _create_lane(flow, "lane-01", wi)
    _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
    tree = pathlib.Path(record["worktree"])
    (tree / "part").write_text("元のWIの一部", encoding="utf-8")
    git_repository.commit_all(tree, f"feat: 一部\n\nWI: {original}（一部）")
    head = _implement(flow, record, wi)
    code, _, err = flow.atk(*_submit(flow, head), "--check-only")
    assert code == 2 and original in err and "（一部）" not in err and partial_record.body(head).strip() in err, err
    draft = flow.tmp / "partial.md"
    draft.write_text(partial_record.body(head), encoding="utf-8")
    flow.ok("wi", "edit", original, "--target-repo=github.com/test/repo", "--append", "--body-file", str(draft))
    flow.ok(*_submit(flow, head))
    assert _finished(record) == [wi] and _states(flow, [original]) == ["inbox"]


def test_check_shows_mistakes_while_the_previous_branch_waits(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second, record, bare = _queued_lane_with_two_wis(flow, monkeypatch)
    flow.ok(*_submit(flow, _implement(flow, record, first), "--continue", second))
    tree = pathlib.Path(record["worktree"])
    malformed = "空行がない\n空行がない\n\nCo-Authored-By: テスト用モデル <noreply@example.com>"
    base = record["initial_head"]
    published = git_repository.git_output(tree, "commit-tree", f"{base}^{{tree}}", "-p", base, "-m", malformed)
    git_repository.run_git(tree, "push", "--quiet", str(bare), f"{published}:refs/heads/main")
    git_repository.run_git(tree, "merge", "--quiet", "--no-edit", published)
    (tree / "clash").write_text("続き", encoding="utf-8")
    head = git_repository.commit_all(tree, f"feat: WIの行がない続き\n{malformed}")
    _advance_base(flow, bare, "clash")
    saved = pathlib.Path(record["record_path"]).read_text(encoding="utf-8")
    code, _, err = flow.atk(*_submit(flow, head), "--check-only")
    assert code == 2 and all(text in err for text in ("`WI:`の行がない", "- clash", "まだ取り込まれていない")), err
    assert second in err and first not in err
    assert head[:12] in err and published[:12] not in err
    assert pathlib.Path(record["record_path"]).read_text(encoding="utf-8") == saved


@pytest.mark.parametrize("label", ["続きのブランチ", "続きの\u679d"], ids=["今の行", "2026年12月25日までの行"])
def test_returned_change_is_handed_off_again(flow: _Flow, monkeypatch: pytest.MonkeyPatch, label: str) -> None:
    wi, record, _, _, args = _ready_handoff(flow, monkeypatch)
    branch = json.loads(flow.ok(*args))["branch"]
    with sync.local_save(False):
        lane_merge_queue._edit([wi], "test: 戻す", lambda data, body: (data, f"{body}\n{label}: `{branch}`\n"), branch=branch)
    flow.ok("wi", "start-processing", wi, "--target-repo", str(flow.repo))
    assert json.loads(flow.ok(*args))["branch"] == branch
    assert "merge_branch: " in entries.entry_path(flow.notes, wi).read_text(encoding="utf-8")
    tree = pathlib.Path(record["worktree"])
    (tree / "fix").write_text("直し", encoding="utf-8")
    args[args.index("--reviewed-head") + 1] = git_repository.commit_all(tree, f"fix: 直し\n\nWI: {wi}")
    code, _, err = flow.atk(*args)
    assert code == 2 and "まだ取り込まれていない" in err, err


def test_assigning_the_lane_again_leaves_the_handed_off_wi_in_the_queue(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    wi, record, _, _, args = _ready_handoff(flow, monkeypatch)
    branch = json.loads(flow.ok(*args))["branch"]
    added = _add_awi(flow, "second")

    def assign() -> dict[str, Any]:
        names = [value for name in (wi, added) for value in ("--wi", name)]
        return json.loads(flow.ok("lane", "create", "--integration-worktree", str(flow.repo), "--lane", "lane-01", *names))

    result = assign()
    assert result["started_wis"] == [added] and [row["wi"] for row in result["not_started_wis"]] == [wi]
    flow.ok("wi", "return-to-inbox", added, "--target-repo", str(flow.repo))
    assert assign()["started_wis"] == [added], "渡した後に`inbox`へ戻ったWIには着手する"
    shutil.rmtree(record["worktree"])
    assert pathlib.Path(assign()["worktree"]).is_dir()
    assert _states(flow, [wi, added]) == ["inbox", "processing"]
    assert f"merge_branch: {branch}" in entries.entry_path(flow.notes, wi).read_text(encoding="utf-8")
    with sync.local_save(False):
        lane_merge_queue._edit(
            [wi], "test: 戻す", lambda data, body: (data, f"{body}\n続きのブランチ: `{branch}`\n"), branch=branch
        )
    assert assign()["started_wis"] == [wi], "マージキューから戻ったWIには着手する"
    assert _states(flow, [wi, added]) == ["processing", "processing"]


@pytest.mark.parametrize("claimant", ["nobody", "elsewhere", "lane"])
def test_only_the_lane_itself_reopens_a_handoff_by_claiming_a_released_wi(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, claimant: str
) -> None:
    released = _add_awi(flow, "second")
    first = _add_awi(flow, "first")
    record = _create_lane(flow, "lane-01", first, released)
    _bare_origin(flow, monkeypatch)
    head = _implement(flow, record, first)
    monkeypatch.setattr(merge_verification, "check", lambda _text, *, head: merge_verification.Verification(f"CI成功: {head}"))
    report = flow.tmp / "result"
    report.write_text("検証と実行レビューに合格した。", encoding="utf-8")
    flow.ok(*_submit(flow, head, "--result", str(report), "--leave", released))
    path = pathlib.Path(record["record_path"])
    if claimant == "elsewhere":
        owner = {
            "id": "0" * 32,
            "host": "another-host",
            "user": "other",
            "system": "Linux",
            "kind": "agent",
            "session": "other",
        }
        entry = entries.entry_path(flow.notes, released)
        data, body = frontmatter.parse_frontmatter(entry.read_text(encoding="utf-8")) or ({}, "")
        with sync.local_save(False), sync.DEFAULT_STORAGE.mutation(flow.notes, push_pending=True) as mutation:
            entry.write_text(
                frontmatter.serialize_frontmatter(dict(data) | {"state": "processing", "owner": owner}, body), encoding="utf-8"
            )
            mutation.commit("test: 着手", [str(entry.relative_to(flow.notes))])
    elif claimant == "lane":
        names = [value for name in (first, released) for value in ("--wi", name)]
        flow.ok("lane", "create", "--integration-worktree", str(flow.repo), "--lane", "lane-01", *names)

    stage = lane_stage.stage(json.loads(path.read_text(encoding="utf-8")))

    code, out, err = flow.atk("lane", "delete", "--record", str(path))
    if claimant == "lane":
        assert stage is lane_stage.Stage.WORKING
        assert code != 0 and path.is_file(), (out, err)
    else:
        assert stage is lane_stage.Stage.SUBMITTED
        assert code == 0 and json.loads(out)["removed"] == ["lane-01"], (out, err)


def test_a_returned_change_whose_new_handoff_stops_is_not_taken_as_finished(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    wi, record, _, _, args = _ready_handoff(flow, monkeypatch)
    branch = json.loads(flow.ok(*args))["branch"]
    with sync.local_save(False):
        lane_merge_queue._edit(
            [wi], "test: 戻す", lambda data, body: (data, f"{body}\n続きのブランチ: `{branch}`\n"), branch=branch
        )
    flow.ok("wi", "start-processing", wi, "--target-repo", str(flow.repo))
    failed = merge_verification.FailedCiError("CIが成功していない", next_action="直す")
    with monkeypatch.context() as patch:
        patch.setattr(merge_verification, "check", lambda _text, *, head: (_ for _ in ()).throw(failed))
        for _ in range(2):
            code, _, err = flow.atk(*args)
            assert code == 2 and "CIが成功していない" in err, err
        assert _states(flow, [wi]) == ["processing"]
        assert "handoff_pending" in json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    flow.ok(*args)
    assert _states(flow, [wi]) == ["inbox"] and _finished(record) == [wi]


def test_a_handoff_stopped_by_the_previous_version_is_finished(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    wi, record, _, head, args = _ready_handoff(flow, monkeypatch)
    path = pathlib.Path(record["record_path"])
    pending = {"head": head, "merge_branch": f"handoff/lane-01-{head}", "finished": [wi], "unfinished": []}
    saved = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps(saved | {"handoff_pending": pending}), encoding="utf-8")
    assert json.loads(flow.ok(*args))["phase"] == "submitted"
    assert _states(flow, [wi]) == ["inbox"] and _finished(record) == [wi]


def test_a_commit_of_an_answered_uwi_is_refused_before_asking_to_read_the_answer(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    wi, uwi = _add_awi(flow, "first"), _answered_uwi(flow, "Bを少し変えた形でお願いします")
    record = _create_lane(flow, "lane-01", wi, uwi)
    bare = _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
    _implement(flow, record, wi)
    tree = pathlib.Path(record["worktree"])
    (tree / "answered.py").write_text("B = 2\n", encoding="utf-8")
    head = git_repository.commit_all(tree, f"feat: 回答のとおりに変えた\n\nWI: {uwi}")
    monkeypatch.setenv("AI_AGENT", "1")
    for options in (["--check-only"], []):
        code, _, err = flow.atk(*_submit(flow, head), *options)
        assert code == 2 and "UWIのコミットはブランチで渡せない" in err and f"--adopt {uwi}" in err, err
        assert "--answer-dispositions" not in err and not git_repository.git_output(bare, "for-each-ref", "refs/heads/handoff")
    git_repository.run_git(tree, "commit", "--quiet", "--amend", "-m", f"feat: 回答のとおりに変えた\n\nWI: {wi}")
    args = [*_submit(flow, head), "--adopt", uwi]
    flow.ok(*args, *_answer_options(flow.atk(*args)[2], "answered.py"))
    assert _states(flow, [wi, uwi]) == ["inbox", "adopted"]


def test_cleanup_keeps_lane_when_one_returned_wi_is_restarted(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second, record, _ = _queued_lane_with_two_wis(flow, monkeypatch)
    _implement(flow, record, first)
    head = _implement(flow, record, second)
    branch = json.loads(flow.ok(*_submit(flow, head)))["branch"]
    reason = flow.tmp / "reason"
    reason.write_text("競合した", encoding="utf-8")
    flow.ok(
        "lane",
        "unqueue",
        "--worktree",
        str(flow.repo),
        "--target-branch",
        "main",
        "--branch",
        branch,
        "--reason-file",
        str(reason),
    )
    flow.ok("wi", "start-processing", second, "--target-repo", str(flow.repo))
    assert _states(flow, [first, second]) == ["inbox", "processing"]
    row = json.loads(flow.ok("lane", "list", "--summary"))
    assert row["delete_action"] == "retained" and second in row["reason"]
    assert _delete(flow, record)[0] == 1
    code, out, _ = flow.atk("lane", "delete")
    assert code == 1 and second in json.loads(out)["retained"][0]["reason"]
    assert pathlib.Path(record["record_path"]).is_file()
    assert lane_records.git(pathlib.Path(record["worktree"]), "rev-parse", record["branch"]) == head


@pytest.mark.parametrize("progress", ["claimed", "adopted"])
def test_handed_off_lane_is_removed_whatever_the_publisher_does(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, progress: str
) -> None:
    wi, record, bare, head, args = _ready_handoff(flow, monkeypatch)
    flow.ok(*args)

    def edit(data: dict[str, Any], body: str) -> str:
        if progress == "adopted":
            data["state"] = "adopted"
            return body
        _claim(data, body)
        return body

    _edit_elsewhere(flow, wi, edit)
    if progress != "claimed":
        git_repository.run_git(bare, "update-ref", "-d", f"refs/heads/handoff/lane-01-{head}")
    draft = pathlib.Path(record["worktree"]) / "draft"
    draft.write_text("未コミット", encoding="utf-8")
    code, result = _delete(flow, record)
    assert code == 1 and "未コミットまたは未追跡" in result["retained"][0]["reason"]
    draft.unlink()
    code, result = _delete(flow, record)
    assert code == 0 and result["removed"] == ["lane-01"], result
    assert "returned_wis" not in result


def test_stopped_handoff_finishes_after_publisher_started(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    wi, record, _, _, args = _ready_handoff(flow, monkeypatch)
    save = lane_records.save

    def stopped(path: pathlib.Path, value: dict[str, Any]) -> None:
        if "handoff" in value:
            raise OSError("登録を保存できない")
        save(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(lane_records, "save", stopped)
        assert flow.atk(*args)[0] != 0
    _edit_elsewhere(flow, wi, _claim)
    before = git_repository.git_output(flow.notes, "rev-parse", "HEAD")
    code, out, err = flow.atk(*args)
    assert code == 0 and json.loads(out)["phase"] == "submitted" and _finished(record) == [wi], err
    assert git_repository.git_output(flow.notes, "rev-parse", "HEAD") == before
    code, result = _delete(flow, record)
    assert code == 0 and result["removed"] == ["lane-01"], result


def test_a_wi_continued_after_a_handoff_never_leaves_its_worker(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second, record, bare = _queued_lane_with_two_wis(flow, monkeypatch)
    head = _implement(flow, record, first)
    args = _submit(flow, head, "--continue", second)
    before = entries.entry_path(flow.notes, second).read_text(encoding="utf-8")
    result = json.loads(flow.ok(*args))
    assert f"{second}の残りを同じレーンで" in result["next_action"] and "返して終える" not in result["next_action"]
    assert json.loads(flow.ok(*args))["next_action"] == result["next_action"]
    assert _states(flow, [first, second]) == ["inbox", "processing"]
    assert entries.entry_path(flow.notes, second).read_text(encoding="utf-8") == before, "所有者も変えない"
    assert json.loads(flow.ok(*args))["head"] == head
    git_repository.run_git(bare, "update-ref", "refs/heads/main", head)
    flow.ok("wi", "adopt", first, "--target-repo", str(flow.repo))
    successor = _implement(flow, record, second)
    assert "`取り込み待ち`" in json.loads(flow.ok(*_submit(flow, successor)))["next_action"]
    assert _states(flow, [first, second]) == ["adopted", "inbox"] and _finished(record) == [second]


def test_a_continued_wi_left_in_the_inbox_is_started_again(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second, record, bare = _queued_lane_with_two_wis(flow, monkeypatch)
    args = _submit(flow, _implement(flow, record, first), "--continue", second)
    for _ in range(2):
        flow.ok("wi", "return-to-inbox", second, "--target-repo", str(flow.repo))
        flow.ok(*args)
        assert _states(flow, [first, second]) == ["inbox", "processing"]
        saved = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
        assert second in lane_records.held_wis(saved)
    assert git_repository.git_output(bare, "for-each-ref", "refs/heads/handoff")


@pytest.mark.parametrize("retry", [False, True])
def test_continue_respects_reassignment_in_the_same_session(flow: _Flow, monkeypatch: pytest.MonkeyPatch, retry: bool) -> None:
    first, second, record, bare = _queued_lane_with_two_wis(flow, monkeypatch)
    args = _submit(flow, _implement(flow, record, first), "--continue", second)
    if retry:
        flow.ok(*args)
    flow.ok("wi", "return-to-inbox", second, "--target-repo", str(flow.repo))
    monkeypatch.setattr(lane_records, "lane_limit", lambda *_args, **_kwargs: 2)
    _create_lane(flow, "lane-02", second)
    before = entries.entry_path(flow.notes, second).read_bytes()
    code, _, err = flow.atk(*args)
    assert code == 2 and second in err, err
    assert entries.entry_path(flow.notes, second).read_bytes() == before
    assert bool(git_repository.git_output(bare, "for-each-ref", "refs/heads/handoff")) == retry


def test_a_continued_wi_put_on_hold_stops_before_the_push(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second, record, bare = _queued_lane_with_two_wis(flow, monkeypatch)
    args = _submit(flow, _implement(flow, record, first), "--continue", second)
    flow.ok("wi", "hold", second, "--target-repo", str(flow.repo))
    code, _, err = flow.atk(*args)
    assert code == 2 and f"{second}（hold）" in err, err
    assert _states(flow, [first, second]) == ["processing", "hold"]
    assert not git_repository.git_output(bare, "for-each-ref", "refs/heads/handoff")


def test_a_continued_wi_started_elsewhere_stops_before_any_change(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second, record, bare = _queued_lane_with_two_wis(flow, monkeypatch)
    args = _submit(flow, _implement(flow, record, first), "--continue", second)
    path = entries.entry_path(flow.notes, second)
    data, body = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8")) or ({}, "")
    data["owner"] = {**data["owner"], "id": "0" * 32, "host": "elsewhere", "session": "another-session"}
    path.write_text(frontmatter.serialize_frontmatter(data, body), encoding="utf-8")
    code, _, err = flow.atk(*args)
    assert code == 2 and second in err and "elsewhere" in err, err
    assert _states(flow, [first, second]) == ["processing", "processing"]
    assert not git_repository.git_output(bare, "for-each-ref", "refs/heads/handoff")


def test_continue_starts_none_if_one_wi_is_claimed_after_preview(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second, third = (_add_awi(flow, title) for title in ("first", "second", "third"))
    record = _create_lane(flow, "lane-01", first, second, third)
    _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
    args = _submit(flow, _implement(flow, record, first), "--continue", second, "--continue", third)
    flow.ok("wi", "return-to-inbox", second, third, "--target-repo", str(flow.repo))
    claim = lane_claims.claim

    def race(*args: Any, **kwargs: Any) -> lane_claims.Claims:
        _edit_elsewhere(flow, second, _claim, pull=False)
        return claim(*args, **kwargs)

    monkeypatch.setattr(lane_claims, "claim", race)
    code, _, err = flow.atk(*args)
    assert code == 2 and second in err, err
    assert _states(flow, [second, third]) == ["processing", "inbox"]
    saved = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    assert not {second, third} & lane_records.held_wis(saved)


@pytest.mark.parametrize(
    ("option", "publisher"), [("--discard", "flow-owner"), ("--force", "flow-owner"), ("--discard", "other")]
)
def test_deleting_a_lane_leaves_the_publishers_claim_intact(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, option: str, publisher: str
) -> None:
    wi, record, _, _, args = _ready_handoff(flow, monkeypatch)
    flow.ok(*args)
    with monkeypatch.context() as patch:
        patch.setenv(lane_records.SESSION_ENV, publisher)
        patch.setenv("CLAUDE_CODE_SESSION_ID", publisher)
        flow.ok("wi", "start-processing", wi, "--target-repo", str(flow.repo))
    before = entries.entry_path(flow.notes, wi).read_bytes()
    assert _states(flow, [wi]) == ["processing"]

    result = json.loads(flow.ok("lane", "delete", "--record", record["record_path"], option))

    assert result["removed"] == ["lane-01"]
    assert entries.entry_path(flow.notes, wi).read_bytes() == before


@pytest.mark.parametrize("restart", ["lane-create", "start-processing"])
@pytest.mark.parametrize("returned_first", [True, False], ids=["returned-then-submitted", "submitted-then-returned"])
def test_handoff_with_a_returned_wi_is_collectable_until_the_lane_restarts_it(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, returned_first: bool, restart: str
) -> None:
    def put_back() -> None:
        flow.ok("wi", "return-to-inbox", second, "--target-repo", str(flow.repo))

    def check(stage: lane_stage.Stage, action: str) -> None:
        assert lane_stage.stage(json.loads(path.read_text(encoding="utf-8"))) is stage
        assert json.loads(flow.ok("lane", "list", "--summary"))["delete_action"] == action

    first, second = (_add_awi(flow, title) for title in ("first", "second"))
    _create_lane(flow, "lane-01", first, second)
    [row] = lane_records.list_resources()["records"]
    record, path = row["record"], pathlib.Path(row["record_path"])
    tree = pathlib.Path(record["worktree"])
    _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
    head = _implement(flow, record, first)
    if returned_first:
        put_back()
        flow.ok(*_submit(flow, head))
    else:
        flow.ok(*_submit(flow, head, "--continue", second))
        check(lane_stage.Stage.WORKING, "retained")
        put_back()
    assert not lane_records.is_ancestor(flow.repo, head, "main"), "取り込みの前で、手元の統合先も遅れている"
    check(lane_stage.Stage.SUBMITTED, "removable")

    (tree / "draft").write_text("未コミット", encoding="utf-8")
    assert "未コミットまたは未追跡" in _delete(flow, record)[1]["retained"][0]["reason"]
    later = git_repository.commit_all(tree, "feat: 渡した後の変更")
    assert "統合先へ含まれない変更" in _delete(flow, record)[1]["retained"][0]["reason"]

    if restart == "lane-create":
        _create_lane(flow, "lane-01", first, second)
    else:
        flow.ok("wi", "start-processing", second, "--target-repo", str(flow.repo))
    assert _states(flow, [first, second]) == ["inbox", "processing"]
    git_repository.run_git(tree, "reset", "--hard", head)
    check(lane_stage.Stage.WORKING, "retained")
    assert _delete(flow, record)[0] == 1
    if restart == "start-processing":
        return
    put_back()
    check(lane_stage.Stage.SUBMITTED, "removable")

    git_repository.run_git(tree, "reset", "--hard", later)
    git_repository.run_git(flow.repo, "merge", "--ff-only", later)
    flow.ok("wi", "adopt", first, "--target-repo", str(flow.repo))
    assert _delete(flow, record)[1]["removed"] == ["lane-01"], "渡した先端と違っても、統合先に入っていれば回収する"


@pytest.mark.parametrize("submitted", ["before-the-other-lane", "after-the-other-lane"])
@pytest.mark.parametrize("other_lane", ["working", "submitted", "removed"])
def test_a_returned_wi_taken_by_another_lane_does_not_hold_the_submitted_lane(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, submitted: str, other_lane: str
) -> None:
    first, second, record, _ = _queued_lane_with_two_wis(flow, monkeypatch)
    flow.ok("wi", "return-to-inbox", second, "--target-repo", str(flow.repo))
    args = _submit(flow, _implement(flow, record, first))
    monkeypatch.setattr(lane_records, "lane_limit", lambda *_args, **_kwargs: 2)
    if submitted == "before-the-other-lane":
        flow.ok(*args)
    taker = _create_lane(flow, "lane-02", second)
    if other_lane != "working":
        other = _submit(flow, _implement(flow, taker, second))
        other[other.index("lane-01")] = "lane-02"
        flow.ok(*other)
    if other_lane == "removed":
        assert _delete(flow, taker)[1]["removed"] == ["lane-02"]
    if submitted == "after-the-other-lane":
        flow.ok(*args)

    saved = json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))
    assert lane_stage.stage(saved) is lane_stage.Stage.SUBMITTED
    assert _delete(flow, record)[1]["removed"] == ["lane-01"]
    assert _states(flow, [first, second]) == ["inbox", "processing" if other_lane == "working" else "inbox"]
