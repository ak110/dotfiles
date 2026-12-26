import pathlib
import subprocess

import pytest

from agent_toolkit._common.public_terms import Content, find_matches
from agent_toolkit._git.push_content import push_content
from agent_toolkit._testing.git_repository import commit_all, git_output, init_repository, run_git


def test_updates(tmp_path: pathlib.Path) -> None:
    repo = init_repository(tmp_path, files={"a": "既存\n"}, commit_message="送信済")
    base = git_output(repo, "rev-parse", "HEAD")
    (repo / "a").write_text("++KaZoo\n", encoding="utf-8")
    middle = commit_all(repo, "途中")
    (repo / "a").write_text("次\n", encoding="utf-8")
    (repo / "a").rename(repo / "小星雲 図")
    tip = commit_all(repo, "最後")
    run_git(repo, "tag", "-a", "v1", middle, "-m", "注釈")
    tag = git_output(repo, "rev-parse", "v1")
    zero = "0" * len(base)
    updates = [
        f"refs/heads/local {tip} refs/heads/公開 {base}\n",
        f"refs/tags/v1 {tag} refs/tags/v1 {zero}\n",
        f"(delete) {zero} refs/heads/削除 {base}\n",
    ]
    contents = list(push_content(repo, updates, remote_tips=[base]))
    assert Content("送信先ref refs/heads/公開", "refs/heads/公開") in contents
    assert Content("送信先ref refs/tags/v1", "refs/tags/v1") in contents
    assert Content(f"{tip} パス 小星雲 図", "小星雲 図") in contents
    assert Content(f"{tag} タグ", "注釈") in contents
    assert Content(f"{middle} a:1", "++KaZoo") in contents
    assert {m.term for m in find_matches(contents, ["ka", "星雲", "途中", "最後", "既存", "送信済", "削除"])} == {
        "ka",
        "星雲",
        "途中",
        "最後",
    }


def test_new_ref(tmp_path: pathlib.Path) -> None:
    repo = init_repository(tmp_path, files={"最初": "本文"}, commit_message="開始")
    base = git_output(repo, "rev-parse", "HEAD")
    tip = commit_all(repo, "空")
    zero = "0" * len(tip)
    contents = list(push_content(repo, [f"HEAD {tip} refs/heads/new {zero}"], remote_tips=[]))
    assert Content(f"{base} パス 最初", "最初") in contents
    assert Content(f"{base} 最初:1", "本文") in contents
    assert Content(f"{tip} メッセージ", "空\n") in contents
    assert not list(push_content(repo, [f"(delete) {zero} refs/heads/new {tip}"], remote_tips=[]))
    with pytest.raises(subprocess.CalledProcessError):
        list(push_content(repo, [f"HEAD {'1' * len(tip)} refs/heads/new {zero}"], remote_tips=[]))


def test_independent_branches_and_rename(tmp_path: pathlib.Path) -> None:
    repo = init_repository(tmp_path, files={"old": "元の行\n末尾\n"}, commit_message="初版")
    base = git_output(repo, "rev-parse", "HEAD")
    (repo / "old").rename(repo / "新 規")
    left = commit_all(repo, "改名")
    run_git(repo, "switch", "--detach", base)
    (repo / "old").write_text("元の行\n末尾\n独立\n", encoding="utf-8")
    right = commit_all(repo, "追記")
    contents = list(
        push_content(
            repo,
            [
                f"refs/heads/l {left} refs/heads/l {base}",
                f"refs/heads/r {right} refs/heads/r {base}",
            ],
            remote_tips=[base],
        )
    )
    assert Content(f"{left} パス 新 規", "新 規") in contents
    assert Content(f"{right} old:3", "独立") in contents
    assert not find_matches(contents, ["元の行", "初版"])


def test_new_refs_on_populated_remote(tmp_path: pathlib.Path) -> None:
    repo = init_repository(tmp_path, files={"a": "旧語\n"}, commit_message="初版")
    (repo / "a").unlink()
    sent = commit_all(repo, "削除")
    remote = tmp_path / "destination.git"
    run_git(repo, "clone", "--bare", ".", str(remote))
    peer = init_repository(tmp_path / "peer", files={"other": "別端末"}, commit_message="別のブランチ")
    run_git(peer, "push", str(remote), "HEAD:refs/heads/other")
    (repo / "a").write_text("中間語\n", encoding="utf-8")
    commit_all(repo, "途中")
    (repo / "a").unlink()
    tip = commit_all(repo, "最後")
    run_git(repo, "tag", "-a", "v2", "-m", "注釈")
    tag = git_output(repo, "rev-parse", "v2")
    zero = "0" * len(tip)
    tips = [line.split()[0] for line in git_output(repo, "ls-remote", "--refs", str(remote)).splitlines()]
    branch = f"HEAD {tip} refs/heads/new {zero}"
    release = f"refs/tags/v2 {tag} refs/tags/v2 {zero}"
    for updates in ([branch], [release], [branch, release, f"HEAD {tip} refs/heads/main {sent}"]):
        contents = push_content(repo, updates, remote_tips=tips)
        assert {m.term for m in find_matches(contents, ["旧語", "中間語", "初版"])} == {"中間語"}


def test_lone_carriage_return_and_nul_do_not_hide_added_lines(tmp_path: pathlib.Path) -> None:
    repo = init_repository(tmp_path, files={"a": "初版\n"}, commit_message="初版")
    base = git_output(repo, "rev-parse", "HEAD")
    (repo / "cr").write_bytes(b"safe\rAFTERCR tail\ncrlf\r\n")
    (repo / "nul").write_bytes(b"a line\n" * 1500 + b"\0\ncommit fake\n\0AFTERNUL\n")
    middle = commit_all(repo, "途中")
    (repo / "z").write_text("次のコミット\n", encoding="utf-8")
    tip = commit_all(repo, "最後")
    contents = list(push_content(repo, [f"refs/heads/m {tip} refs/heads/m {base}"], remote_tips=[base]))
    assert Content(f"{middle} cr:1", "safe\rAFTERCR tail") in contents
    assert Content(f"{middle} cr:2", "crlf") in contents
    assert Content(f"{middle} nul:1503", "\0AFTERNUL") in contents
    assert Content(f"{tip} z:1", "次のコミット") in contents
