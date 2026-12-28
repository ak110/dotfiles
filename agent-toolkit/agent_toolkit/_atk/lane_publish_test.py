from __future__ import annotations

import contextlib
import dataclasses
import json
import pathlib
import subprocess
from typing import Any

import pytest

from agent_toolkit._atk import lane_publication, lane_publish, lane_records, publication_mark
from agent_toolkit._common import agents_db
from agent_toolkit._git import command as git_command
from agent_toolkit._git import remote as git_remote
from agent_toolkit._testing import git_repository
from agent_toolkit._testing.lane_template import LaneTemplate, _lane_tmp_path
from agent_toolkit._testing.process_flow_publication_support import _finalize as _finalize
from agent_toolkit._testing.process_flow_publication_support import _publication_lane as _publication_lane
from agent_toolkit._testing.process_flow_publication_support import _start as _start
from agent_toolkit._testing.process_flow_publication_support import _track as _track
from agent_toolkit._testing.process_flow_support import _add_awi as _add_awi
from agent_toolkit._testing.process_flow_support import _Flow as _Flow
from agent_toolkit._testing.process_flow_support import _flow as _flow
from agent_toolkit._testing.process_flow_support import _implement as _implement

__all__ = ["_flow", "_lane_tmp_path"]

pytestmark = pytest.mark.timeout(120)

_REPOSITORY = "github.com/test/repo"


@dataclasses.dataclass
class _Site:
    flow: _Flow
    base: str
    candidate: str
    wi: str
    bare: pathlib.Path
    pushes: list[list[str]] = dataclasses.field(default_factory=list)
    verified: dict[str, str] = dataclasses.field(default_factory=dict)

    def verify(self, *command: str) -> str:
        tree = self.flow.tmp / f"verify-{len(list(self.flow.tmp.glob('verify-*')))}"
        git_repository.run_git(self.flow.repo, "worktree", "add", "--quiet", "--detach", str(tree), self.candidate)
        with contextlib.chdir(tree):
            _, out, err = self.flow.atk("run-script", "verify-command", "--", *command)
        assert out, err
        return json.loads(out)["record_path"]

    def publish(self, *args: str, repository: str = _REPOSITORY, record: str = "") -> tuple[int, dict[str, Any], str]:
        if not record and self.candidate not in self.verified:
            self.verified[self.candidate] = self.verify("git", "diff", "--check")
        code, out, err = self.flow.atk(
            *("run-script", "publish-candidate", "--", "--work-dir", str(self.flow.repo), "--repository", repository),
            *("--branch", "refs/heads/main", "--base", self.base, "--candidate", self.candidate),
            *("--verification", record or self.verified[self.candidate], *args),
        )
        assert len(out.splitlines()) == (code == 0), out + err
        return code, json.loads(out) if out else {}, err

    def published(self, ref: str = "refs/heads/main") -> str:
        return git_repository.git_output(self.bare, "rev-parse", ref)

    def commit(self, parent: str, message: str) -> str:
        return git_repository.git_output(self.flow.repo, "commit-tree", f"{parent}^{{tree}}", "-p", parent, "-m", message)


type _Publication = tuple[str, str, str]


@pytest.fixture(name="lane_template", scope="module")
def _lane_template(tmp_path_factory: pytest.TempPathFactory) -> LaneTemplate[_Publication]:
    return LaneTemplate(tmp_path_factory.mktemp("publish"))


@pytest.fixture(name="site")
def _site(
    tmp_path: pathlib.Path,
    lane_template: LaneTemplate[_Publication],
    request: pytest.FixtureRequest,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> _Site:
    bare = tmp_path / "origin.git"

    def build() -> _Publication:
        source: _Flow = request.getfixturevalue("flow")
        wi = _add_awi(source, "公開対象")
        base = _track(source)
        lane = _publication_lane(source, wi)
        _start(source, wi)
        candidate = _finalize(source, lane, _implement(source, lane, wi))
        git_repository.init_bare_repository(bare)
        git_repository.run_git(source.repo, "remote", "set-url", "origin", str(bare))
        git_repository.run_git(source.repo, "push", "--quiet", "origin", f"{base}:refs/heads/main")
        return base, candidate, wi

    base, candidate, wi = lane_template.prepare(build)
    flow = _Flow(tmp_path, tmp_path / "repo", tmp_path / "notes", capsys)
    monkeypatch.setenv("AGENT_TOOLKIT_PRIVATE_NOTES", str(flow.notes))
    monkeypatch.setenv(lane_records.SESSION_ENV, "flow-owner")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "flow-owner")
    monkeypatch.setenv(agents_db.AGENT_ENV, "publisher")
    site = _Site(flow, base, candidate, wi, bare)
    normalize, run = git_remote.normalize_remote_url, git_command.run

    def spy(args: list[str], *rest: Any, **kwargs: Any) -> Any:
        if args[0] == "push" and "origin" in args and "--dry-run" not in args:
            site.pushes.append(list(args))
        return run(args, *rest, **kwargs)

    monkeypatch.setattr(git_remote, "normalize_remote_url", lambda url: _REPOSITORY if url == str(bare) else normalize(url))
    monkeypatch.setattr(git_command, "run", spy)
    return site


@pytest.mark.cpu_limit(5.0, reason="実Gitで取り込んだ候補を公開し、公開先が進んだ後まで同じ引数で再実行する。")
def test_publication_sends_only_the_checked_candidate_once(site: _Site) -> None:
    git_repository.run_git(site.flow.repo, "commit", "--allow-empty", "-m", "別のレーンの取り込み")
    code, result, err = site.publish(repository="github.com/Test/Repo")
    assert code == 0 and site.published() == site.candidate, err
    assert result == {
        **{"repository": _REPOSITORY, "ref": "refs/heads/main", "base": site.base, "candidate": site.candidate},
        **{"wis": [{"name": site.wi, "settlement": "adopted"}], "commits_without_wi": 0},
        **{"published_head": site.candidate, "sent": True},
    }
    assert publication_mark.repository("publisher") is None

    clone = site.flow.tmp / "clone"
    git_repository.run_git(site.flow.tmp, "clone", "--quiet", "--branch", "main", str(site.bare), str(clone))
    later = git_repository.git_output(clone, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "ほかの場所の公開")
    for head in (site.candidate, later):
        git_repository.run_git(clone, "push", "--quiet", "origin", f"{head}:refs/heads/main")
        code, result, err = site.publish()
        assert (code, result["sent"], result["published_head"]) == (0, False, head), err
    assert site.published() == later and len(site.pushes) == 1


@pytest.mark.cpu_limit(5.0, reason="実Gitの送信が届いた後か届く前に応答を失い、同じ引数で再開する。")
@pytest.mark.parametrize("arrived", [True, False])
@pytest.mark.parametrize("lost", ["exit", "timeout"])
def test_publication_resumes_after_a_lost_response(
    site: _Site, monkeypatch: pytest.MonkeyPatch, arrived: bool, lost: str
) -> None:
    run = git_command.run

    def interrupted(args: list[str], *rest: Any, **kwargs: Any) -> Any:
        if args[0] != "push" or "--dry-run" in args:
            return run(args, *rest, **kwargs)
        if arrived:
            run(args, *rest, **kwargs)
        if lost == "timeout":
            raise subprocess.TimeoutExpired(args, 1)
        return subprocess.CompletedProcess(args, 128, "", "接続が切れた")

    with monkeypatch.context() as patch:
        patch.setattr(git_command, "run", interrupted)
        code, _, err = site.publish()
    assert code == (0 if arrived and lost == "exit" else 1), err
    assert publication_mark.repository("publisher") is None
    assert "次の操作: " in err or not code

    code, result, err = site.publish()
    assert (code, result["sent"]) == (0, not arrived), err
    assert site.published() == site.candidate and len(site.pushes) == 1


@pytest.mark.cpu_limit(5.0, reason="実Gitの公開先か照合の前提を動かし、送信前に止まることを確かめる。")
@pytest.mark.parametrize("moved", ["tracking", "remote", "remote-during-check"])
def test_publication_does_not_overwrite_a_moved_destination(site: _Site, monkeypatch: pytest.MonkeyPatch, moved: str) -> None:
    other = site.commit(site.base, "他者の送信")
    git_repository.run_git(site.flow.repo, "push", "--quiet", str(site.bare), f"{other}:refs/heads/other")
    read = lane_publication.trailer_wis

    def move(*args: Any, **kwargs: Any) -> Any:
        git_repository.run_git(site.bare, "update-ref", "refs/heads/main", other)
        return read(*args, **kwargs)

    if moved == "tracking":
        _track(site.flow, other)
    elif moved == "remote":
        git_repository.run_git(site.bare, "update-ref", "refs/heads/main", other)
    else:
        monkeypatch.setattr(lane_publication, "trailer_wis", move)
    code, _, err = site.publish()
    assert code == 1 and "次の操作: " in err, err
    assert site.published() == (site.base if moved == "tracking" else other)
    assert publication_mark.repository("publisher") is None


@pytest.mark.cpu_limit(5.0, reason="実Gitの作業ツリーで検証の記録を作り、候補の合格を示さない記録ごとに公開を試す。")
@pytest.mark.parametrize("record", ["failed", "other-commit", "dirty", "missing", "broken"])
def test_publication_requires_passed_verification_of_the_candidate(site: _Site, record: str) -> None:
    passed = site.verify("git", "diff", "--check")
    path = site.flow.tmp / "record.json"
    if record == "failed":
        path = pathlib.Path(site.verify("git", "rev-parse", "--verify", "missing"))
    elif record == "other-commit":
        checked, site.candidate = site.candidate, site.base
        path = pathlib.Path(site.verify("git", "diff", "--check"))
        site.candidate = checked
    elif record == "dirty":
        path.write_text(json.dumps(json.loads(pathlib.Path(passed).read_text(encoding="utf-8")) | {"git_status": ["?? x"]}))
    elif record == "broken":
        path.write_text("[]", encoding="utf-8")
    code, _, err = site.publish("--verification", str(path), record=passed)
    assert code == 1 and str(path) in err and "verify-command" in err, err
    assert not site.pushes and site.published() == site.base
    assert publication_mark.repository("publisher") is None
    code, result, err = site.publish(record=passed)
    assert code == 0 and result["sent"], err


def test_publication_is_marked_only_while_it_runs_and_dry_run_failure_sends_nothing(
    site: _Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, marks = git_command.run, []

    def refused(args: list[str], *rest: Any, **kwargs: Any) -> Any:
        if args[0] == "push":
            marks.append(publication_mark.repository("publisher"))
            return subprocess.CompletedProcess(args, 1, "", "拒否")
        return run(args, *rest, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(git_command, "run", refused)
        code, _, err = site.publish()
    assert code == 1 and "--dry-run" in err and "拒否" in err, err
    assert marks == [site.flow.repo.resolve()] and publication_mark.repository("publisher") is None
    assert site.published() == site.base


def test_publication_rejects_an_unsettled_wi_and_a_foreign_origin(site: _Site) -> None:
    pending = _add_awi(site.flow, "未処置")
    git_repository.run_git(site.flow.repo, "commit", "--allow-empty", "-m", f"test: 途中\n\nWI: {pending}")
    checked, site.candidate = site.candidate, git_repository.git_output(site.flow.repo, "rev-parse", "HEAD")
    code, _, err = site.publish()
    assert code == 1 and pending in err, err
    site.candidate = checked
    code, _, err = site.publish(repository="github.com/Other/Repo")
    assert code == 1 and "github.com/other/repo" in err and f"origin: {_REPOSITORY}" in err
    assert not site.pushes and site.published() == site.base


@pytest.mark.cpu_limit(
    5.0, reason="実Gitで取り込んだ候補を照合する間に、公開先ブランチを進めるか、候補を含まない位置へ動かす。"
)
@pytest.mark.parametrize("contained", [True, False], ids=["先端が進む", "候補を含まなくなる"])
def test_branch_moved_during_check(site: _Site, monkeypatch: pytest.MonkeyPatch, contained: bool) -> None:
    repo = site.flow.repo
    read = lane_publication.trailer_wis

    def move(*args: Any, **kwargs: Any) -> Any:
        parent = site.candidate if contained else site.base
        moved = git_repository.git_output(repo, "commit-tree", f"{parent}^{{tree}}", "-p", parent, "-m", "照合中の取り込み")
        git_repository.run_git(repo, "update-ref", "refs/heads/main", moved)
        return read(*args, **kwargs)

    monkeypatch.setattr(lane_publication, "trailer_wis", move)
    code, result, err = site.publish()
    if contained:
        assert code == 0 and site.published() == site.candidate, err
    else:
        assert (code, result, site.pushes) == (1, {}, []) and "照合中に" in err, err


@pytest.mark.cpu_limit(4.0, reason="別の送信先への公開と短縮名での再実行を実Gitで確かめる。")
def test_publish_to_a_new_destination_and_rerun_with_short_name(site: _Site) -> None:
    ref = "refs/heads/topic/release"
    for name, sent in ((ref, True), ("topic/release", False)):
        code, result, err = site.publish("--destination", name, "--destination-absent")
        assert (code, result["ref"], result["sent"]) == (0, ref, sent), err
    assert site.published(ref) == site.candidate and site.published() == site.base
    assert len(site.pushes) == 1


@pytest.mark.parametrize(
    "suffix", ["", "（反映内容1）", "（注）別名.md", "(注)", "（注）.md", "（注", "（注）（別）", "別名（注）"]
)
def test_publication_checks_only_a_single_trailing_annotation(site: _Site, suffix: str) -> None:
    wi = site.wi
    repo = site.flow.repo
    git_repository.run_git(repo, "commit", "--allow-empty", "-m", f"test: 注記の照合\n\nWI: {wi}\nWI: {wi}{suffix}")
    site.candidate = git_repository.git_output(repo, "rev-parse", "HEAD")
    code, result, err = site.publish()
    if suffix in ("", "（反映内容1）"):
        assert code == 0 and result["sent"], err
        assert result["wis"].count({"name": wi, "settlement": "adopted"}) == 1
        assert ("規範外" in err) == bool(suffix)
    else:
        assert code == 1 and not site.pushes, err
        assert wi + suffix in err


@pytest.mark.parametrize("agent", ["", "publisher"])
def test_publication_outside_a_repository_explains_the_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], agent: str
) -> None:
    monkeypatch.setenv(agents_db.AGENT_ENV, agent)
    oid = "1" * 40
    code = lane_publish.main(
        [
            *("--work-dir", str(tmp_path), "--repository", _REPOSITORY, "--branch", "main"),
            *("--base", oid, "--candidate", oid, "--verification", str(tmp_path / "record.json")),
        ]
    )
    assert code == 1 and "次の操作: " in capsys.readouterr().err
