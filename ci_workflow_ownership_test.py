import importlib
import io
import json
import os
import re
import runpy
import subprocess
import sys
import typing
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from _test_helpers import (
    REPO_ROOT,
    _run_git,
    expanded_workflow_steps,
    load_workflow_file,
    workflow_jobs,
    workflow_mapping,
    workflow_step_source,
    workflow_steps,
)
from _test_helpers import (
    _workflow_fixture as _workflow_data_fixture,  # noqa: F401  # pytestがフィクスチャとして収集する。
)

_RUST_TEST_INPUT = "agent-toolkit/agent_toolkit/_common/agents_db_storage.py"
_RELEASE_PULL_REQUEST_CONDITIONS = (
    "github.event_name == 'pull_request'",
    "github.event.pull_request.head.repo.full_name == github.repository",
    "startsWith(github.head_ref, 'release/')",
    "github.base_ref == 'master'",
)


def test_only_the_calls_depend_on_the_ownership(workflow_data: dict[str, object]) -> None:
    entry = workflow_jobs(load_workflow_file("ci.yaml"))
    candidate = "startsWith(github.ref, 'refs/heads/ci-candidate/')"
    conditions = {name: workflow_mapping(job).get("if") for name, job in entry.items() if "uses" in workflow_mapping(job)}
    assert conditions == {
        "common-checks": f"needs.common-ci-owner.outputs.owns == 'true' && !{candidate}",
        "candidate-checks": candidate,
        "compare-base-lint": "needs.common-ci-owner.outputs.lint_base != ''",
    }
    for name in conditions:
        job = workflow_mapping(entry[name])
        # 飛ばした時にこの名前だけが出るよう、式を含めない。必須チェックの`common-checks / result`とも一致しない。
        # pyfltr: allow-comment(判断の理由)
        assert job["name"] == name.replace("candidate-checks", "common-checks")
        assert job.get("needs") == (None if name == "candidate-checks" else "common-ci-owner")
    # 統合候補は必ず全部の検査を動かす。省くと、その結果を`develop`で再利用できない。 pyfltr: allow-comment(判断の理由)
    settings = workflow_mapping(workflow_mapping(entry["candidate-checks"])["with"])
    assert {settings[name] for name in ("rust", "browser", "platform", "candidate")} == {"${{ 'true' }}"}
    assert settings["required"] == "${{ 'false' }}"
    assert workflow_mapping(workflow_mapping(entry["common-checks"])["with"])["candidate"] == "${{ 'false' }}"
    assert set(entry) == {"common-ci-owner", *conditions, "statusline-build", "atk-launcher-build", "plugin-version"}
    for name in ("common-checks.yaml", "python-lint.yaml"):
        text = (REPO_ROOT / ".github/workflows" / name).read_text(encoding="utf-8")
        assert "needs.common-ci-owner" not in text and "outputs.owns" not in text
    owner = workflow_mapping(entry["common-ci-owner"])
    assert owner["permissions"] == {"actions": "read", "contents": "read"}
    outputs = workflow_mapping(owner["outputs"])
    assert outputs["owns"] == "${{ steps.owner.outputs.owns }}"
    assert outputs["lint_base"] == "${{ steps.owner.outputs.lint_base }}"
    judgment = next(step for step in workflow_steps(owner) if step.get("id") == "owner")
    release_expression = str(workflow_mapping(judgment["env"])["RELEASE_PULL_REQUEST"])
    assert release_expression == "${{ " + " && ".join(_RELEASE_PULL_REQUEST_CONDITIONS) + " }}"
    assert str(workflow_steps(owner)[0]["uses"]).startswith("actions/checkout@")

    version = workflow_mapping(entry["plugin-version"])
    assert version["name"] == "plugin-version" and "needs" not in version
    assert version["if"] == (
        "(github.event_name == 'pull_request' && github.base_ref == 'master') || (github.event_name == 'push' && "
        "(github.ref == 'refs/heads/master' || startsWith(github.ref, 'refs/heads/release/')))"
    )
    assert workflow_mapping(workflow_steps(version)[-1]["env"])["BASE_SHA"] == (
        "${{ github.event.pull_request.base.sha || github.ref == 'refs/heads/master' && github.event.before || "
        "'refs/remotes/origin/master' }}"
    )
    assert workflow_data["concurrency"] == {
        "group": (
            "ci-${{ github.event_name }}-"
            "${{ github.ref == 'refs/heads/master' && github.event_name == 'push' && github.sha || github.ref }}"
        ),
        "cancel-in-progress": "true",
    }


def test_handoff_and_audit_branches_do_not_start_the_ci(workflow_data: dict[str, object]) -> None:
    push = workflow_mapping(workflow_mapping(workflow_data["on"])["push"])
    # 後の否定が前の一致を取り消すため、順序も契約である。 pyfltr: allow-comment(外部制約)
    assert push["branches"] == ["**", "!handoff/**", "!audit/**"]


def _run_owner_judgment(
    workflow_data: dict[str, object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, environment: dict[str, str]
) -> dict[str, str]:
    job = workflow_mapping(workflow_jobs(workflow_data)["common-ci-owner"])
    step = next(step for step in workflow_steps(job) if step.get("id") == "owner")
    script_path = tmp_path / "owner.py"
    script_path.write_text(workflow_step_source(step), encoding="utf-8")
    output = tmp_path / "output"
    for key, value in {
        "GITHUB_REPOSITORY": "ak110/dotfiles",
        "GITHUB_API_URL": "https://api.github.com",
        "GH_TOKEN": "test-token",
        "GITHUB_OUTPUT": str(output),
        **environment,
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.syspath_prepend(str(REPO_ROOT / "scripts"))
    runpy.run_path(str(script_path), run_name="__main__")
    return dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())


@pytest.mark.skipif(os.name == "nt", reason="LinuxのCIジョブのbashで検証する")
def test_owner_checkout_does_not_fetch_the_commit_removed_by_a_force_push(
    workflow_data: dict[str, object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    for arguments in (
        ("init", "-q", "-b", "develop"),
        ("config", "user.name", "test"),
        ("config", "user.email", "test@example.invalid"),
        ("config", "uploadpack.allowFilter", "true"),
        ("config", "uploadpack.allowAnySHA1InWant", "true"),
        ("commit", "-q", "--allow-empty", "-m", "base"),
        ("commit", "-q", "--allow-empty", "-m", "removed"),
    ):
        _run_git(origin, *arguments)
    removed = _run_git(origin, "rev-parse", "HEAD")
    _run_git(origin, "reset", "-q", "--hard", "HEAD^")
    base = _run_git(origin, "rev-parse", "HEAD")

    steps = workflow_steps(workflow_mapping(workflow_jobs(workflow_data)["common-ci-owner"]))
    owner = next(index for index, step in enumerate(steps) if step.get("id") == "owner")
    checkout = workflow_mapping(steps[0]["with"])
    clone = tmp_path / "clone"
    _run_git(tmp_path, "clone", "-q", f"--filter={checkout['filter']}", origin.as_uri(), str(clone))
    variables = tmp_path / "variables"
    monkeypatch.setenv("GITHUB_ENV", str(variables))
    after_checkout = max(i for i, step in enumerate(steps) if str(step.get("uses", "")).startswith("actions/checkout@")) + 1
    for step in steps[after_checkout:owner]:
        subprocess.run(["bash", "-c", str(step["run"])], cwd=clone, check=True)
    for line in variables.read_text(encoding="utf-8").splitlines():
        monkeypatch.setenv(*line.split("=", 1))

    monkeypatch.syspath_prepend(str(REPO_ROOT / "scripts"))
    monkeypatch.chdir(clone)
    monkeypatch.setenv("BEFORE_SHA", removed)
    assert importlib.import_module("ci_scope").compare_base("push", base) == base


class _EmptyRunsResponse(io.BytesIO):
    headers: typing.ClassVar[dict[str, str]] = {}


@pytest.mark.parametrize(
    ("event", "branch", "release_pr", "expected_owns"),
    [
        ("push", "develop", False, True),
        ("push", "release/2026-12-05-08", False, True),
        ("push", "feature", False, True),
        ("pull_request", "release/2026-12-05-08", True, False),
        ("pull_request", "feature", False, True),
    ],
)
def test_common_ci_owner_assigns_release_pr_to_release_push(
    workflow_data: dict[str, object],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    event: str,
    branch: str,
    *,
    release_pr: bool,
    expected_owns: bool,
) -> None:
    def urlopen(request: urllib.request.Request, **_kwargs: object) -> io.BytesIO:
        if (event, branch) != ("push", "develop"):
            raise AssertionError(f"master・develop以外のプッシュとPRはAPIを照会しない: {request.full_url}")
        assert "head_sha=" + "a" * 40 in request.full_url
        return _EmptyRunsResponse(b'{"total_count": 0, "workflow_runs": []}')

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    values = _run_owner_judgment(
        workflow_data,
        tmp_path,
        monkeypatch,
        {
            "GITHUB_EVENT_NAME": event,
            "GITHUB_REF": f"refs/heads/{branch}",
            "GITHUB_SHA": "a" * 40,
            "RELEASE_PULL_REQUEST": str(release_pr).lower(),
        },
    )
    assert values["owns"] == str(expected_owns).lower()
    assert values["lint_base"] == ""
    if not expected_owns:
        assert "リリースブランチ" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("changed_path", "event", "branch", "mode", "expected"),
    [
        ("docs/development/note.md", "push", "feature", "normal", (False, False)),
        ("agent-toolkit/skills/process-wi/references/lane.md", "push", "feature", "normal", (False, False)),
        ("rust/claude-statusline/src/main.rs", "push", "feature", "normal", (True, False)),
        ("rust/claude-statusline/fixtures/input.json", "push", "feature", "normal", (True, False)),
        ("agent-toolkit/agent_toolkit/_atk/serve/static/wi.js", "push", "feature", "normal", (False, True)),
        ("conftest.py", "push", "feature", "normal", (False, True)),
        ("agent-toolkit/agent_toolkit/_testing/serve_support.py", "push", "feature", "normal", (False, True)),
        ("pyproject.toml", "push", "feature", "normal", (True, True)),
        (".github/workflows/ci.yaml", "push", "feature", "normal", (True, True)),
        ("mise.toml", "push", "feature", "normal", (True, True)),
        ("future/input.bin", "push", "feature", "normal", (True, True)),
        ("docs/development/note.md", "push", "feature", "missing-history", (True, True)),
        ("docs/development/note.md", "push", "feature", "first", (True, True)),
        ("docs/development/note.md", "push", "feature", "force-push", (False, False)),
        ("docs/development/note.md", "push", "feature", "diverged", (False, False)),
        ("docs/development/note.md", "push", "develop", "normal", (True, True)),
        ("docs/development/note.md", "push", "master", "normal", (True, True)),
        ("docs/development/note.md", "push", "release/2026-12-05-08", "normal", (True, True)),
        ("docs/development/note.md", "push", "ci-candidate/0123456789ab", "normal", (True, True)),
        ("docs/development/note.md", "push", "ci-candidate/0123456789ab", "branch-history", (True, True)),
        ("docs/development/note.md", "push", "ci-candidate/0123456789ab", "diverged", (True, True)),
        ("docs/development/note.md", "push", "ci-lane/0123456789ab", "branch-history", (True, False)),
        ("docs/development/note.md", "push", "ci-lane/0123456789ab", "first", (False, False)),
        ("future/input.bin", "push", "ci-lane/0123456789ab", "first", (False, False)),
        ("agent-toolkit/agent_toolkit/_atk/wi.py", "push", "ci-lane/0123456789ab", "first", (False, False)),
        ("agent-toolkit/agent_toolkit/_atk/auth_store.py", "push", "ci-lane/0123456789ab", "first", (False, True)),
        ("agent-toolkit/agent_toolkit/_atk/serve/app.py", "push", "ci-lane/0123456789ab", "first", (False, True)),
        ("agent-toolkit/agent_toolkit/_atk/serve/static/wi.js", "push", "ci-lane/0123456789ab", "first", (False, True)),
        ("agent-toolkit/agent_toolkit/_testing/serve_support.py", "push", "ci-lane/0123456789ab", "first", (False, True)),
        ("pytools/dirsize_browser_test.py", "push", "ci-lane/0123456789ab", "first", (False, True)),
        ("docs/development/note.md", "push", "ci-lane/0123456789ab", "missing-history", (True, True)),
        ("mise.toml", "push", "ci-lane/0123456789ab", "first", (True, True)),
        (_RUST_TEST_INPUT, "push", "ci-lane/0123456789ab", "first", (True, False)),
        (_RUST_TEST_INPUT, "push", "feature", "normal", (True, True)),
        ("docs/development/note.md", "pull_request", "feature", "pr-base", (False, False)),
        ("docs/development/note.md", "pull_request", "feature", "missing-pr-base", (True, True)),
        ("docs/development/note.md", "push", "feature", "branch-history", (True, False)),
        ("docs/development/note.md", "push", "feature", "rename", (True, False)),
        ("docs/a\ninjected=true.md", "push", "feature", "normal", (False, False)),
        ("README.md", "push", "feature", "empty", (True, True)),
    ],
)
def test_ci_scope_runs_real_workflow_selection(
    workflow_data: dict[str, object],
    tmp_path: Path,
    changed_path: str,
    event: str,
    branch: str,
    mode: str,
    expected: tuple[bool, bool],
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    _run_git(repository, "init", "--initial-branch=develop")
    _run_git(repository, "config", "user.email", "ci@example.com")
    _run_git(repository, "config", "user.name", "CI")
    (repository / "README.md").write_text("base\n", encoding="utf-8")
    if mode == "rename":
        (repository / "rust").mkdir()
        (repository / "rust/input.rs").write_text("input\n", encoding="utf-8")
    _run_git(repository, "add", ".")
    _run_git(repository, "commit", "-m", "base")
    base = _run_git(repository, "rev-parse", "HEAD")
    if branch != "develop":
        _run_git(repository, "switch", "-c", branch)
    before = base
    if mode == "diverged":
        _run_git(repository, "switch", "-c", "old-tip")
        (repository / "old.txt").write_text("old\n", encoding="utf-8")
        _run_git(repository, "add", ".")
        _run_git(repository, "commit", "-m", "old tip")
        before = _run_git(repository, "rev-parse", "HEAD")
        _run_git(repository, "switch", branch)
    if mode == "branch-history":
        (repository / "rust").mkdir()
        (repository / "rust/input.rs").write_text("input\n", encoding="utf-8")
        _run_git(repository, "add", ".")
        _run_git(repository, "commit", "-m", "earlier Rust change")
        before = _run_git(repository, "rev-parse", "HEAD")
    if mode != "empty":
        target = repository / changed_path
        target.parent.mkdir(parents=True, exist_ok=True)
        if mode == "rename":
            _run_git(repository, "mv", "rust/input.rs", changed_path)
        else:
            target.write_text("change\n", encoding="utf-8")
        _run_git(repository, "add", ".")
        _run_git(repository, "commit", "-m", "change")
    head = _run_git(repository, "rev-parse", "HEAD")
    if mode != "missing-history":
        _run_git(repository, "update-ref", "refs/remotes/origin/develop", head if mode == "pr-base" else base)
    owner = workflow_mapping(workflow_jobs(workflow_data)["common-ci-owner"])
    step = next(step for step in expanded_workflow_steps(owner) if step.get("id") == "scope")
    assert workflow_mapping(step["env"])["PR_BASE_SHA"] == "${{ github.event.pull_request.base.sha }}"
    script = workflow_step_source(step)
    script_path = tmp_path / "scope.py"
    script_path.write_text(script, encoding="utf-8")
    output = tmp_path / "output"
    environment: dict[str, str] = {
        key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "PATHEXT") if key in os.environ
    }
    environment.update(
        {
            "HOME": str(tmp_path / "home"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "EVENT_NAME": event,
            "REF_NAME": f"refs/heads/{branch}",
            "CURRENT_SHA": head,
            "PR_BASE_SHA": "" if mode == "missing-pr-base" else base,
            "BEFORE_SHA": {"first": "0" * 40, "force-push": "1" * 40}.get(mode, before),
            "GITHUB_OUTPUT": str(output),
        }
    )
    result = subprocess.run(
        [sys.executable, str(script_path)],
        cwd=repository,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    values = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert set(values) == {"rust", "browser", "scope_reason", "compare_base"}
    candidate = branch.startswith(("ci-candidate/", "ci-lane/"))
    uses_before = mode in {"branch-history", "diverged"} and not candidate
    expected_base = (
        ""
        if candidate and mode == "missing-history"
        else environment["PR_BASE_SHA"]
        if event == "pull_request"
        else before
        if uses_before
        else base
    )
    assert values["compare_base"] == expected_base
    assert values["rust"] in {"true", "false"} and values["browser"] in {"true", "false"}
    assert (values["rust"] == "true", values["browser"] == "true") == expected
    assert values["scope_reason"] and values["scope_reason"] in result.stdout
    print(
        json.dumps(
            {"path": changed_path, "mode": mode, "selection": values, "previous_owned_run": [True, True]}, ensure_ascii=True
        )
    )


def test_ci_scope_knows_every_file_rust_reads_outside_its_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(REPO_ROOT / "scripts"))
    included = {
        os.path.relpath((source.parent / name).resolve(), REPO_ROOT).replace(os.sep, "/")
        for source in (REPO_ROOT / "rust").glob("*/[st]*/**/*.rs")
        for name in re.findall(r'include_(?:str|bytes)!\(\s*"([^"]+)"', source.read_text(encoding="utf-8"))
    }
    assert _RUST_TEST_INPUT in included
    assert {name for name in included if not name.startswith("rust/")} == importlib.import_module("ci_scope").RUST_TEST_INPUTS


def test_launcher_build_attests_and_uploads_the_same_file(workflow_data: dict[str, object]) -> None:
    launcher = workflow_mapping(workflow_jobs(workflow_data)["atk-launcher-build"])
    assert launcher["if"] == "needs.common-ci-owner.outputs.launcher_release == 'true'"
    matrix = workflow_mapping(workflow_mapping(launcher["strategy"])["matrix"])
    assert matrix["include"] == [
        {"os": "ubuntu-latest", "target": "x86_64-unknown-linux-musl", "binary": "atk-launcher"},
        {"os": "windows-latest", "target": "x86_64-pc-windows-msvc", "binary": "atk-launcher.exe"},
    ]
    assert workflow_mapping(launcher["env"])["ASSET"] == (
        "atk-launcher-${{ matrix.target }}${{ matrix.os == 'windows-latest' && '.exe' || '' }}"
    )
    upload = next(step for step in workflow_steps(launcher) if "upload-artifact@" in str(step.get("uses", "")))
    assert "if" not in upload
    attestation = next(step for step in workflow_steps(launcher) if step.get("uses") == "./.github/actions/attest-release-file")
    assert "if" not in attestation
    assert workflow_mapping(attestation["with"])["subject-path"] == "${{ env.ASSET }}"
    assert workflow_mapping(upload["with"])["name"] == "atk-launcher-release-${{ env.ASSET }}"
    assert workflow_mapping(upload["with"])["path"] == "${{ env.ASSET }}"
