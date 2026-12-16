"""統合先と異なる送信先refへ渡す公開前照合の公開CLIの通し試験。

実リポジトリの照会（`git ls-remote`）は、照会結果の表で置き換える。照会そのものは`remote_ref_head`の試験が確かめる。
pyfltr: allow-comment
"""

from __future__ import annotations

import json
import pathlib

import pytest

from agent_toolkit._atk import lane_publication
from agent_toolkit._common.next_action import ActionableError
from agent_toolkit._git import remote as git_remote
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.process_flow_publication_support import _check_publication as _check_publication
from agent_toolkit._testing.process_flow_publication_support import _publication_lane as _publication_lane
from agent_toolkit._testing.process_flow_support import _add_awi as _add_awi
from agent_toolkit._testing.process_flow_support import _adopt as _adopt
from agent_toolkit._testing.process_flow_support import _Flow as _Flow
from agent_toolkit._testing.process_flow_support import _flow as _flow
from agent_toolkit._testing.process_flow_support import _implement as _implement
from agent_toolkit._testing.process_flow_support import _integrate as _integrate
from agent_toolkit._testing.process_flow_support import _manifest as _manifest

__all__ = ["_flow"]

pytestmark = pytest.mark.timeout(120)

_FEATURE = "refs/heads/feature"
_MAIN = "refs/heads/main"


def _fake_remote(monkeypatch: pytest.MonkeyPatch, refs: dict[str, str | None]) -> list[str]:
    queried: list[str] = []

    def head(_worktree: pathlib.Path, remote: str, ref: str, *, timeout: float) -> str | None:
        assert remote == "origin" and timeout > 0
        queried.append(ref)
        value = refs.get(ref)
        if value == "error":
            raise ValueError(f"{ref}を照会できない")
        return value

    monkeypatch.setattr(git_remote, "remote_ref_head", head)
    return queried


@pytest.mark.cpu_limit(3.0, reason="実Gitで統合した同じ候補を、送信先の状態ごとに読み取り専用で照合する。")
def test_publication_to_another_branch_binds_integration_and_destination(flow: _Flow, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = str(flow.repo)
    first, pending = (_add_awi(flow, title) for title in ("今回", "未処置"))
    git_repository.run_git(flow.repo, "commit", "--allow-empty", "-m", "公開済み")
    published = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "commit", "--allow-empty", "-m", "統合先の基点")
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    lane = _publication_lane(flow, first, pending)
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
    owner = str(lane["record_path"])
    refs: dict[str, str | None] = {_MAIN: base}
    queried = _fake_remote(monkeypatch, refs)

    def check(check_base: str, *args: str, wis: tuple[str, ...] = (first,)) -> tuple[int, dict, str]:
        code, out, err = _check_publication(
            flow, check_base, head, "--record", owner, *args, *[arg for wi in wis for arg in ("--wi", wi)]
        )
        return code, (json.loads(out) if code == 0 else {}), err

    integration = git_repository.git_output(flow.repo, "rev-parse", "refs/heads/main")

    # pyfltr: allow-comment 新規の送信先: 照会で不存在を確かめ、統合先の基点から照合する。
    code, out, error = check(base, "--destination", "feature", "--destination-absent")
    assert code == 0, error
    assert out["ref"] == _FEATURE and out["integration_ref"] == _MAIN and out["destination_observed"] is None
    assert out["candidate"] == head and out["base"] == base and out["wis"] == [first]
    assert queried.count(_FEATURE) == 2

    # pyfltr: allow-comment 既存の送信先: 照会した先端を基点にする。
    refs[_FEATURE] = base
    code, out, error = check(base, "--destination", "feature", "--destination-head", base)
    assert code == 0, error
    assert out["ref"] == _FEATURE and out["destination_observed"] == base

    # pyfltr: allow-comment 送信先の先端が古く、送信差分に未検収のcommitが入る。
    refs[_FEATURE] = published
    code, _, error = check(published, "--destination", "feature", "--destination-head", published)
    assert code == 1 and "実送信範囲に最終化を証明できないcommit" in error

    # pyfltr: allow-comment 観測と照会の不一致（作成・移動・消失）と、照会の失敗。
    for state, args in (
        (base, ("--destination-absent",)),
        (None, ("--destination-head", base)),
        (published, ("--destination-head", base)),
        ("error", ("--destination-absent",)),
    ):
        refs[_FEATURE] = state
        code, _, error = check(base, "--destination", "feature", *args)
        assert code == 1, (state, args)
        assert ("照会結果が指定した観測と一致しない" in error) or ("照会できない" in error)

    # pyfltr: allow-comment 取得済みの追跡refが無いだけでは不存在としない（照会で実在が分かる）。
    refs[_FEATURE] = base
    assert git_repository.run_git(
        flow.repo, "show-ref", "--verify", "--quiet", "refs/remotes/origin/feature", check=False
    ).returncode
    code, _, error = check(base, "--destination", "feature", "--destination-absent")
    assert code == 1 and "照会結果が指定した観測と一致しない" in error

    # pyfltr: allow-comment 新規の送信先の基点が、実リポジトリの統合先に含まれない。
    refs[_FEATURE] = None
    refs[_MAIN] = published
    code, _, error = check(base, "--destination", "feature", "--destination-absent")
    assert code == 1 and "実リポジトリのrefs/heads/mainに含まれる" in error
    refs[_MAIN] = base

    # pyfltr: allow-comment WIの不一致と、統合先と同じbranchの指定。
    code, _, error = check(base, "--destination", "feature", "--destination-absent", wis=(first, pending))
    assert code == 1 and "公開対象のWI集合" in error
    code, _, error = check(base, "--destination", "main", "--destination-absent")
    assert code == 1 and "統合先と異なるbranch" in error

    # pyfltr: allow-comment 照合中に送信先が作られる。
    answers = iter([None, base])
    monkeypatch.setattr(
        git_remote, "remote_ref_head", lambda _w, _r, ref, *, timeout: next(answers) if ref == _FEATURE else base
    )
    code, _, error = check(base, "--destination", "feature", "--destination-absent")
    assert code == 1 and "照合中に" in error

    # pyfltr: allow-comment 同じrefへ送る既存の経路は変わらない。
    code, out, error = check(base)
    assert code == 0 and out["ref"] == _MAIN and "integration_ref" not in out, error
    assert git_repository.git_output(flow.repo, "rev-parse", "refs/heads/main") == integration


def test_destination_options_require_observed_state(flow: _Flow) -> None:
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    for args in (("--destination", "feature"), ("--destination-absent",)):
        code, _, error = _check_publication(flow, base, base, "--record", str(flow.tmp / "none.json"), "--wi", "x.md", *args)
        assert code == 2 and "--destination" in error


def test_remote_ref_head_distinguishes_absence_from_failure(tmp_path: pathlib.Path) -> None:
    bare = git_repository.init_bare_repository(tmp_path / "remote.git")
    work = git_repository.init_repository(tmp_path / "work", initial_branch="main", origin=str(bare), commit_message="init")
    git_repository.run_git(work, "push", "--quiet", "origin", "main")
    head = git_repository.git_output(work, "rev-parse", "HEAD")
    assert git_remote.remote_ref_head(work, "origin", _MAIN, timeout=30) == head
    assert git_remote.remote_ref_head(work, "origin", _FEATURE, timeout=30) is None
    with pytest.raises(ValueError, match="照会できない"):
        git_remote.remote_ref_head(work, str(tmp_path / "missing.git"), _MAIN, timeout=30)


@pytest.mark.cpu_limit(3.0, reason="一時Gitリポジトリのサブモジュールと作業ツリーを使って公開前照合を確かめる。")
def test_publication_accepts_both_submodule_worktree_and_git_dir(flow: _Flow) -> None:
    parent = flow.repo
    source = git_repository.init_repository(
        flow.tmp / "source", initial_branch="main", files={"src/model.py": "x = 1\n"}, commit_message="基点"
    )
    git_repository.run_git(parent, "-c", "protocol.file.allow=always", "submodule", "add", str(source), "sub")
    flow.repo = parent / "sub"
    git_repository.run_git(flow.repo, "remote", "set-url", "origin", "https://github.com/test/repo.git")
    git_repository.run_git(flow.repo, "config", "remote.origin.skipFetchAll", "true")
    base = git_repository.git_output(flow.repo, "rev-parse", "HEAD")
    git_repository.run_git(flow.repo, "update-ref", "refs/remotes/origin/main", base)
    wi = _add_awi(flow, "変更")
    lane = _publication_lane(flow, wi)
    flow.ok("wi", "start-processing", wi, "--target-repo", str(flow.repo))
    flow.ok("wi", "commit")
    head = _implement(flow, lane, wi)
    manifest = _manifest(flow, [{"name": wi, "commands": [_adopt(flow, wi, head)]}], processed_wis=[wi])
    git_dir = pathlib.Path(git_repository.git_output(flow.repo, "rev-parse", "--absolute-git-dir"))
    code, result, error = _integrate(flow, lane, head, manifest)
    assert code == 0 and result["phase"] == "finalized", error
    record = pathlib.Path(lane["record_path"])
    saved = json.loads(record.read_text(encoding="utf-8"))
    assert pathlib.Path(saved["integration"]["input"]["target"]) == flow.repo.resolve()

    for path in (flow.repo, git_dir):
        code, out, error = _check_publication(flow, base, head, "--record", str(record), "--wi", wi, "--work-dir", str(path))
        assert code == 0, error
        assert json.loads(out)["wis"] == [wi]

    linked = flow.tmp / "linked"
    git_repository.run_git(flow.repo, "worktree", "add", "-b", "another", str(linked), head)
    assert git_repository.git_output(linked, "rev-parse", "--path-format=absolute", "--git-common-dir") == git_dir.as_posix()
    for path in (parent, linked):
        code, _, error = _check_publication(flow, base, head, "--record", str(record), "--wi", wi, "--work-dir", str(path))
        assert code == 1, error
        with pytest.raises(ActionableError, match="が前回の統合先"):
            lane_publication.retain_unsent_finalization(saved, target=path, branch="main")
    assert lane_publication.retain_unsent_finalization(saved, target=flow.repo, branch="main")
