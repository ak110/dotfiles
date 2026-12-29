import json
import pathlib
import re
import subprocess
import typing

import pytest
import rust_releases
import yaml
from agent_toolkit._testing import git_repository

from pytools._internal import setup_atk_launcher, setup_statusline_binary

_LAUNCHER, _STATUSLINE = rust_releases.BINARIES
_ROOT = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture(name="repo")
def _repo(tmp_path: pathlib.Path) -> pathlib.Path:
    files = {f"{binary.source}/Cargo.toml": f'[package]\nname = "{binary.crate}"\n' for binary in rust_releases.BINARIES}
    return git_repository.init_repository(tmp_path / "repo", files=files, commit_message="initial")


class _GitHub:
    def __init__(self, repo: pathlib.Path, releases: dict[str, dict[str, object]] | None = None) -> None:
        self.repo = repo
        self.releases = releases or {}
        self.artifacts: dict[str, bytes] = {}
        self.rejected = ""
        self.verified: list[list[str]] = []
        self.created: list[list[str]] = []
        self.fail_upload = False

    def run(self, *argv: str, cwd: pathlib.Path) -> subprocess.CompletedProcess[str]:
        assert cwd == self.repo
        code, output = self._answer(list(argv))
        error = "release not found" if argv[1:3] == ("release", "view") else "失敗"
        return subprocess.CompletedProcess(argv, code, output, "" if code == 0 else error)

    def _answer(self, argv: list[str]) -> tuple[int, str]:
        if argv[:2] == ["git", "ls-remote"]:
            return (0 if argv[-1].removeprefix("refs/tags/") in self.releases else 2), ""
        if argv[0] == "git":
            return 0, git_repository.git_output(self.repo, *argv[1:])
        if argv[1:3] == ["release", "view"]:
            release = self.releases.get(argv[3])
            return (1, "") if release is None else (0, json.dumps(release))
        if argv[1:3] == ["run", "download"]:
            folder, prefix = pathlib.Path(argv[argv.index("--dir") + 1]), argv[argv.index("--pattern") + 1].rstrip("*")
            for name, content in self.artifacts.items():
                (folder / f"{prefix}{name}").mkdir()
                (folder / f"{prefix}{name}" / name).write_bytes(content)
            return 0, ""
        if argv[1:3] == ["attestation", "verify"]:
            self.verified.append(argv)
            return (1 if self.rejected and argv[3].endswith(self.rejected) else 0), ""
        if argv[1:3] == ["release", "upload"]:
            assert self.releases[argv[3]]["isDraft"] and "--clobber" in argv
            names = [pathlib.Path(arg).name for arg in argv if pathlib.Path(arg).name in self.artifacts]
            self.releases[argv[3]]["assets"] = [{"name": name} for name in (names[:1] if self.fail_upload else names)]
            return int(self.fail_upload), ""
        if argv[1:3] == ["release", "edit"]:
            assert "--draft=false" in argv and "--latest=false" in argv
            self.releases[argv[3]]["isDraft"] = False
            return 0, ""
        assert argv[1:3] == ["release", "create"] and "--draft" in argv
        self.releases[argv[3]] = {"isDraft": True, "isPrerelease": "--prerelease" in argv, "assets": []}
        self.created.append(argv)
        return 0, ""


def _release(binary: rust_releases.Binary, state: str) -> dict[str, object]:
    assets = binary.assets[:1] if state == "incomplete" else binary.assets
    return {
        "isDraft": state == "draft",
        "isPrerelease": state == "prerelease",
        "assets": [{"name": name, "state": "uploaded"} for name in assets],
    }


def _github(monkeypatch: pytest.MonkeyPatch, repo: pathlib.Path, **releases: typing.Any) -> _GitHub:
    github = _GitHub(repo, **releases)
    monkeypatch.setattr(rust_releases, "_run", github.run)
    return github


def test_names_match_the_ci_artifacts_and_the_installers() -> None:
    jobs = yaml.safe_load((_ROOT / ".github/workflows/ci.yaml").read_text(encoding="utf-8"))["jobs"]
    outputs = jobs["common-ci-owner"]["outputs"]
    installers = {"atk-launcher": setup_atk_launcher.BINARY, "claude-statusline": setup_statusline_binary.BINARY}
    builds = {"atk-launcher": "atk-launcher-build", "claude-statusline": "statusline-build"}
    for binary in rust_releases.BINARIES:
        assert outputs[binary.output] == f"${{{{ steps.rust-releases.outputs.{binary.output} }}}}"
        build = jobs[builds[binary.crate]]
        assert build["if"] == f"needs.common-ci-owner.outputs.{binary.output} == 'true'"
        rows = build["strategy"]["matrix"]["include"]
        built = {row.get("asset") or f"atk-launcher-{row['target']}{'.exe' * row['os'].startswith('windows')}" for row in rows}
        assert built == set(binary.assets) == set(installers[binary.crate].assets.values())
        assert build["steps"][-1]["with"]["name"].startswith(f"{binary.artifact_prefix}${{{{")
        assert installers[binary.crate].crate == binary.crate


@pytest.mark.parametrize("binary", rust_releases.BINARIES, ids=lambda binary: binary.crate)
@pytest.mark.parametrize(
    ("branch", "stable", "develop", "expected"),
    [
        ("develop", "formal", None, False),
        ("develop", None, "prerelease", False),
        ("develop", None, None, True),
        ("develop", "incomplete", "formal", True),
        ("release/2026-12-09", "formal", None, False),
        ("release/2026-12-09", None, "prerelease", True),
        ("release/2026-12-09", "draft", None, True),
        ("release/2026-12-09", "prerelease", None, True),
    ],
)
def test_artifacts_are_built_only_without_a_complete_release_of_the_same_source(
    repo: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    binary: rust_releases.Binary,
    branch: str,
    stable: str | None,
    develop: str | None,
    expected: bool,
) -> None:
    oid = git_repository.git_output(repo, "rev-parse", f"HEAD:{binary.source}")
    states = {f"{binary.crate}-{oid}": stable, f"{binary.crate}-develop-{oid}": develop}
    _github(monkeypatch, repo, releases={tag: _release(binary, state) for tag, state in states.items() if state})
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.chdir(repo)

    assert rust_releases.main(["needed", "--ref", f"refs/heads/{branch}"]) == 0

    values = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert values.pop(binary.output) == str(expected).lower()
    assert list(values.values()) == ["true"]


@pytest.mark.parametrize(
    ("branch", "stable", "develop", "listed"),
    [
        ("develop", "formal", None, False),
        ("develop", None, "prerelease", False),
        ("develop", None, None, True),
        ("develop", None, "incomplete", True),
        ("develop", None, "formal", True),
        ("release/2026-12-09", "formal", None, False),
        ("release/2026-12-09", None, "prerelease", True),
        ("release/2026-12-09", "draft", None, True),
        ("master", "formal", None, False),
        ("master", None, None, True),
        ("master", "incomplete", None, True),
    ],
)
def test_release_jobs_run_only_for_crates_without_a_complete_release(
    repo: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    branch: str,
    stable: str | None,
    develop: str | None,
    listed: bool,
) -> None:
    oids = {binary: git_repository.git_output(repo, "rev-parse", f"HEAD:{binary.source}") for binary in rust_releases.BINARIES}
    launcher = f"{_LAUNCHER.crate}-{oids[_LAUNCHER]}"
    states = {launcher: stable, launcher.replace("-launcher-", "-launcher-develop-"): develop}
    releases = {tag: _release(_LAUNCHER, state) for tag, state in states.items() if state}
    _github(
        monkeypatch, repo, releases=releases | {f"{_STATUSLINE.crate}-{oids[_STATUSLINE]}": _release(_STATUSLINE, "formal")}
    )
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.chdir(repo)

    assert rust_releases.main(["tags", "--branch", branch]) == 0

    tag = f"{_LAUNCHER.crate}-{'develop-' if branch == 'develop' else ''}{oids[_LAUNCHER]}"
    rows = json.loads(output.read_text(encoding="utf-8").removeprefix("releases="))
    assert rows == ([{"crate": "atk-launcher", "tag": tag}] if listed else [])


def test_only_the_changed_crate_gets_a_new_tag(repo: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _github(monkeypatch, repo)
    before = {row["crate"]: row["tag"] for row in rust_releases.tags(repo, "release/x")}
    (repo / _STATUSLINE.source / "main.rs").write_text("fn main() {}\n", encoding="utf-8")
    git_repository.run_git(repo, "add", ".")
    git_repository.run_git(repo, "commit", "--quiet", "-m", "change")

    after = {row["crate"]: row["tag"] for row in rust_releases.tags(repo, "release/x")}

    assert {crate: tag != before[crate] for crate, tag in after.items()} == {"atk-launcher": False, "claude-statusline": True}


@pytest.mark.parametrize("binary", rust_releases.BINARIES, ids=lambda binary: binary.crate)
@pytest.mark.parametrize(("branch", "prerelease"), [("release/2026-12-09", False), ("develop", True)])
def test_publish_verifies_both_attestations_before_creating_the_release(
    repo: pathlib.Path, monkeypatch: pytest.MonkeyPatch, binary: rust_releases.Binary, branch: str, prerelease: bool
) -> None:
    github = _github(monkeypatch, repo)
    github.artifacts = dict.fromkeys(binary.assets, b"binary")
    head = git_repository.git_output(repo, "rev-parse", "HEAD")

    rust_releases.publish(repo, binary, branch=branch, head=head, run_id="7")

    assert [pathlib.Path(argv[3]).name for argv in github.verified] == list(binary.assets)
    for argv in github.verified:
        text = " ".join(argv)
        assert "--signer-workflow ak110/dotfiles/.github/workflows/ci.yaml" in text
        assert f"--source-ref refs/heads/{branch} --source-digest {head}" in text
        assert "--deny-self-hosted-runners" in argv
    [created] = github.created
    oid = git_repository.git_output(repo, "rev-parse", f"HEAD:{binary.source}")
    assert created[3] == (f"{binary.crate}-develop-{oid}" if prerelease else f"{binary.crate}-{oid}")
    assert created[created.index("--target") + 1] == head
    assert "--latest=false" in created and ("--prerelease" in created) is prerelease
    guide = (_ROOT / "docs/development/operations-shell-statusline.md").read_text(encoding="utf-8")
    heading = re.search(r"operations-shell-statusline\.md#([^)]+)\)", created[-1])
    assert heading is not None and f"\n## {heading[1]}\n" in guide


@pytest.mark.parametrize("fault", ["missing", "empty", "mismatch"])
def test_publish_stops_without_a_verified_pair(repo: pathlib.Path, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    github = _github(monkeypatch, repo)
    linux, windows = _STATUSLINE.assets
    github.artifacts = {linux: b"linux", **({} if fault == "missing" else {windows: b"" if fault == "empty" else b"windows"})}
    github.rejected = windows if fault == "mismatch" else ""

    with pytest.raises(RuntimeError, match=re.escape(windows)):
        rust_releases.publish(repo, _STATUSLINE, branch="develop", head="HEAD", run_id="7")
    assert github.created == []


@pytest.mark.parametrize(
    ("branch", "existing", "problem"),
    [
        ("release/2026-12-09", "formal", None),
        ("release/2026-12-09", "incomplete", "配布物が無い"),
        ("develop", "formal", None),
        ("master", "formal", None),
        ("master", "incomplete", "配布物が無い"),
        ("master", None, "マージ前に公開されていない"),
        ("other", None, "対象のブランチではない"),
    ],
)
def test_publish_reuses_the_same_source_and_only_checks_master(
    repo: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    branch: str,
    existing: str | None,
    problem: str | None,
) -> None:
    oid = git_repository.git_output(repo, "rev-parse", f"HEAD:{_LAUNCHER.source}")
    releases = {f"{_LAUNCHER.crate}-{oid}": _release(_LAUNCHER, existing)} if existing else {}
    github = _github(monkeypatch, repo, releases=releases)
    github.artifacts = dict.fromkeys(_LAUNCHER.assets, b"binary")
    monkeypatch.chdir(repo)

    code = rust_releases.main(["publish", "--crate", "atk-launcher", "--branch", branch, "--head", "HEAD", "--run-id", "7"])

    assert code == (0 if problem is None else 1)
    assert (problem or "") in capsys.readouterr().err
    assert github.created == []


def test_interrupted_upload_resumes_the_draft(repo: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github = _github(monkeypatch, repo)
    github.artifacts = dict.fromkeys(_LAUNCHER.assets, b"binary")
    github.fail_upload = True
    with pytest.raises(RuntimeError, match="配布物の送信"):
        rust_releases.publish(repo, _LAUNCHER, branch="develop", head="HEAD", run_id="7")
    [tag] = github.releases
    assert github.releases[tag]["isDraft"]
    github.fail_upload = False
    rust_releases.publish(repo, _LAUNCHER, branch="develop", head="HEAD", run_id="7")
    assert len(github.created) == 1
    assert not rust_releases.release_problems(repo, _LAUNCHER, tag, prerelease=True)


def test_release_workflow_publishes_every_crate_from_the_successful_ci_run() -> None:
    workflow = yaml.load(
        (_ROOT / ".github/workflows/release-rust-binaries.yaml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader
    )
    assert workflow["on"]["workflow_run"] == {
        "workflows": ["CI"],
        "branches": ["master", "develop", "release/**"],
        "types": ["completed"],
    }
    source, release = workflow["jobs"]["source"], workflow["jobs"]["release"]
    assert source["if"].split(" && ") == [
        "github.event.workflow_run.event == 'push'",
        "github.event.workflow_run.conclusion == 'success'",
        "(github.event.workflow_run.head_branch == 'master' || github.event.workflow_run.head_branch == 'develop' || "
        "startsWith(github.event.workflow_run.head_branch, 'release/'))",
        "github.event.workflow_run.head_repository.full_name == github.repository",
    ]
    assert release["strategy"]["matrix"]["release"] == "${{ fromJSON(needs.source.outputs.releases) }}"
    assert release["if"] == "needs.source.outputs.releases != '[]'"
    assert source["permissions"] == {"contents": "read"} and "GH_TOKEN" in source["steps"][-1]["env"]
    assert release["permissions"] == {"actions": "read", "attestations": "read", "contents": "write"}
    for job in (source, release):
        assert job["steps"][0]["with"]["ref"] == "${{ github.event.workflow_run.head_sha }}"
    publish = release["steps"][-1]
    assert publish["env"]["RUN_ID"] == "${{ github.event.workflow_run.id }}"
    assert publish["env"]["HEAD_SHA"] == "${{ github.event.workflow_run.head_sha }}"
