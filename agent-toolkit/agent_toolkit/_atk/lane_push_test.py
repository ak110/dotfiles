import json
import pathlib
import shutil
import sys
import types
from typing import Any

import pytest

from agent_toolkit._atk import (
    lane_merge_queue,
    lane_push,
    lane_records,
    lane_treatments,
    merge_queue_settings,
    place,
)
from agent_toolkit._atk.wait_ci_records import RunListError
from agent_toolkit._atk.wi import entries, frontmatter, merge_verification
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._plan import locations
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_push_support import (
    _advance_base,
    _bare_origin,
    _delete,
    _finished,
    _ready_handoff,
    _states,
    _submit,
    _use_queue,
)
from agent_toolkit._testing.process_flow_support import (
    _add_awi,
    _answer_options,
    _answered_uwi,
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
        assert "waiting" not in json.loads(flow.ok(*unfinished, *treatment)), "渡すブランチがなければ、取り込みも競合も見ない"
    git_repository.run_git(pathlib.Path(record["worktree"]), "reset", "--quiet", "--hard", "ORIG_HEAD")
    code, _, err = flow.atk(*following, "--check-only")
    assert code == 2 and "次の操作: リリースを取り込む" in err and "と競合する" in err, err
    git_repository.run_git(bare, "update-ref", "refs/heads/main", "refs/heads/main~1")
    monkeypatch.setattr(lane_merge_queue, "settings", lambda _tree, _commit: None)
    assert "waiting" in json.loads(flow.ok(*following, "--check-only"))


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


@pytest.mark.parametrize("stop", ["before-save", "legacy", "second", "dependency"])
def test_changed_submission_keeps_a_return_completed_before_interruption(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    first, second = sorted(_add_awi(flow, title) for title in ("first", "second"))
    record = _create_lane(flow, "lane-01", first, second)
    _bare_origin(flow, monkeypatch)
    path = pathlib.Path(record["record_path"])
    table = locations.working_plans_root() / f"wi-{record['initial_head'][:10]}-{pathlib.Path(first).stem}.exec-review.tsv"
    table.parent.mkdir(parents=True, exist_ok=True)
    table.write_bytes(b"review\n")
    args = ["lane", "submit", "--push", "--lane", "lane-01"]
    command = lane_push.lane_integration_steps.integration_command

    def interrupt(record, state, key, *args: Any, **kwargs: Any) -> None:
        if key == f"wis:{second}:0":
            raise OSError("処置を中断")
        command(record, state, key, *args, **kwargs)

    save = lane_records.save
    choice = f"{first}={second}" if stop == "dependency" else first

    def interrupt_save(target, current):
        completed = current.get("handoff_pending", {}).get("completed", [])
        if f"wis:{first}:0" in completed:
            if stop != "before-save":
                save(target, current)
            raise OSError("完了の記録で中断")
        save(target, current)

    with monkeypatch.context() as patch:
        if stop == "second":
            patch.setattr(lane_push.lane_integration_steps, "integration_command", interrupt)
        else:
            patch.setattr(lane_records, "save", interrupt_save)
        assert flow.atk(*args, "--return", choice, "--return", second)[0] == 2
    assert _states(flow, [first, second]) == ["processing" if stop == "dependency" else "inbox", "processing"]
    stopped = json.loads(path.read_text(encoding="utf-8"))
    changed = [*args, "--return", choice, "--reject", f"{second}=不要"]
    flow.ok(*changed, "--check-only")
    if stop == "second":
        assert stopped["treatments"][first] == "return"
        other = table.with_name(f"wi-0123456789-{pathlib.Path(first).stem}.exec-review.tsv")
        other.write_bytes(b"other")
        with monkeypatch.context() as patch:
            patch.setattr(lane_push.lane_integration_steps, "integration_command", interrupt)
            assert flow.atk(*changed)[0] == 2
        flow.ok(*changed)
        assert other.read_bytes() == b"other"
    elif stop == "legacy":
        flow.ok(*args, "--return", first, "--return", second)
    elif stop == "before-save":
        _use_queue(monkeypatch)
        head = _implement(flow, record, second)
        flow.ok(*_submit(flow, head, "--adopt", second))
    else:
        assert first in lane_records.allocation(stopped)["remaining_wis"]
        flow.ok(*changed)
        assert _states(flow, [first, second]) == ["inbox", "rejected"]
    final = json.loads(path.read_text(encoding="utf-8"))
    assert first not in lane_records.allocation(final)["remaining_wis"]
    assert final["treatments"][first] == "return"
    assert not table.exists()
    assert [saved.read_bytes() for saved in flow.notes.glob(f"plans/*/*/{table.name}")] == [b"review\n"]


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


@pytest.mark.parametrize(
    ("option", "arg_suffix", "expected_state", "expected_treatment"),
    [
        ("--return", "", "inbox", "return"),
        ("--reject", "=不要", "rejected", "reject"),
        ("--adopt", "", "adopted", "adopt"),
    ],
)
def test_single_wi_settlement_interrupted_before_save_resumes_and_completes(
    flow: _Flow,
    monkeypatch: pytest.MonkeyPatch,
    option: str,
    arg_suffix: str,
    expected_state: str,
    expected_treatment: str,
) -> None:
    wi = _add_awi(flow, "sole")
    record = _create_lane(flow, "lane-01", wi)
    _bare_origin(flow, monkeypatch)
    path = pathlib.Path(record["record_path"])
    table = locations.working_plans_root() / f"wi-{record['initial_head'][:10]}-{pathlib.Path(wi).stem}.exec-review.tsv"
    table.parent.mkdir(parents=True, exist_ok=True)
    table.write_bytes(b"review\n")
    args = ["lane", "submit", "--push", "--lane", "lane-01", option, f"{wi}{arg_suffix}"]
    save = lane_records.save

    def interrupt_before_completed_save(target: pathlib.Path, current: dict[str, Any]) -> None:
        completed = current.get("handoff_pending", {}).get("completed", [])
        if f"wis:{wi}:0" in completed:
            raise OSError("完了の記録の保存前で中断")
        save(target, current)

    with monkeypatch.context() as patch:
        patch.setattr(lane_records, "save", interrupt_before_completed_save)
        assert flow.atk(*args)[0] == 2
    assert _states(flow, [wi]) == [expected_state]
    flow.ok(*args, "--check-only")
    flow.ok(*args)
    final = json.loads(path.read_text(encoding="utf-8"))
    assert final["treatments"][wi] == expected_treatment
    assert wi not in lane_records.allocation(final)["remaining_wis"]
    assert not table.exists()
    assert [saved.read_bytes() for saved in flow.notes.glob(f"plans/*/*/{table.name}")] == [b"review\n"]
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


@pytest.mark.parametrize("written", [True, False])
def test_submit_asks_which_awi_brought_the_defect_without_stopping(
    flow: _Flow, monkeypatch: pytest.MonkeyPatch, *, written: bool
) -> None:
    wi = _add_awi(flow, "bug")
    record = _create_lane(flow, "lane-01", wi)
    _bare_origin(flow, monkeypatch)
    _use_queue(monkeypatch)
    head = _implement(flow, record, wi)
    path = entries.entry_path(locations.private_notes_root(), wi)
    text = path.read_text(encoding="utf-8").replace("\nstate:", "\nkind: bug\nstate:", 1)
    lines = "\n- 再発防止: 別の入口 → 共通の検査\n" + ("- 持ち込んだAWI: 不明\n- 見つかり方: 点検\n" if written else "")
    path.write_text(text + lines, encoding="utf-8")
    git_repository.commit_all(locations.private_notes_root(), "test: kind")
    code, _, err = flow.atk(*_submit(flow, head), "--check-only")
    assert code == 0, err
    assert (f"{wi}: 不具合のAWIに記入がない" in err) is not written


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
    failure = err.partition("失敗: ")[2].partition("次の操作:")[0]
    for wi in wis[:2]:
        assert f"{wi}: 不具合の記録の行がない" in failure
        assert f"`atk wi edit {wi} --append" in failure and "再発防止:" in failure
    assert f"{wis[2]}: 不具合" not in failure
    assert _states(flow, wis) == ["processing"] * 3


@pytest.mark.parametrize(
    ("connected", "queue", "count"),
    [(None, True, 4), (None, True, 3), (None, False, 4), ("file", True, 4), ("depends_on", True, 4)],
)
def test_unrelated_wis_are_not_handed_over_in_one_large_branch(
    connected: str | None, queue: bool, count: int, flow: _Flow, monkeypatch: pytest.MonkeyPatch
) -> None:
    wis = [_add_awi(flow, title) for title in ("first", "second", "third", "fourth")[:count]]
    record = _create_lane(flow, "lane-01", *wis)
    _bare_origin(flow, monkeypatch)
    if queue:
        _use_queue(monkeypatch)
    monkeypatch.setattr(merge_verification, "check", lambda _text, *, head: merge_verification.Verification(f"CI成功: {head}"))
    tree, head = pathlib.Path(record["worktree"]), ""
    for before, wi in zip((None, *wis), wis, strict=False):
        if connected == "file":
            (tree / "shared").write_text(wi, encoding="utf-8")
        elif connected == "depends_on" and before is not None:
            path = entries.entry_path(flow.notes, wi)
            path.write_text(
                path.read_text(encoding="utf-8").replace("---\n", f"---\ndepends_on: [{before}]\n", 1), encoding="utf-8"
            )
        head = _implement(flow, record, wi)
    args = _submit(flow, head)
    if connected is None and queue and count == 4:
        for options in (["--check-only"], []):
            code, _, err = flow.atk(*args, *options)
            assert code == 2 and "互いに関係のないWIを4件" in err and "`--together <理由>`" in err, err
            assert all(f"- {wi}\n" in err for wi in wis)
        assert _states(flow, wis) == ["processing"] * 4
        args += ["--together", "分けると動かない"]
    flow.ok(*args, "--check-only")
    flow.ok(*args)
    assert _states(flow, wis) == ["inbox"] * count
    assert ("まとめて渡す理由: 分けると動かない" in entries.entry_path(flow.notes, wis[0]).read_text(encoding="utf-8")) == (
        "--together" in args
    )
