"""不要と確定したレーン資源を退避なしで回収し、利用中と共有の資源を保つ契約を検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import typing

import pytest
import yaml

from agent_toolkit._atk import lane_activity, lane_records
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import _create, _create_in, _invoke, _selection

pytestmark = pytest.mark.cpu_limit(3.0, reason="実Gitの隔離したレーン資源を公開CLIで回収・保持する。")


@pytest.fixture(name="idle_lane")
def _idle_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lane_activity, "process_activity", lambda _worktree: None)


def _refs(repo: pathlib.Path) -> set[str]:
    return set(git_repository.git_output(repo, "for-each-ref", "--format=%(refname)").splitlines())


def _leave_content(repo: pathlib.Path, worktree: pathlib.Path, content: str) -> None:
    """回収対象に、生成物・未commitの変更・未統合のcommitのいずれかを置く。  pyfltr: allow-comment"""
    if content == "unmerged":
        (worktree / "lane.txt").write_text("未統合の成果", encoding="utf-8")
        git_repository.commit_all(worktree, "未統合の成果")
    elif content == "dirty":
        (worktree / "unfinished.txt").write_text("未commitの成果", encoding="utf-8")
    else:
        with (repo / ".git" / "info" / "exclude").open("a", encoding="utf-8") as exclude:
            exclude.write("\n/build/\n")
        (worktree / "build").mkdir()
        (worktree / "build" / "output.bin").write_bytes(b"generated")


def _assert_no_backup(repo: pathlib.Path, before: set[str], branch: str, result: dict[str, typing.Any]) -> None:
    """回収の前後で、退避用のref・stash・複製を作っていないこと。  pyfltr: allow-comment"""
    assert _refs(repo) == before - {f"refs/heads/{branch}"}
    assert git_repository.git_output(repo, "stash", "list") == ""
    saved = pathlib.Path(result["result_path"]).parent
    assert sorted(path.name for path in saved.iterdir()) == ["cleanup-result.json"]


@pytest.mark.usefixtures("idle_lane")
@pytest.mark.parametrize("content", ["unmerged", "dirty", "generated"])
def test_unintegrated_lane_is_kept_until_discard_and_then_removed_without_backup(tmp_path, monkeypatch, capsys, content):
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _selection(selected, integrated=False)
    worktree = pathlib.Path(record["worktree"])
    _leave_content(repo, worktree, content)
    base = git_repository.git_output(repo, "rev-parse", "main")
    before = _refs(repo)

    # 不要の明示が無い未統合のレーンは、次工程での引継ぎに備えて保持する。  # pyfltr: allow-comment
    code, held, stderr = _invoke(capsys, "delete", "--session-id", "lane-test-session")
    assert code == 1 and held["retained"][0]["reason"] == "選定の統合状態が未統合", stderr
    assert worktree.is_dir() and _refs(repo) == before

    code, result, stderr = _invoke(capsys, "delete", "--session-id", "lane-test-session", "--discard")
    assert code == 0 and result["removed"] == ["lane-01"] and result["discard"] is True, stderr
    assert not worktree.exists() and not pathlib.Path(record["record_path"]).exists()
    assert str(worktree) not in git_repository.git_output(repo, "worktree", "list", "--porcelain")
    _assert_no_backup(repo, before, record["branch"], result)
    assert git_repository.git_output(repo, "rev-parse", "main") == base
    assert (repo / ".git").is_dir()


@pytest.mark.usefixtures("idle_lane")
@pytest.mark.parametrize("content", ["dirty", "generated"])
def test_integrated_lane_is_removed_with_leftover_content_without_backup(tmp_path, monkeypatch, capsys, content):
    repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
    worktree = pathlib.Path(record["worktree"])
    _leave_content(repo, worktree, content)
    before = _refs(repo)

    code, result, stderr = _invoke(capsys, "delete", "--session-id", "lane-test-session")

    assert code == 0 and result["removed"] == ["lane-01"], stderr
    assert not worktree.exists()
    _assert_no_backup(repo, before, record["branch"], result)


@pytest.mark.parametrize("guard", ["in-use", "upstream", "locked"])
def test_discard_keeps_in_use_and_shared_resources(tmp_path, monkeypatch, capsys, guard):
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _selection(selected, integrated=False)
    worktree = pathlib.Path(record["worktree"])
    (worktree / "unfinished.txt").write_text("成果", encoding="utf-8")
    activity = "使用中の担当" if guard == "in-use" else None
    monkeypatch.setattr(lane_activity, "process_activity", lambda _worktree: activity)
    if guard == "upstream":
        git_repository.run_git(repo, "config", f"branch.{record['branch']}.remote", ".")
        git_repository.run_git(repo, "config", f"branch.{record['branch']}.merge", "refs/heads/main")
    if guard == "locked":
        git_repository.run_git(repo, "worktree", "lock", str(worktree))
    before = _refs(repo)

    code, result, stderr = _invoke(capsys, "delete", "--session-id", "lane-test-session", "--discard")

    assert code == 1 and result["retained"], stderr
    expected = {"in-use": "使用中の担当", "upstream": "upstream", "locked": "ロック"}[guard]
    assert expected in result["retained"][0]["reason"]
    assert (worktree / "unfinished.txt").read_text(encoding="utf-8") == "成果"
    assert _refs(repo) == before and pathlib.Path(record["record_path"]).is_file()


def test_discard_requires_an_explicit_target(tmp_path, monkeypatch, capsys):
    _repo, _selected, record = _create(tmp_path, monkeypatch, capsys)

    code, _result, stderr = _invoke(capsys, "delete", "--discard")

    assert code == 2 and "--session-id" in stderr
    assert pathlib.Path(record["worktree"]).is_dir()


def _interrupt(
    monkeypatch: pytest.MonkeyPatch, prefix: tuple[str, ...], action: typing.Callable[[], None] | None = None
) -> None:
    """指定したGit操作の直前で処置を中断する。actionがあれば中断の代わりに実行してから操作を続ける。  pyfltr: allow-comment"""
    original = lane_records.git

    def interrupted(cwd: pathlib.Path, *args: str, **kwargs: typing.Any) -> str:
        if args[: len(prefix)] == prefix:
            if action is None:
                raise OSError("中断")
            action()
        return original(cwd, *args, **kwargs)

    monkeypatch.setattr(lane_records, "git", interrupted)


@pytest.mark.usefixtures("idle_lane")
@pytest.mark.parametrize("point", [("worktree", "remove"), ("update-ref", "-d")])
@pytest.mark.parametrize("after", ["same", "moved"])
def test_interrupted_discard_resumes_only_while_the_branch_is_unchanged(tmp_path, monkeypatch, capsys, point, after):
    """中断の後の再実行は、不要と確定した時の先端のままの時だけ回収し、別の所有者の資源は消さない。  pyfltr: allow-comment"""
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _selection(selected, integrated=False)
    code, other, stderr = _create_in(capsys, monkeypatch, "other-session", repo, selected, lane_id="lane-02")
    assert code == 0, stderr
    worktree = pathlib.Path(record["worktree"])
    _leave_content(repo, worktree, "unmerged")
    branch = record["branch"]
    command = ("delete", "--session-id", "lane-test-session", "--lane", "lane-01", "--discard")
    with monkeypatch.context() as patched:
        _interrupt(patched, point)
        code, interrupted, stderr = _invoke(capsys, *command)
    assert code == 1 and "中断" in interrupted["retained"][0]["reason"], stderr
    assert branch in lane_records.branches(repo) and pathlib.Path(record["record_path"]).is_file()
    new = None
    if after == "moved":
        old = git_repository.git_output(repo, "rev-parse", branch)
        (repo / "reuse.txt").write_text("中断後に別用途で進めた成果", encoding="utf-8")
        new = git_repository.commit_all(repo, "別用途の成果")
        git_repository.run_git(repo, "update-ref", f"refs/heads/{branch}", new, old)
        git_repository.run_git(repo, "reset", "--hard", "HEAD~1")
        if point == ("worktree", "remove"):
            git_repository.run_git(worktree, "reset", "--hard", new)

    code, resumed, stderr = _invoke(capsys, *command)

    if after == "same":
        assert code == 0 and resumed["removed"] == ["lane-01"], stderr
        assert branch not in lane_records.branches(repo) and not worktree.exists()
    else:
        assert code == 1 and "先端が変わった" in resumed["retained"][0]["reason"], stderr
        assert git_repository.git_output(repo, "rev-parse", branch) == new
    assert pathlib.Path(other["worktree"]).is_dir() and other["branch"] in lane_records.branches(repo)


@pytest.mark.usefixtures("idle_lane")
def test_discard_keeps_branch_that_moves_just_before_its_removal(tmp_path, monkeypatch, capsys):
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _selection(selected, integrated=False)
    branch = record["branch"]
    moved: list[str] = []

    def advance() -> None:
        if not moved:
            old = git_repository.git_output(repo, "rev-parse", branch)
            moved.append(git_repository.git_output(repo, "commit-tree", "-p", old, "-m", "割り込んだ更新", f"{old}^{{tree}}"))
            git_repository.run_git(repo, "update-ref", f"refs/heads/{branch}", moved[0], old)

    _interrupt(monkeypatch, ("update-ref", "-d"), advance)
    code, result, stderr = _invoke(capsys, "delete", "--session-id", "lane-test-session", "--discard")

    assert code == 1 and result["retained"], stderr
    assert git_repository.git_output(repo, "rev-parse", branch) == moved[0]


def test_discard_keeps_resource_whose_use_starts_before_removal(tmp_path, monkeypatch, capsys):
    """判定の後、除去の直前に利用が始まった資源は、不要の明示があっても消さない。  pyfltr: allow-comment"""
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _selection(selected, integrated=False)
    worktree = pathlib.Path(record["worktree"])
    _leave_content(repo, worktree, "dirty")
    observed: list[pathlib.Path] = []

    def start_use_after_first_check(path: pathlib.Path) -> str | None:
        observed.append(path)
        return None if len(observed) == 1 else "利用を始めた担当"

    monkeypatch.setattr(lane_activity, "process_activity", start_use_after_first_check)

    code, result, stderr = _invoke(capsys, "delete", "--session-id", "lane-test-session", "--discard")

    assert code == 1 and "利用を始めた担当" in result["retained"][0]["reason"], stderr
    assert (worktree / "unfinished.txt").is_file() and record["branch"] in lane_records.branches(repo)


def _origin(tmp_path: pathlib.Path, repo: pathlib.Path) -> pathlib.Path:
    remote = tmp_path / "origin.git"
    git_repository.run_git(tmp_path, "init", "--bare", "--initial-branch=main", str(remote))
    git_repository.run_git(repo, "remote", "add", "origin", str(remote))
    git_repository.run_git(repo, "push", "origin", "main")
    return remote


@pytest.mark.usefixtures("idle_lane")
@pytest.mark.parametrize("mode", ["integrated", "discard"])
@pytest.mark.parametrize("remote_state", ["pushed", "advanced"])
def test_lane_delete_removes_its_origin_work_branch_only_while_unchanged(tmp_path, monkeypatch, capsys, mode, remote_state):
    """originへ送ったレーンのbranchは、レーンの先端のままの時だけ回収する。  pyfltr: allow-comment"""
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    remote = _origin(tmp_path, repo)
    branch = record["branch"]
    worktree = pathlib.Path(record["worktree"])
    (worktree / "lane.txt").write_text("成果", encoding="utf-8")
    head = git_repository.commit_all(worktree, "レーンの成果")
    git_repository.run_git(worktree, "push", "origin", branch)
    if mode == "integrated":
        git_repository.run_git(repo, "merge", "--ff-only", branch)
    else:
        _selection(selected, integrated=False)
    advanced = None
    if remote_state == "advanced":
        advanced = git_repository.git_output(repo, "commit-tree", "-p", head, "-m", "他の担当の更新", f"{head}^{{tree}}")
        git_repository.run_git(repo, "push", "origin", f"{advanced}:refs/heads/{branch}")
        git_repository.run_git(repo, "update-ref", f"refs/remotes/origin/{branch}", head)
    extra = ("--discard",) if mode == "discard" else ()
    remote_main = git_repository.git_output(remote, "rev-parse", "main")

    code, result, stderr = _invoke(capsys, "delete", "--session-id", "lane-test-session", *extra)

    remote_tip = git_repository.git_output(remote, "for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}")
    if remote_state == "pushed":
        assert code == 0 and result["origin_removed"] == ["lane-01"], stderr
        assert remote_tip == "" and branch not in lane_records.branches(repo)
    else:
        assert code == 1 and "originの作業branch" in result["retained"][0]["reason"], stderr
        assert remote_tip == advanced and branch in lane_records.branches(repo)
    assert git_repository.git_output(remote, "rev-parse", "main") == remote_main


@pytest.mark.usefixtures("idle_lane")
def test_successor_lists_previous_owner_and_takes_over_or_discards(tmp_path, monkeypatch, capsys):
    """統括の交代後、後任は全所有分の一覧から前任の登録を見つけて処置する。  pyfltr: allow-comment"""
    repo, selected, finished = _create(tmp_path, monkeypatch, capsys)
    code, unfinished, stderr = _create_in(capsys, monkeypatch, "lane-test-session", repo, selected, lane_id="lane-02")
    assert code == 0, stderr
    _leave_content(repo, pathlib.Path(finished["worktree"]), "dirty")
    _leave_content(repo, pathlib.Path(unfinished["worktree"]), "unmerged")
    selection = yaml.safe_load(selected.read_text(encoding="utf-8"))
    selection["レーン順序"][1]["統合状態"] = "未統合"
    selected.write_text(yaml.safe_dump(selection, allow_unicode=True), encoding="utf-8")
    monkeypatch.setenv(lane_records.SESSION_ENV, "successor-session")

    code, own, stderr = _invoke(capsys, "delete", "--list", "--session-id", "successor-session")
    assert code == 0 and not own["records"], stderr
    code, listed, stderr = _invoke(capsys, "delete", "--list")
    assert code == 0, stderr
    owners = {(entry["record"]["session_id"], entry["record"]["lane"]) for entry in listed["records"]}
    assert owners == {("lane-test-session", "lane-01"), ("lane-test-session", "lane-02")}

    code, first, stderr = _invoke(capsys, "delete", "--session-id", "lane-test-session")
    assert code == 1 and first["removed"] == ["lane-01"], stderr
    assert first["retained"][0]["reason"] == "選定の統合状態が未統合"
    code, second, stderr = _invoke(capsys, "delete", "--session-id", "lane-test-session", "--lane", "lane-02", "--discard")
    assert code == 0 and second["removed"] == ["lane-02"], stderr
    assert lane_records.branches(repo) == ["main"]


@pytest.mark.parametrize("users", [(), ("first",), ("second",), ("first", "second")])
@pytest.mark.parametrize("discard", [False, True])
def test_two_users_keep_the_resource_until_both_end(tmp_path, monkeypatch, capsys, users, discard):
    """資源1件・消費主体2件の有界な組合せで、どちらかが利用中なら回収しない。  pyfltr: allow-comment"""
    _repo, _selected, record = _create(tmp_path, monkeypatch, capsys)
    active = set(users)
    monkeypatch.setattr(
        lane_activity, "process_activity", lambda _worktree: "、".join(f"{user}が利用中" for user in sorted(active)) or None
    )
    extra = ("--discard",) if discard else ()

    code, result, stderr = _invoke(capsys, "delete", "--session-id", "lane-test-session", *extra)

    if active:
        assert code == 1 and all(f"{user}が利用中" in result["retained"][0]["reason"] for user in active), stderr
        assert pathlib.Path(record["worktree"]).is_dir()
    else:
        assert code == 0 and result["removed"] == ["lane-01"], stderr


@pytest.mark.usefixtures("idle_lane")
def test_interrupted_creation_is_kept_until_discarded(tmp_path, monkeypatch, capsys):
    """作成登録の後、準備の完了前に中断した孤児は、明示が無ければ保持し、不要の明示で回収できる。  pyfltr: allow-comment"""
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    path = pathlib.Path(record["record_path"])
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["ready"] = False
    path.write_text(json.dumps(stored), encoding="utf-8")

    code, held, stderr = _invoke(capsys, "delete", "--session-id", "lane-test-session")
    assert code == 1 and held["retained"][0]["reason"] == "作成または環境準備が未完了", stderr
    code, removed, stderr = _invoke(capsys, "delete", "--session-id", "lane-test-session", "--discard")
    assert code == 0 and removed["removed"] == ["lane-01"], stderr
    assert lane_records.branches(repo) == ["main"] and selected.is_file()


@pytest.mark.usefixtures("idle_lane")
def test_no_backup_is_created_while_discarding(tmp_path, monkeypatch, capsys):
    """処置中のどのGit操作の時点でも、退避用のref・stash・作業ツリー外の複製が増えない。  pyfltr: allow-comment"""
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _selection(selected, integrated=False)
    worktree = pathlib.Path(record["worktree"])
    for content in ("unmerged", "dirty", "generated"):
        _leave_content(repo, worktree, content)
    before = _refs(repo)
    original = lane_records.git
    observed: list[tuple[set[str], str]] = []

    def observe(cwd: pathlib.Path, *args: str, **kwargs: typing.Any) -> str:
        if args[:2] in {("worktree", "remove"), ("update-ref", "-d")}:
            observed.append((_refs(repo), git_repository.git_output(repo, "stash", "list")))
        return original(cwd, *args, **kwargs)

    monkeypatch.setattr(lane_records, "git", observe)
    code, result, stderr = _invoke(capsys, "delete", "--session-id", "lane-test-session", "--discard")

    assert code == 0, stderr
    assert len(observed) == 2 and all(refs == before and stash == "" for refs, stash in observed)
    copies = {"lane.txt", "unfinished.txt", "output.bin"}
    leftovers = [path for path in tmp_path.rglob("*") if path.name in copies or path.suffix in {".bundle", ".patch"}]
    assert leftovers == []
    _assert_no_backup(repo, before, record["branch"], result)


@pytest.mark.usefixtures("idle_lane")
def test_discarding_the_representative_keeps_lanes_merged_into_its_candidate(tmp_path, monkeypatch, capsys):
    """代表だけの不要の確定で、合成候補へ取り込んだ他のレーンを消さない。  pyfltr: allow-comment"""
    repo, selected, representative = _create(tmp_path, monkeypatch, capsys)
    _selection(selected, integrated=False)
    code, waiting, stderr = _create_in(capsys, monkeypatch, "lane-test-session", repo, selected, lane_id="lane-02")
    assert code == 0, stderr
    _leave_content(repo, pathlib.Path(waiting["worktree"]), "unmerged")
    waiting_head = git_repository.git_output(repo, "rev-parse", waiting["branch"])
    git_repository.run_git(pathlib.Path(representative["worktree"]), "merge", "--no-edit", waiting["branch"])

    code, result, stderr = _invoke(capsys, "delete", "--session-id", "lane-test-session", "--lane", "lane-01", "--discard")

    assert code == 0 and result["removed"] == ["lane-01"], stderr
    assert pathlib.Path(waiting["record_path"]).is_file() and pathlib.Path(waiting["worktree"]).is_dir()
    assert git_repository.git_output(repo, "rev-parse", waiting["branch"]) == waiting_head
