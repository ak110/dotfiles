import json
import pathlib
import shutil
import sys
import types
from typing import Any

import pytest

from agent_toolkit._atk import lane_handoff, lane_merge_queue, lane_records, merge_queue_settings
from agent_toolkit._atk.wait_ci_records import RunListError
from agent_toolkit._atk.wi import entries, frontmatter, merge_verification, sync
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.process_flow_support import (
    _add_awi,
    _claim,
    _create_lane,
    _edit_elsewhere,
    _Flow,
    _implement,
    _integrate,
)
from agent_toolkit._testing.process_flow_support import _flow as _flow

pytestmark = [
    pytest.mark.usefixtures("own_process_tree"),
    pytest.mark.cpu_limit(4.0, reason="実Gitで3件を割り当て、送信・CI待ち・再開・一括返却までを試す。"),
]


@pytest.mark.parametrize("incomplete", [False, True])
def test_handoff(flow: _Flow, monkeypatch: pytest.MonkeyPatch, incomplete: bool) -> None:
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
    # 手元の統合先は古いまま、公開済みの他のWIの成果をレーンへ合流する。  pyfltr: allow-comment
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
    source = flow.tmp / "ready.json"
    ready_report = {
        "phase": "integration_ready",
        "lane_id": record["lane"],
        "head": head,
        "merge": True,
        "wis": wis[:2] if incomplete else wis,
        "summary": "公開担当へ引き渡し。未完: " + (wis[-1] if incomplete else "なし"),
        "review": {"verdict": "pass", "head": head, "record": str(report)},
        "verification": {"commands": [], "passed": True, "record": str(report)},
    }
    source.write_text(json.dumps(ready_report), encoding="utf-8")
    response = flow.ok("lane", "report", "--record", record["record_path"], "--file", str(source))
    saved = json.loads(pathlib.Path(json.loads(response)["report"]).read_text(encoding="utf-8"))
    assert all(saved[key] == value for key, value in ready_report.items())
    args = ["lane", "handoff", "--record", record["record_path"], "--reviewed-head", head, "--result", str(report)]
    if incomplete:
        args.extend(["--unfinished", wis[-1]])
    outcomes: list[Exception | merge_verification.Verification | None] = []

    def ci(text: str, *, head: str) -> merge_verification.Verification:
        result = outcomes.pop(0)
        if isinstance(result, Exception):
            raise result
        return result or merge_verification.Verification(f"CI成功: {head}")

    monkeypatch.setattr(merge_verification, "check", ci)
    clock = [0.0]
    fake = types.SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(lane_handoff, "time", fake)
    before = git(flow.notes, "rev-parse", "HEAD")
    if not incomplete:
        rejected, _, diagnostic = flow.atk(*args, "--unfinished", wis[-1])
        assert rejected == 2 and "未完分" in diagnostic and not sent
    running = merge_verification.PendingCiError("実行中", registered=True)
    outcomes = [merge_verification.FailedCiError("CIが成功していない", next_action="取り込む")]
    code, out, err = flow.atk(*args)
    assert code == 2 and "失敗したジョブのログ" in err and "取り込む" not in err, (out, err)
    outcomes = [ActionableError("CIを動かせない設定", next_action="取り込む")]
    code, out, err = flow.atk(*args)
    assert code == 2 and "blockedを報告" in err and "ジョブ" not in err and "取り込む" not in err, (out, err)
    outcomes = [merge_verification.Verification("作業ブランチのCI対象外", info="作業ブランチのCI対象外")]
    code, out, err = flow.atk(*args)
    assert code == 2 and "blockedを報告" in err, (out, err)
    outcomes = [running] * 200
    code, out, err = flow.atk(*args)
    assert code == 2 and "時間内に終わらない" in err and "同じ引数で再実行" in err, (out, err)
    outcomes = [merge_verification.PendingCiError("未登録", registered=False)] * 200
    code, out, err = flow.atk(*args)
    assert code == 2 and "CIが始まらない" in err, (out, err)
    unreachable = ActionableError("CIを取得できない", next_action="取り込む")
    unreachable.__cause__ = RunListError("timeout")
    outcomes = [unreachable] * 3
    code, out, err = flow.atk(*args)
    assert code == 2 and "認証" in err and "ジョブ" not in err and "取り込む" not in err, (out, err)
    assert git(flow.notes, "rev-parse", "HEAD") == before
    outcomes = [running, unreachable, unreachable, running, None]
    code, out, err = flow.atk(*args)
    assert code == 0, err
    payload = json.loads(out)
    assert "失敗:" not in err
    assert git(bare, "rev-parse", payload["merge_branch"]) == head
    assert git(flow.notes, "rev-parse", "HEAD^") == before
    flow.assert_notes_synced()
    for wi in wis:
        data, body = frontmatter.parse_frontmatter(entries.entry_path(flow.notes, wi).read_text(encoding="utf-8")) or ({}, "")
        assert data["state"] == "inbox"
        if incomplete and wi == wis[-1]:
            assert flow.titles[wi] not in git(bare, "ls-tree", "--name-only", head).splitlines()
            assert "merge_branch" not in data
        else:
            assert data["merge_branch"] == payload["merge_branch"] and head in body
    assert flow.atk(*args)[0] == 0
    assert len(sent) == 1
    assert json.loads(flow.ok("lane", "delete", "--record", record["record_path"]))["removed"] == ["lane-01"]


def _bare_origin(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """レーンのGit通信だけをbareへ向け、統合先を公開しておく。  pyfltr: allow-comment"""
    bare = git_repository.init_bare_repository(flow.tmp / "lane-origin.git")
    git = lane_records.git
    monkeypatch.setattr(
        lane_records, "git", lambda repo, *argv: git(repo, *(str(bare) if value == "origin" else value for value in argv))
    )
    git(flow.repo, "push", "--quiet", str(bare), "HEAD:refs/heads/main")
    return bare


def _ready_handoff(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> tuple[str, dict[str, Any], pathlib.Path, str, list[str]]:
    """CIに合格する1件のレーンと、その引き渡しの引数を返す。  pyfltr: allow-comment"""
    wi = _add_awi(flow, "first")
    record = _create_lane(flow, "lane-01", wi)
    bare = _bare_origin(flow, monkeypatch)
    head = _implement(flow, record, wi)
    report = flow.tmp / "result"
    report.write_text("検証と実行レビューに合格した。", encoding="utf-8")
    monkeypatch.setattr(merge_verification, "check", lambda _text, *, head: merge_verification.Verification(f"CI成功: {head}"))
    args = ["lane", "handoff", "--record", record["record_path"], "--reviewed-head", head, "--result", str(report)]
    return wi, record, bare, head, args


def test_next_part_is_handed_off_after_the_previous_one_is_published(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    """区切って渡すレーンが、割当を替えて同じ枝の続きを渡せる。  pyfltr: allow-comment"""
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
    assert code == 2 and "未公開" in err, err
    git_repository.run_git(bare, "update-ref", "refs/heads/main", head)
    assert json.loads(flow.ok(*args))["merge_branch"] == f"handoff/lane-01-{successor}"
    assert json.loads(path.read_text(encoding="utf-8"))["handoff"]["finished"] == [following]


def test_returned_change_is_handed_off_again(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    """列から戻された変更は、公開を待たず、成功済みともみなさずに渡し直せる。  pyfltr: allow-comment"""
    wi, record, _, _, args = _ready_handoff(flow, monkeypatch)
    branch = json.loads(flow.ok(*args))["merge_branch"]
    with sync.local_save(False):
        lane_merge_queue._edit([wi], "test: 戻す", lambda data, body: (data, f"{body}\n続きの枝: `{branch}`\n"), branch=branch)
    flow.ok("wi", "start-processing", wi, "--target-repo", str(flow.repo))
    assert json.loads(flow.ok(*args))["merge_branch"] == branch
    assert "merge_branch: " in entries.entry_path(flow.notes, wi).read_text(encoding="utf-8")
    tree = pathlib.Path(record["worktree"])
    (tree / "fix").write_text("直し", encoding="utf-8")
    args[args.index("--reviewed-head") + 1] = git_repository.commit_all(tree, f"fix: 直し\n\nWI: {wi}")
    code, _, err = flow.atk(*args)
    assert code == 2 and "未公開" in err, err


def _delete(flow: _Flow, record: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    code, out, _ = flow.atk("lane", "delete", "--record", record["record_path"])
    return code, json.loads(out)


@pytest.mark.parametrize("progress", ["claimed", "observing", "adopted"])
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
        if progress == "observing":
            data.pop("merge_branch")
            data["observation"] = {"resume": "observe", "commit": head}
        return body

    _edit_elsewhere(flow, wi, edit)
    if progress != "claimed":
        git_repository.run_git(bare, "update-ref", "-d", f"refs/heads/handoff/lane-01-{head}")
    draft = pathlib.Path(record["worktree"]) / "draft"
    draft.write_text("未commit", encoding="utf-8")
    code, result = _delete(flow, record)
    assert code == 1 and "未commitまたは未追跡" in result["retained"][0]["reason"]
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
    assert code == 0 and json.loads(out)["finished"] == [wi], err
    assert git_repository.git_output(flow.notes, "rev-parse", "HEAD") == before
    code, result = _delete(flow, record)
    assert code == 0 and result["removed"] == ["lane-01"], result


def test_a_wi_changed_while_waiting_for_ci_is_named_and_the_rerun_finishes(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    wi, _, _, _, args = _ready_handoff(flow, monkeypatch)

    def check(_text: str, *, head: str) -> merge_verification.Verification:
        _edit_elsewhere(flow, wi, lambda _data, body: f"{body}\n補足を足した。\n")
        return merge_verification.Verification(f"CI成功: {head}")

    with monkeypatch.context() as patch:
        patch.setattr(merge_verification, "check", check)
        code, _, err = flow.atk(*args)
    assert code == 2 and f"WIの内容が変わったため、まだ引き渡していない: {wi}" in err and "同じ引数で再実行" in err, err
    flow.ok(*args)
    assert "補足を足した。" in entries.entry_path(flow.notes, wi).read_text(encoding="utf-8")


def test_handoff_of_a_missing_worktree_names_the_command_that_lets_the_rerun_finish(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    wi, record, _, _, args = _ready_handoff(flow, monkeypatch)
    shutil.rmtree(record["worktree"])

    code, _, err = flow.atk(*args)

    assert code == 2 and "作業ツリーが無い" in err and "atk lane create" in err, err
    assert _create_lane(flow, "lane-01", wi)["reused"]
    assert json.loads(flow.ok(*args))["finished"] == [wi]


@pytest.mark.parametrize("code", [0, 1])
def test_queue_repository_decides_the_handoff_with_its_own_command(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """列を使うリポジトリでは、CIサービスの種類によらず、検証コマンドの合否で渡せる。  pyfltr: allow-comment"""
    wi, _, bare, head, args = _ready_handoff(flow, monkeypatch)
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


def _use_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    config = merge_queue_settings.Settings([sys.executable, "-c", ""], "guide.md")
    monkeypatch.setattr(lane_merge_queue, "settings", lambda _tree, _commit: config)


def test_wis_without_a_commit_are_settled_before_the_handoff(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    """列を使うリポジトリで、調査と不採用が混ざるレーンも、実装だけを渡して回収まで終える。  pyfltr: allow-comment"""
    wis = [_add_awi(flow, title) for title in ("first", "survey", "refused")]
    record = _create_lane(flow, "lane-01", *wis)
    bare = _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
    head = _implement(flow, record, wis[0])
    report = flow.tmp / "result"
    report.write_text("検証と実行レビューに合格した。", encoding="utf-8")
    flow.ok("wi", "adopt", wis[1], "--target-repo", str(flow.repo), "--note=調べて答えた")
    flow.ok("wi", "reject", wis[2], "--target-repo", str(flow.repo), "--note=要らない")
    args = ["lane", "handoff", "--record", record["record_path"], "--reviewed-head", head, "--result", str(report)]
    result = json.loads(flow.ok(*args))
    assert result["finished"] == [wis[0]] and result["unfinished"] == []
    states = [
        (frontmatter.parse_frontmatter(entries.entry_path(flow.notes, wi).read_text(encoding="utf-8")) or ({}, ""))[0]["state"]
        for wi in wis
    ]
    assert states == ["inbox", "adopted", "rejected"]
    assert git_repository.git_output(bare, "rev-parse", result["merge_branch"]) == head
    assert json.loads(flow.ok(*args)) == result
    code, deleted = _delete(flow, record)
    assert code == 0 and deleted["removed"] == ["lane-01"], deleted


def test_lane_with_a_finished_integration_goes_through_the_queue(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    """一度統合を終えたレーンの続きも、列を通さずには入らず、引き渡せる。  pyfltr: allow-comment"""
    first, survey = _add_awi(flow, "first"), _add_awi(flow, "survey")
    record = _create_lane(flow, "lane-01", first, survey)
    _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
    head = _implement(flow, record, first)
    code, integrated, err = _integrate(flow, record, head, "--no-merge", "--adopt", survey, "--continue", first)
    assert code == 0 and integrated["phase"] == "finalized", err
    before = git_repository.git_output(flow.repo, "rev-parse", "main")
    code, _, err = _integrate(flow, record, head, "--adopt", first)
    assert code != 0 and "atk lane handoff" in err, err
    assert git_repository.git_output(flow.repo, "rev-parse", "main") == before
    report = flow.tmp / "result"
    report.write_text("検証と実行レビューに合格した。", encoding="utf-8")
    argv = ["lane", "handoff", "--record", record["record_path"], "--reviewed-head", head, "--result", str(report)]
    assert json.loads(flow.ok(*argv))["finished"] == [first]
    code, deleted = _delete(flow, record)
    assert code == 0 and deleted["removed"] == ["lane-01"], deleted
