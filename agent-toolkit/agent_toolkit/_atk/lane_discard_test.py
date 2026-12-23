"""不要と確定したレーン資源を退避なしで回収し、利用中と共有の資源を保つ契約を検証する。  pyfltr: allow-comment"""

from __future__ import annotations

import json
import pathlib
import typing

import pytest
import yaml

from agent_toolkit._atk import lane_activity, lane_records
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_support import _create, _create_in, _invoke, _selection, allow_lanes, hold_leases

pytestmark = pytest.mark.cpu_limit(3.0, reason="実Gitの隔離したレーン資源を公開CLIで回収・保持する。")


@pytest.fixture(autouse=True)
def _no_delegate_leftovers(monkeypatch: pytest.MonkeyPatch) -> None:
    """利用中は`process_activity`の偽装で表し、委譲先の残りのCLIの照合に実OSを走査させない。  pyfltr: allow-comment"""
    monkeypatch.setattr(lane_activity, "released_delegate_leftovers", lambda _worktree: [])


@pytest.fixture(name="idle_lane")
def _idle_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lane_activity, "process_activity", lambda _worktree: None)


def _wi(lane: str) -> str:
    return f"20261201-000000-{int(lane[5:]):03d}.md"


def _assign(selected: pathlib.Path, *lanes: str, integrated: tuple[str, ...] = ()) -> None:
    """選定原本に各レーンの割当のWIを1件ずつ置く。リースの差し替えで処理中を表す。  pyfltr: allow-comment"""
    document = {
        "選定": [{"WI": _wi(lane), "レーン": lane} for lane in lanes],
        "レーン順序": [{"レーン": lane, "統合状態": "統合済み" if lane in integrated else "未統合"} for lane in lanes],
    }
    selected.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")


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
    _assign(selected, "lane-01")
    hold_leases(monkeypatch, {_wi("lane-01"): "lane-test-session"})
    worktree = pathlib.Path(record["worktree"])
    _leave_content(repo, worktree, content)
    base = git_repository.git_output(repo, "rev-parse", "main")
    before = _refs(repo)

    # 割当のWIが処理中のレーンは、不要の明示が無ければ次工程での引継ぎに備えて保持する。  # pyfltr: allow-comment
    code, held, stderr = _invoke(capsys, "delete")
    assert code == 1 and held["retained"][0]["reason"].startswith("割当のWIが処理中"), stderr
    assert worktree.is_dir() and _refs(repo) == before

    # リースを持つ会話の不要の明示は、処理中でも退避なしで回収する。  # pyfltr: allow-comment
    code, result, stderr = _invoke(capsys, "delete", "--lane", "lane-01", "--discard")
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

    code, result, stderr = _invoke(capsys, "delete")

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

    code, result, stderr = _invoke(capsys, "delete", "--lane", "lane-01", "--discard")

    assert code == 1 and result["retained"], stderr
    expected = {"in-use": "使用中の担当", "upstream": "upstream", "locked": "ロック"}[guard]
    assert expected in result["retained"][0]["reason"]
    assert (worktree / "unfinished.txt").read_text(encoding="utf-8") == "成果"
    assert _refs(repo) == before and pathlib.Path(record["record_path"]).is_file()


def test_discard_requires_an_explicit_target(tmp_path, monkeypatch, capsys):
    _repo, _selected, record = _create(tmp_path, monkeypatch, capsys)

    code, _result, stderr = _invoke(capsys, "delete", "--discard")

    assert code == 2 and "--lane" in stderr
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
    allow_lanes(monkeypatch, 2)
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _selection(selected, integrated=False)
    code, other, stderr = _create_in(capsys, monkeypatch, "other-session", repo, selected, lane_id="lane-02")
    assert code == 0, stderr
    worktree = pathlib.Path(record["worktree"])
    _leave_content(repo, worktree, "unmerged")
    branch = record["branch"]
    command = ("delete", "--lane", "lane-01", "--discard")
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
    code, result, stderr = _invoke(capsys, "delete", "--lane", "lane-01", "--discard")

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

    code, result, stderr = _invoke(capsys, "delete", "--lane", "lane-01", "--discard")

    assert code == 1 and "利用を始めた担当" in result["retained"][0]["reason"], stderr
    assert (worktree / "unfinished.txt").is_file() and record["branch"] in lane_records.branches(repo)


def _origin(tmp_path: pathlib.Path, repo: pathlib.Path) -> pathlib.Path:
    remote = tmp_path / "origin.git"
    git_repository.run_git(tmp_path, "init", "--bare", "--initial-branch=main", str(remote))
    git_repository.run_git(repo, "remote", "add", "origin", str(remote))
    git_repository.run_git(repo, "push", "origin", "main")
    return remote


@pytest.mark.usefixtures("idle_lane")
def test_successor_lists_previous_owner_and_takes_over_or_discards(tmp_path, monkeypatch, capsys):
    """オーケストレーターの交代後、後任は全割当の一覧から前任の登録を見つけて処置する。  pyfltr: allow-comment"""
    allow_lanes(monkeypatch, 2)
    repo, selected, finished = _create(tmp_path, monkeypatch, capsys)
    code, unfinished, stderr = _create_in(capsys, monkeypatch, "lane-test-session", repo, selected, lane_id="lane-02")
    assert code == 0, stderr
    finished_worktree = pathlib.Path(finished["worktree"])
    (finished_worktree / "done.txt").write_text("統合した成果\n", encoding="utf-8")
    git_repository.run_git(repo, "merge", "--ff-only", git_repository.commit_all(finished_worktree, "統合した成果"))
    _leave_content(repo, finished_worktree, "dirty")
    _leave_content(repo, pathlib.Path(unfinished["worktree"]), "unmerged")
    _assign(selected, "lane-01", "lane-02", integrated=("lane-01",))
    leases = hold_leases(monkeypatch, {_wi("lane-02"): "lane-test-session"})
    monkeypatch.setenv(lane_records.SESSION_ENV, "successor-session")

    # 登録は割当ごとに置かれ、作った会話に依らず後任の一覧に現れる。  # pyfltr: allow-comment
    code, listed, stderr = _invoke(capsys, "delete", "--list")
    assert code == 0, stderr
    assert {entry["record"]["lane"] for entry in listed["records"]} == {"lane-01", "lane-02"}

    code, first, stderr = _invoke(capsys, "delete")
    assert code == 1 and first["removed"] == ["lane-01"], stderr
    assert first["retained"][0]["reason"].startswith("割当のWIが処理中")
    # 前任がリースを持つ間は、後任の不要の明示も拒否する。  # pyfltr: allow-comment
    code, refused, stderr = _invoke(capsys, "delete", "--lane", "lane-02", "--discard")
    assert code == 1 and "別の会話が所有して処理中" in refused["retained"][0]["reason"], stderr
    leases.clear()
    code, second, stderr = _invoke(capsys, "delete", "--lane", "lane-02", "--discard")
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
    extra = ("--lane", "lane-01", "--discard") if discard else ()

    code, result, stderr = _invoke(capsys, "delete", *extra)

    if active:
        assert code == 1 and all(f"{user}が利用中" in result["retained"][0]["reason"] for user in active), stderr
        assert pathlib.Path(record["worktree"]).is_dir()
    else:
        assert code == 0 and result["removed"] == ["lane-01"], stderr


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
    code, result, stderr = _invoke(capsys, "delete", "--lane", "lane-01", "--discard")

    assert code == 0, stderr
    assert len(observed) == 2 and all(refs == before and stash == "" for refs, stash in observed)
    copies = {"lane.txt", "unfinished.txt", "output.bin"}
    leftovers = [path for path in tmp_path.rglob("*") if path.name in copies or path.suffix in {".bundle", ".patch"}]
    assert leftovers == []
    _assert_no_backup(repo, before, record["branch"], result)


@pytest.mark.usefixtures("idle_lane")
@pytest.mark.parametrize("origin_ref", ["pushed-by-lane", "fetched-only"])
def test_lane_delete_never_removes_origin_refs(tmp_path, monkeypatch, capsys, origin_ref):
    """originのrefは所有を推定せずに保持する。pushした担当がcommit-changesの手順で消す。  pyfltr: allow-comment"""
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    _selection(selected, integrated=False)
    remote = _origin(tmp_path, repo)
    branch = record["branch"]
    worktree = pathlib.Path(record["worktree"])
    head = git_repository.git_output(worktree, "rev-parse", "HEAD")
    if origin_ref == "pushed-by-lane":
        git_repository.run_git(worktree, "push", "origin", branch)
    else:
        git_repository.run_git(remote, "fetch", str(repo), f"main:refs/heads/{branch}")
        git_repository.run_git(repo, "fetch", "origin")
    assert git_repository.git_output(repo, "rev-parse", f"refs/remotes/origin/{branch}") == head

    code, result, stderr = _invoke(capsys, "delete", "--lane", "lane-01", "--discard")

    assert code == 0 and result["removed"] == ["lane-01"], stderr
    assert git_repository.git_output(remote, "for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}") == head


@pytest.mark.usefixtures("idle_lane")
@pytest.mark.parametrize("location", ["main", "other"])
@pytest.mark.parametrize("discard", [False, True])
def test_branch_checked_out_elsewhere_is_kept(tmp_path, monkeypatch, capsys, location, discard):
    """登録外のworktreeでcheckoutされたレーンのbranchは、先端が同じでも消さない。  pyfltr: allow-comment"""
    repo, selected, record = _create(tmp_path, monkeypatch, capsys)
    if discard:
        _selection(selected, integrated=False)
    branch = record["branch"]
    git_repository.run_git(repo, "worktree", "remove", record["worktree"])
    user = repo if location == "main" else tmp_path / "current-user"
    if location == "main":
        git_repository.run_git(repo, "switch", branch)
    else:
        git_repository.run_git(repo, "worktree", "add", str(user), branch)
    head = git_repository.git_output(user, "rev-parse", "HEAD")
    command = ("delete", "--lane", "lane-01", *(("--discard",) if discard else ()))

    code, result, stderr = _invoke(capsys, *command)

    assert code == 1 and "checkout" in result["retained"][0]["reason"], stderr
    assert git_repository.git_output(user, "rev-parse", "--abbrev-ref", "HEAD") == branch
    assert git_repository.git_output(repo, "rev-parse", f"refs/heads/{branch}") == head
    if location == "main":
        git_repository.run_git(repo, "switch", "main")
    else:
        git_repository.run_git(repo, "worktree", "remove", str(user))
    code, result, stderr = _invoke(capsys, *command)
    assert code == 0 and result["removed"] == ["lane-01"], stderr
    assert branch not in lane_records.branches(repo)


@pytest.mark.usefixtures("idle_lane")
@pytest.mark.parametrize("next_step", ["delete", "discard", "create"])
def test_creation_interrupted_after_registration_before_git(tmp_path, monkeypatch, capsys, next_step):
    """作成登録の書き込み後・Gitの作成前の中断は、回収でも作成の再試行でも続けられる。  pyfltr: allow-comment"""
    monkeypatch.setenv(lane_records.SESSION_ENV, "lane-test-session")
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    selected = tmp_path / "selection.yaml"
    _selection(selected)
    with monkeypatch.context() as patched:
        _interrupt(patched, ("worktree", "add"))
        code, _created, stderr = _create_in(capsys, monkeypatch, "lane-test-session", repo, selected)
    assert code == 2, stderr
    (path,) = lane_records.find_records("lane-01")
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert not stored["ready"] and not pathlib.Path(stored["worktree"]).exists()

    if next_step == "create":
        code, created, stderr = _create_in(capsys, monkeypatch, "lane-test-session", repo, selected)
        assert code == 0 and created["ready"] and pathlib.Path(created["worktree"]).is_dir(), stderr
        return
    extra = ("--lane", "lane-01", "--discard") if next_step == "discard" else ()
    code, result, stderr = _invoke(capsys, "delete", *extra)
    # Gitの資源が何も無い登録は、明示が無くても失う成果が無いため登録だけを回収し、消失を警告する。  # pyfltr: allow-comment
    assert code == 0 and result["removed"] == ["lane-01"], stderr
    assert [entry["lane"] for entry in result["missing"]] == ["lane-01"]
    assert not path.exists() and lane_records.branches(repo) == ["main"]


@pytest.mark.usefixtures("idle_lane")
def test_unregistered_trial_worktree_is_not_a_lane_target(tmp_path, monkeypatch, capsys):
    """負の対照（20261129-191317-001）: 登録の無い試行はレーンの明示回収でも消さない。  pyfltr: allow-comment"""
    repo, selected, _record = _create(tmp_path, monkeypatch, capsys)
    _selection(selected, integrated=False)
    trial = tmp_path / "unregistered-trial"
    git_repository.run_git(repo, "worktree", "add", "-b", "trial-without-registration", str(trial))
    (trial / "measure.txt").write_text("試行の出力", encoding="utf-8")

    code, result, stderr = _invoke(capsys, "delete", "--lane", "lane-01", "--discard", "--repo", str(repo))

    assert result["removed"] == ["lane-01"], stderr
    assert (trial / "measure.txt").is_file() and "trial-without-registration" in lane_records.branches(repo)


@pytest.mark.usefixtures("idle_lane")
def test_integration_worktree_lost_keeps_shared_branch_and_main(tmp_path, monkeypatch, capsys):
    """負の対照（20261202-161317-002）: 統合先が消えても対象レーンだけを消す。  pyfltr: allow-comment"""
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="main", commit_message="初期状態")
    target = tmp_path / "integration"
    git_repository.run_git(repo, "worktree", "add", "-b", "develop", str(target))
    selected = tmp_path / "selection.yaml"
    _selection(selected, integrated=False)
    code, record, stderr = _create_in(capsys, monkeypatch, "lane-test-session", target, selected)
    assert code == 0, stderr
    _leave_content(repo, pathlib.Path(record["worktree"]), "unmerged")
    git_repository.run_git(repo, "worktree", "remove", str(target))
    develop = git_repository.git_output(repo, "rev-parse", "develop")

    code, result, stderr = _invoke(capsys, "delete", "--lane", "lane-01", "--discard")

    assert git_repository.git_output(repo, "rev-parse", "develop") == develop
    assert git_repository.git_output(repo, "symbolic-ref", "--short", "HEAD") == "main"
    assert code == 0 and result["removed"] == ["lane-01"], stderr
    assert not pathlib.Path(record["worktree"]).exists() and record["branch"] not in lane_records.branches(repo)


@pytest.mark.usefixtures("idle_lane")
def test_finalizing_only_the_representative_keeps_the_waiting_lane(tmp_path, monkeypatch, capsys):
    """負の対照（20261202-203925-001）: 代表だけの最終化で待ちのレーンを消さない。  pyfltr: allow-comment"""
    allow_lanes(monkeypatch, 2)
    repo, selected, representative = _create(tmp_path, monkeypatch, capsys)
    code, waiting, stderr = _create_in(capsys, monkeypatch, "lane-test-session", repo, selected, lane_id="lane-02")
    assert code == 0, stderr
    _leave_content(repo, pathlib.Path(waiting["worktree"]), "unmerged")
    git_repository.run_git(pathlib.Path(representative["worktree"]), "merge", "--ff-only", waiting["branch"])
    git_repository.run_git(repo, "merge", "--ff-only", representative["branch"])
    # 待ちのレーンの成果は統合先から辿れるが、割当のWIはまだ処理中である。  # pyfltr: allow-comment
    _assign(selected, "lane-01", "lane-02", integrated=("lane-01",))
    hold_leases(monkeypatch, {_wi("lane-02"): "lane-test-session"})

    code, result, stderr = _invoke(capsys, "delete")

    assert code == 1 and result["removed"] == ["lane-01"], stderr
    assert result["retained"][0]["reason"].startswith("割当のWIが処理中")
    assert pathlib.Path(waiting["worktree"]).is_dir() and waiting["branch"] in lane_records.branches(repo)
