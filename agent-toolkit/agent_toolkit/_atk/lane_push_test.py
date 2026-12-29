import json
import pathlib
import shutil
import subprocess
import sys
import types
from typing import Any

import pytest

from agent_toolkit._atk import (
    lane_merge_queue,
    lane_push,
    lane_records,
    lane_stage,
    lane_treatments,
    merge_queue_settings,
    place,
    plans_wi_review,
)
from agent_toolkit._atk.wait_ci_records import RunListError
from agent_toolkit._atk.wi import entries, frontmatter, merge_verification, partial_record, sync
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._plan import locations
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.process_flow_support import (
    _add_awi,
    _answer_options,
    _answered_uwi,
    _claim,
    _create_lane,
    _edit_elsewhere,
    _Flow,
    _implement,
    _stem,
)
from agent_toolkit._testing.process_flow_support import _flow as _flow

pytestmark = [
    pytest.mark.usefixtures("own_process_tree"),
    pytest.mark.cpu_limit(4.0, reason="実Gitで3件を割り当て、送信・CI待ち・再開・一括返却までを試す。"),
]


@pytest.mark.parametrize("incomplete", [False, True])
def test_a_pushed_lane_waits_for_ci_and_becomes_a_merge_awi(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, incomplete: bool
) -> None:
    wis = [_add_awi(flow, title) for title in ("first", "second", "third")]
    record = _create_lane(flow, "lane-01", *wis)
    tree = pathlib.Path(record["worktree"])
    bare = git_repository.init_bare_repository(flow.tmp / "lane-origin.git")
    git = lane_records.git
    sent = []

    def local(repo: pathlib.Path, *argv: str) -> str:
        if argv[0] == "push":
            sent.append(argv)
        return git(repo, *(str(bare) if value == "origin" else value for value in argv))

    monkeypatch.setattr(lane_records, "git", local)
    git(tree, "checkout", "--quiet", "--detach")
    (tree / "published").write_text("published", encoding="utf-8")
    published = git_repository.commit_all(tree, "feat: published\n\nWI: 20261221-000000-999.md")
    git(tree, "push", "--quiet", str(bare), f"{published}:refs/heads/main")
    git(tree, "checkout", "--quiet", record["branch"])
    for wi in wis[:2] if incomplete else wis:
        (tree / flow.titles[wi]).write_text(wi, encoding="utf-8")
        git_repository.commit_all(tree, f"feat: example\n\nWI: {wi}")
    git(tree, "merge", "--quiet", "--no-edit", published)
    (tree / "without-wi").write_text("fix", encoding="utf-8")
    git_repository.commit_all(tree, "fix: WIのない修正")
    head = git(tree, "rev-parse", "HEAD")
    report = flow.tmp / "result"
    report.write_text("検証と実行レビューに合格した。", encoding="utf-8")
    args = _submit(
        flow, head, "--result", str(report), "--note", f"{wis[0]}=採用の根拠", *(["--leave", wis[-1]] if incomplete else [])
    )
    outcomes: list[Exception | merge_verification.Verification | None] = []

    def ci(text: str, *, head: str) -> merge_verification.Verification:
        result = outcomes.pop(0)
        if isinstance(result, Exception):
            raise result
        return result or merge_verification.Verification(f"CI成功: {head}")

    monkeypatch.setattr(merge_verification, "check", ci)
    clock = [0.0]
    fake = types.SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(lane_push, "time", fake)
    before = git(flow.notes, "rev-parse", "HEAD")
    running = merge_verification.PendingCiError("実行中", registered=True)
    outcomes = [merge_verification.FailedCiError("CIが成功していない", next_action="取り込む")]
    code, out, err = flow.atk(*args)
    assert code == 2 and "失敗したジョブのログ" in err and "取り込む" not in err, (out, err)
    outcomes = [ActionableError("CIを動かせない設定", next_action="取り込む")]
    code, out, err = flow.atk(*args)
    assert code == 2 and "委譲元へ伝え" in err and "ジョブ" not in err and "取り込む" not in err, (out, err)
    outcomes = [merge_verification.Verification("作業ブランチのCI対象外", info="作業ブランチのCI対象外")]
    code, out, err = flow.atk(*args)
    assert code == 2 and "委譲元へ伝え" in err, (out, err)
    outcomes = [running] * 200
    code, out, err = flow.atk(*args)
    assert code == 2 and "時間内に終わらない" in err and "`atk lane submit`を再実行" in err, (out, err)
    outcomes = [merge_verification.PendingCiError("未登録", registered=False)] * 200
    code, out, err = flow.atk(*args)
    assert code == 2 and "CIが始まらない" in err, (out, err)
    unreachable = ActionableError("CIを取得できない", next_action="取り込む")
    unreachable.__cause__ = RunListError("timeout")
    outcomes = [unreachable] * 3
    code, out, err = flow.atk(*args)
    assert code == 2 and "認証" in err and "ジョブ" not in err and "取り込む" not in err, (out, err)
    limited = ActionableError("CIを取得できない", next_action="取り込む")
    limited.__cause__ = RunListError("gh: API rate limit exceeded for user ID 1 (HTTP 403)")
    outcomes = [limited] * 200
    code, out, err = flow.atk(*args)
    assert code == 2 and "利用制限" in err and "X-Ratelimit-Reset" in err, (out, err)
    assert git(flow.notes, "rev-parse", "HEAD") == before
    outcomes = [running, *[limited] * 5, unreachable, unreachable, running, None]
    code, out, err = flow.atk(*args)
    assert code == 0, err
    payload = json.loads(out)
    assert "失敗:" not in err
    assert git(bare, "rev-parse", payload["branch"]) == head
    assert git(flow.notes, "rev-parse", "HEAD^") == before
    flow.assert_notes_synced()
    for wi in wis:
        data, body = frontmatter.parse_frontmatter(entries.entry_path(flow.notes, wi).read_text(encoding="utf-8")) or ({}, "")
        assert data["state"] == "inbox"
        if incomplete and wi == wis[-1]:
            assert flow.titles[wi] not in git(bare, "ls-tree", "--name-only", head).splitlines()
            assert "merge_branch" not in data
        else:
            assert data["merge_branch"] == payload["branch"] and head in body
            assert ("採用の根拠" in body) is (wi == wis[0])
    assert flow.atk(*args)[0] == 0
    assert len(sent) == 1
    assert json.loads(flow.ok("lane", "delete", "--record", record["record_path"]))["removed"] == ["lane-01"]


def _submit(flow: _Flow, head: str, *options: str) -> list[str]:
    return ["lane", "submit", "--push", "--lane", "lane-01", "--repo", str(flow.repo), "--reviewed-head", head, *options]


def _finished(record: dict[str, Any]) -> list[str]:
    return json.loads(pathlib.Path(record["record_path"]).read_text(encoding="utf-8"))["handoff"]["finished"]


def _bare_origin(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    bare = git_repository.init_bare_repository(flow.tmp / "lane-origin.git")
    git = lane_records.git
    monkeypatch.setattr(
        lane_records, "git", lambda repo, *argv: git(repo, *(str(bare) if value == "origin" else value for value in argv))
    )
    git(flow.repo, "push", "--quiet", str(bare), "HEAD:refs/heads/main")
    return bare


def _ready_handoff(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> tuple[str, dict[str, Any], pathlib.Path, str, list[str]]:
    wi = _add_awi(flow, "first")
    record = _create_lane(flow, "lane-01", wi)
    bare = _bare_origin(flow, monkeypatch)
    head = _implement(flow, record, wi)
    report = flow.tmp / "result"
    report.write_text("検証と実行レビューに合格した。", encoding="utf-8")
    monkeypatch.setattr(merge_verification, "check", lambda _text, *, head: merge_verification.Verification(f"CI成功: {head}"))
    args = _submit(flow, head, "--result", str(report))
    return wi, record, bare, head, args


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
    first, second = (_add_awi(flow, title) for title in ("first", "second"))
    record = _create_lane(flow, "lane-01", first, second)
    bare = _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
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


def _delete(flow: _Flow, record: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    code, out, _ = flow.atk("lane", "delete", "--record", record["record_path"])
    return code, json.loads(out)


def test_cleanup_keeps_lane_when_one_returned_wi_is_restarted(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = (_add_awi(flow, title) for title in ("first", "second"))
    record = _create_lane(flow, "lane-01", first, second)
    _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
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


def test_a_wi_changed_while_waiting_for_ci_is_named_and_the_rerun_finishes(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    wi, _, bare, _, args = _ready_handoff(flow, monkeypatch)

    def check(_text: str, *, head: str) -> merge_verification.Verification:
        _edit_elsewhere(flow, wi, lambda _data, body: f"{body}\n補足を足した。\n")
        return merge_verification.Verification(f"CI成功: {head}")

    with monkeypatch.context() as patch:
        patch.setattr(merge_verification, "check", check)
        code, _, err = flow.atk(*args)
    assert code == 2 and f"WIの内容が変わったため、まだ渡していない: {wi}" in err and "`atk lane submit`を再実行" in err, err
    assert not git_repository.git_output(bare, "for-each-ref", "refs/heads/handoff")
    flow.ok(*args)
    assert "補足を足した。" in entries.entry_path(flow.notes, wi).read_text(encoding="utf-8")


@pytest.mark.parametrize("case", ["existing", "linked", "moved"])
def test_aborted_handoff_protects_other_uses(flow: _Flow, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    wi, record, bare, head, args = _ready_handoff(flow, monkeypatch)
    ref = f"refs/heads/handoff/lane-01-{head}"
    if case == "existing":
        git_repository.run_git(pathlib.Path(record["worktree"]), "push", str(bare), f"{head}:{ref}")
    send_back = lane_push.transition_entries

    def stop(*args: Any, **kwargs: Any) -> None:
        if case == "linked":
            send_back(*args, **kwargs)
        if case == "moved":
            git_repository.run_git(bare, "update-ref", ref, "refs/heads/main")
        raise OSError("返却中に停止")

    monkeypatch.setattr(lane_push, "transition_entries", stop)
    code, _, err = flow.atk(*args)
    assert code == 2 and "返却中に停止" in err, err
    assert ("警告:" in err) == (case == "moved"), err
    assert git_repository.git_output(bare, "rev-parse", ref) == (record["initial_head"] if case == "moved" else head)
    assert _states(flow, [wi]) == (["inbox"] if case == "linked" else ["processing"])


def _advance_base(flow: _Flow, bare: pathlib.Path, name: str, message: str = "feat: elsewhere") -> None:
    clone = flow.tmp / "elsewhere"
    git_repository.git_output(flow.tmp, "clone", "--quiet", "--branch", "main", str(bare), str(clone))
    (clone / name).parent.mkdir(parents=True, exist_ok=True)
    (clone / name).write_text("別の担当の変更\n", encoding="utf-8")
    git_repository.commit_all(clone, message)
    git_repository.git_output(clone, "push", "--quiet", "origin", "HEAD:refs/heads/main")


@pytest.mark.parametrize("moment", ["before", "while-waiting"])
def test_a_conflict_with_the_latest_base_stops_before_anything_is_handed_off(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    wi, dropped = _add_awi(flow, "競合"), _add_awi(flow, "dropped")
    record = _create_lane(flow, "lane-01", wi, dropped)
    tree = pathlib.Path(record["worktree"])
    bare = _bare_origin(flow, monkeypatch)
    head = _implement(flow, record, wi)
    conflicting = git_repository.git_output(tree, "-c", "core.quotePath=false", "show", "--name-only", "--format=", head)
    checked = []

    def check(_text: str, *, head: str) -> merge_verification.Verification:
        if moment == "while-waiting" and not checked:
            _advance_base(flow, bare, conflicting)
        checked.append(head)
        return merge_verification.Verification(f"CI成功: {head}")

    monkeypatch.setattr(merge_verification, "check", check)
    if moment == "before":
        _advance_base(flow, bare, conflicting)
    args = _submit(flow, head, "--reject", f"{dropped}=不要")
    for options in [["--check-only"], []] if moment == "before" else [[]]:
        code, _, err = flow.atk(*args, *options)
        assert (
            code == 2
            and f"- {conflicting}" in err
            and "git merge" in err
            and "--reviewed-head" in err
            and "実行レビュー" in err
        ), err
        assert _states(flow, [wi, dropped]) == ["processing", "processing"]
    assert checked == ([] if moment == "before" else [head])
    assert not git_repository.git_output(bare, "for-each-ref", "refs/heads/handoff")

    git_repository.git_output(tree, "fetch", "--quiet", str(bare), "main")
    git_repository.git_output(tree, "merge", "--quiet", "--no-edit", "-X", "ours", "FETCH_HEAD")
    resolved = git_repository.git_output(tree, "rev-parse", "HEAD")
    flow.ok(*_submit(flow, resolved, "--reject", f"{dropped}=不要"))
    assert _states(flow, [wi, dropped]) == ["inbox", "rejected"]


def test_every_malformed_commit_is_named_before_anything_is_handed_off(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    stamp = "Co-Authored-By: テスト用モデル <noreply@example.com>"
    wi = _add_awi(flow, "first")
    record = _create_lane(flow, "lane-01", wi)
    tree = pathlib.Path(record["worktree"])
    bare = _bare_origin(flow, monkeypatch)

    def commit(name: str, message: str) -> str:
        (tree / name).write_text(name, encoding="utf-8")
        return git_repository.commit_all(tree, message)

    published = commit("published", f"feat: 公開済み\n空行がない\n\n{stamp}")
    git_repository.run_git(tree, "push", "--quiet", str(bare), f"{published}:refs/heads/main")
    imported = commit("imported", f"feat: 別のリポジトリの公開済みの履歴\n空行がない\n\n{stamp}")
    git_repository.run_git(tree, "update-ref", "refs/remotes/upstream/main", imported)
    named = commit("named", f"feat: 名前\n\n{wi}の続き。\n\nWI: {wi}\n{stamp}")
    apart = commit("apart", f"feat: 離れた行\n\nWI: {wi}\n\n本文\n\n{stamp}")
    git_repository.run_git(tree, "update-ref", "refs/remotes/origin/ci-candidate/lane", apart)
    checked: list[str] = []

    def check(_text: str, *, head: str) -> merge_verification.Verification:
        checked.append(head)
        return merge_verification.Verification(f"CI成功: {head}")

    monkeypatch.setattr(merge_verification, "check", check)
    args = _submit(flow, apart)
    for options in (["--check-only"], []):
        code, _, err = flow.atk(*args, *options)
        assert code == 2 and named[:12] in err and apart[:12] in err, err
        assert "ファイル名" in err and "トレーラーとして読まれない" in err
        assert published[:12] not in err and imported[:12] not in err
    assert not checked and not git_repository.git_output(bare, "for-each-ref", "refs/heads/handoff")
    assert _states(flow, [wi]) == ["processing"]

    git_repository.run_git(tree, "reset", "--quiet", "--soft", imported)
    fixed = git_repository.commit_all(tree, f"feat: 直した\n\nWI: {wi}\n{stamp}")
    flow.ok(*_submit(flow, fixed))
    assert checked == [fixed] and _finished(record) == [wi]


def test_handoff_of_a_missing_worktree_names_the_command_that_lets_the_rerun_finish(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    wi, record, _, _, args = _ready_handoff(flow, monkeypatch)
    shutil.rmtree(record["worktree"])

    code, _, err = flow.atk(*args)

    assert code == 2 and "作業ツリーが無い" in err and "atk lane create" in err, err
    assert _create_lane(flow, "lane-01", wi)["reused"]
    flow.ok(*args)
    assert _finished(record) == [wi]


@pytest.mark.parametrize("code", [0, 1])
def test_queue_repository_decides_the_handoff_with_its_own_command(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    wi, _, bare, head, args = _ready_handoff(flow, monkeypatch)
    path = entries.entry_path(flow.notes, wi)
    path.write_text(
        path.read_text(encoding="utf-8").replace("github.com/test/repo", "https://GitHub.com/Test/Repo.git"), encoding="utf-8"
    )
    flow.ok("wi", "commit")
    monkeypatch.setattr(merge_verification, "check", None)
    verification = [sys.executable, "-c", f"import sys; print('検証', sys.argv[1]); sys.exit({code})"]
    config = merge_queue_settings.Settings(verification, "guide.md")
    monkeypatch.setattr(lane_merge_queue, "settings", lambda _tree, _commit: config)
    result, _, err = flow.atk(*args)
    data, body = frontmatter.parse_frontmatter(entries.entry_path(flow.notes, wi).read_text(encoding="utf-8")) or ({}, "")
    sent = git_repository.git_output(bare, "for-each-ref", "refs/heads/handoff")
    if code:
        assert result == 2 and "不合格" in err and f"検証 {head}" in err and not sent
        assert data["state"] == "processing"
    else:
        assert result == 0, err
        assert head in sent and "検証コマンドに合格" in body and f"先端: {head}" in body


@pytest.mark.parametrize("known", [True, False])
def test_lane_uses_its_own_verification_only_when_its_scripts_know_it(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, *, known: bool
) -> None:
    wi, _, _, head, args = _ready_handoff(flow, monkeypatch)
    passing = [sys.executable, "-c", ""]
    config = merge_queue_settings.Settings([*passing, "全部"], "guide.md", lane_verification=(*passing, "レーン"))
    older = config._replace(lane_verification=())
    monkeypatch.setattr(lane_merge_queue, "settings", lambda _tree, commit: config if known or commit != head else older)
    flow.ok(*args)
    body = entries.entry_path(flow.notes, wi).read_text(encoding="utf-8")
    assert ("レーン" if known else "全部") in next(line for line in body.splitlines() if "検証コマンドに合格" in line)


def test_check_only_runs_the_precheck_and_shows_its_reason(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = (_add_awi(flow, title) for title in ("first", "second"))
    record = _create_lane(flow, "lane-01", first, second)
    bare = _bare_origin(flow, monkeypatch)
    never = [sys.executable, "-c", "raise SystemExit(1)"]
    precheck = (sys.executable, "-c", "import sys; print('次の操作: リリースを取り込む', sys.argv[1]); sys.exit(3)")
    head = _implement(flow, record, first)
    args = [*_submit(flow, head), "--continue", second, "--check-only"]
    config = merge_queue_settings.Settings(never, "guide.md", precheck)
    monkeypatch.setattr(lane_merge_queue, "settings", lambda _tree, _commit: config)
    code, _, err = flow.atk(*args)
    assert code == 2 and f"次の操作: リリースを取り込む {head}" in err, err
    assert not git_repository.git_output(bare, "for-each-ref", "refs/heads/handoff")

    config = merge_queue_settings.Settings(never, "guide.md", (sys.executable, "-c", ""))
    flow.ok(*args)
    config = merge_queue_settings.Settings([sys.executable, "-c", ""], "guide.md", (sys.executable, "-c", ""))
    flow.ok(*args[:-1])
    config = merge_queue_settings.Settings([sys.executable, "-c", ""], "guide.md", precheck)
    following = _submit(flow, _implement(flow, record, second))
    code, _, err = flow.atk(*following, "--check-only")
    assert code == 2 and "次の操作: リリースを取り込む" in err and "まだ取り込まれていない" in err, err
    unfinished = _submit(flow, head, "--check-only")
    git_repository.run_git(pathlib.Path(record["worktree"]), "reset", "--quiet", "--hard", head)
    _advance_base(flow, bare, f"src/{_stem(flow, first)}.py")
    for treatment in (("--return", second), ("--leave", second), ("--reject", f"{second}=不要になった")):
        assert "waiting" in json.loads(flow.ok(*unfinished, *treatment)), "渡すブランチがなければ、競合と事前の確認を見ない"
    git_repository.run_git(pathlib.Path(record["worktree"]), "reset", "--quiet", "--hard", "ORIG_HEAD")
    code, _, err = flow.atk(*following, "--check-only")
    assert code == 2 and "次の操作: リリースを取り込む" in err and "と競合する" in err, err
    git_repository.run_git(bare, "update-ref", "refs/heads/main", "refs/heads/main~1")
    monkeypatch.setattr(lane_merge_queue, "settings", lambda _tree, _commit: None)
    assert "waiting" in json.loads(flow.ok(*following, "--check-only"))


def _use_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    config = merge_queue_settings.Settings([sys.executable, "-c", ""], "guide.md")
    monkeypatch.setattr(lane_merge_queue, "settings", lambda _tree, _commit: config)


def _states(flow: _Flow, wis: list[str]) -> list[str]:
    texts = [entries.entry_path(flow.notes, wi).read_text(encoding="utf-8") for wi in wis]
    return [(frontmatter.parse_frontmatter(text) or ({}, ""))[0]["state"] for text in texts]


def test_an_answered_uwi_is_read_before_the_branch_is_pushed(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    wi, uwi = _add_awi(flow, "first"), _answered_uwi(flow, "Bを少し変えた形でお願いします")
    record = _create_lane(flow, "lane-01", wi, uwi)
    bare = _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
    args = _submit(flow, _implement(flow, record, wi), "--adopt", uwi)
    monkeypatch.setenv("AI_AGENT", "1")
    for options in (["--check-only"], []):
        code, _, err = flow.atk(*args, *options)
        assert code == 2 and "Bを少し変えた形でお願いします" in err, err
        assert not git_repository.git_output(bare, "for-each-ref", "refs/heads/handoff")
    flow.ok(*args, *_answer_options(err, "src/first.pyの値"))
    assert _states(flow, [wi, uwi]) == ["inbox", "adopted"]


def test_a_wi_continued_after_a_handoff_never_leaves_its_worker(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = (_add_awi(flow, title) for title in ("first", "second"))
    record = _create_lane(flow, "lane-01", first, second)
    bare = _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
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
    first, second = (_add_awi(flow, title) for title in ("first", "second"))
    record = _create_lane(flow, "lane-01", first, second)
    bare = _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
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
    first, second = (_add_awi(flow, title) for title in ("first", "second"))
    record = _create_lane(flow, "lane-01", first, second)
    bare = _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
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
    first, second = (_add_awi(flow, title) for title in ("first", "second"))
    record = _create_lane(flow, "lane-01", first, second)
    bare = _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
    args = _submit(flow, _implement(flow, record, first), "--continue", second)
    flow.ok("wi", "hold", second, "--target-repo", str(flow.repo))
    code, _, err = flow.atk(*args)
    assert code == 2 and f"{second}（hold）" in err, err
    assert _states(flow, [first, second]) == ["processing", "hold"]
    assert not git_repository.git_output(bare, "for-each-ref", "refs/heads/handoff")


def test_a_continued_wi_started_elsewhere_stops_before_any_change(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = (_add_awi(flow, title) for title in ("first", "second"))
    record = _create_lane(flow, "lane-01", first, second)
    bare = _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
    args = _submit(flow, _implement(flow, record, first), "--continue", second)
    path = entries.entry_path(flow.notes, second)
    data, body = frontmatter.parse_frontmatter(path.read_text(encoding="utf-8")) or ({}, "")
    data["owner"] = {**data["owner"], "id": "0" * 32, "host": "elsewhere", "session": "another-session"}
    path.write_text(frontmatter.serialize_frontmatter(data, body), encoding="utf-8")
    code, _, err = flow.atk(*args)
    assert code == 2 and second in err and "elsewhere" in err, err
    assert _states(flow, [first, second]) == ["processing", "processing"]
    assert not git_repository.git_output(bare, "for-each-ref", "refs/heads/handoff")


def test_a_mixed_lane_is_submitted_at_once(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    wis = [_add_awi(flow, title) for title in ("first", "survey", "refused", "untouched")]
    record = _create_lane(flow, "lane-01", *wis)
    bare = _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
    head = _implement(flow, record, wis[0])
    args = _submit(flow, head, "--adopt", wis[1], "--reject", f"{wis[2]}=要らない")
    args.remove("--push")
    # レーンの途中で始めたWIの表は、開始時と違うOIDの名前を持つ。 pyfltr: allow-comment(判断の理由)
    tables = [
        locations.working_plans_root() / f"wi-{oid[:10]}-{pathlib.Path(wi).stem}.exec-review.tsv"
        for oid, wi in zip((record["initial_head"], head, head, head), wis, strict=True)
    ]
    tables[0].parent.mkdir(parents=True, exist_ok=True)
    for table in tables:
        table.write_bytes(b"review\n")
    code, _, err = flow.atk(*args)
    assert code == 2 and f"`--continue {wis[3]}`" in err and f"`--leave {wis[3]}`" in err, err
    assert _states(flow, wis) == ["processing"] * 4
    assert not git_repository.git_output(bare, "for-each-ref", "refs/heads/handoff")
    args += ["--leave", wis[3]]
    checked = json.loads(flow.ok(*args, "--check-only"))
    assert checked["check_only"] and _states(flow, wis) == ["processing"] * 4
    assert checked["route"] == "ブランチで渡す" and "phase" not in checked
    assert not git_repository.git_output(bare, "for-each-ref", "refs/heads/handoff")
    with monkeypatch.context() as patch:
        patch.setattr(lane_push, "_return", lambda *_args: (_ for _ in ()).throw(OSError("返却の前に停止")))
        assert flow.atk(*args)[0] == 2
    assert _states(flow, wis) == ["processing", "adopted", "rejected", "processing"]
    result = json.loads(flow.ok(*args))
    assert result["phase"] == "submitted" and result["branch"] == checked["branch"]
    assert [line.split(": ")[1].partition("（")[0] for line in result["treatments"]] == [
        "採用",
        "採用",
        "不採用",
        "手を付けていない",
    ]
    assert _states(flow, wis) == ["inbox", "adopted", "rejected", "inbox"] and _finished(record) == [wis[0]]
    assert [table.exists() for table in tables] == [False, False, False, True]
    assert [len(list(flow.notes.glob(f"plans/*/*/{table.name}"))) for table in tables] == [1, 1, 1, 0]
    here = place.current()
    data, _ = frontmatter.parse_frontmatter(entries.entry_path(flow.notes, wis[0]).read_text(encoding="utf-8")) or ({}, "")
    assert data["rework"] == {"host": here.host, "user": here.user, "system": here.system}
    assert "merge_branch" not in entries.entry_path(flow.notes, wis[3]).read_text(encoding="utf-8")
    assert git_repository.git_output(bare, "rev-parse", result["branch"]) == head
    assert json.loads(flow.ok(*args)) == result
    code, deleted = _delete(flow, record)
    assert code == 0 and deleted["removed"] == ["lane-01"], deleted


@pytest.mark.parametrize(
    ("options", "message"),
    [(("--continue", "first"), "途中のまま続けられない"), (("--reject", "first=要らない"), "渡さないWIのコミット")],
)
def test_choices_a_branch_cannot_carry_change_nothing(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, options: tuple[str, str], message: str
) -> None:
    wi, _, bare, _, args = _ready_handoff(flow, monkeypatch)
    code, _, err = flow.atk(*args, options[0], options[1].replace("first", wi))
    assert code == 2 and message in err, err
    assert _states(flow, [wi]) == ["processing"]
    assert not git_repository.git_output(bare, "for-each-ref", "refs/heads/handoff")


@pytest.mark.parametrize("command", [(), ("true",)])
def test_a_verification_the_branch_route_never_runs_is_refused(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, command: tuple[str, ...]
) -> None:
    wi, _, bare, _, args = _ready_handoff(flow, monkeypatch)
    code, _, err = flow.atk(*args, "--run-verification", *command)
    assert code == 2 and "`--run-verification`を外して" in err, err
    assert _states(flow, [wi]) == ["processing"]
    assert not git_repository.git_output(bare, "for-each-ref", "refs/heads/handoff")


def test_unlabeled_commits_go_out_with_a_continued_wi_while_the_review_is_still_checked(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = (_add_awi(flow, title) for title in ("first", "second"))
    record = _create_lane(flow, "lane-01", first, second)
    bare = _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "unrelated_test.txt").write_text("無関係な試験の直し", encoding="utf-8")
    git_repository.commit_all(worktree, "test: 無関係な試験を直す")
    head = _implement(flow, record, first)
    code, _, err = flow.atk(*_submit(flow, head, "--adopt", second))
    assert code == 2 and "付け忘れと見分けられない" in err, err
    stale = git_repository.git_output(worktree, "rev-parse", "HEAD^")
    code, _, err = flow.atk(*_submit(flow, stale, "--continue", second))
    assert code == 2 and "レーンの変更が変わっている" in err, err
    assert not git_repository.git_output(bare, "for-each-ref", "refs/heads/handoff")
    result = json.loads(flow.ok(*_submit(flow, head, "--continue", second)))
    assert "bypass_warnings" not in result
    assert _states(flow, [first, second]) == ["inbox", "processing"]


def test_force_hands_off_a_wi_adopted_without_a_wi_trailer_and_reports_it(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = (_add_awi(flow, title) for title in ("first", "second"))
    record = _create_lane(flow, "lane-01", first, second)
    _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "unrelated_test.txt").write_text("無関係な試験の直し", encoding="utf-8")
    git_repository.commit_all(worktree, "test: 無関係な試験を直す")
    args = _submit(flow, _implement(flow, record, first), "--adopt", second)
    result = json.loads(flow.ok(*args, "--force", "--reason", "調査だけのWI"))
    assert "付け忘れと見分けられない" in result["bypass_warnings"][0] and result["bypass_reason"] == "調査だけのWI"
    assert _states(flow, [first, second]) == ["inbox", "adopted"]


def test_a_lane_without_changes_does_not_push(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    wi = _add_awi(flow, "survey")
    record = _create_lane(flow, "lane-01", wi)
    bare = _bare_origin(flow, monkeypatch)
    args = ["lane", "submit", "--push", "--lane", "lane-01"]
    code, _, err = flow.atk(*args)
    assert code == 2 and f"`--adopt {wi}`" in err and _states(flow, [wi]) == ["processing"], err
    code, _, err = flow.atk(*args, "--leave", wi)
    assert code == 2 and "渡す変更も、終えるWIもない" in err and _states(flow, [wi]) == ["processing"], err
    result = json.loads(flow.ok(*args, "--adopt", wi))
    assert result["branch"] is None and _states(flow, [wi]) == ["adopted"]
    assert not git_repository.git_output(bare, "for-each-ref", "refs/heads/handoff")
    code, deleted = _delete(flow, record)
    assert code == 0 and deleted["removed"] == ["lane-01"], deleted


def test_nothing_is_settled_when_a_commit_is_added_after_the_judgment(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    wi = _add_awi(flow, "survey")
    record = _create_lane(flow, "lane-01", wi)
    _bare_origin(flow, monkeypatch)
    path = pathlib.Path(record["record_path"])
    before = path.read_bytes()
    read_facts = lane_treatments.read_facts

    def commit_then_read(*args: Any, **kwargs: Any) -> Any:
        git_repository.run_git(pathlib.Path(record["worktree"]), "commit", "--quiet", "--allow-empty", "-m", "別の担当の成果")
        return read_facts(*args, **kwargs)

    args = ["lane", "submit", "--push", "--lane", "lane-01", "--reject", f"{wi}=対象の機能がなくなった"]
    with monkeypatch.context() as patch:
        patch.setattr(lane_treatments, "read_facts", commit_then_read)
        code, _, err = flow.atk(*args)
    assert code == 2 and "確かめている間に、レーンの先端が" in err, err
    assert _states(flow, [wi]) == ["processing"] and path.read_bytes() == before

    git_repository.run_git(pathlib.Path(record["worktree"]), "reset", "--quiet", "--hard", record["initial_head"])
    flow.ok(*args)
    assert _states(flow, [wi]) == ["rejected"]


def test_every_wi_without_the_prevention_record_is_named_at_once(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    wis = [_add_awi(flow, title) for title in ("first", "second", "third")]
    record = _create_lane(flow, "lane-01", *wis)
    _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
    head = [_implement(flow, record, wi) for wi in wis][-1]
    for wi in wis[:2]:
        path = entries.entry_path(locations.private_notes_root(), wi)
        path.write_text(path.read_text(encoding="utf-8").replace("\nstate:", "\nkind: bug\nstate:", 1), encoding="utf-8")
    git_repository.commit_all(locations.private_notes_root(), "test: kind")
    code, _, err = flow.atk(*_submit(flow, head), "--check-only")
    assert code == 2, err
    failure = err.partition("次の操作:")[0]
    for wi in wis[:2]:
        assert f"{wi}: 不具合の記録の行がない" in failure
        assert f"`atk wi edit {wi} --append" in failure and "再発防止:" in failure
    assert f"{wis[2]}: 不具合" not in failure
    assert _states(flow, wis) == ["processing"] * 3
