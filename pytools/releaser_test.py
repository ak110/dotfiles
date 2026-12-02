import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import yaml
from agent_toolkit._git import stale_lock
from agent_toolkit._testing import git_repository

from pytools import releaser
from pytools._internal.common import ProcessReclaimError
from pytools.releaser import (
    _build_parser,
    _check_runs_success,
    _dispatch_release_workflow,
    _ensure_clean_working_tree,
    _list_runs_for_commit,
    _ReleaserError,
    _ReleaseTarget,
    _run_release_flow,
    _sync_local_repo,
    _validate_release_workflow_dict,
    _wait_for_ci,
    _watch_run,
    main,
)

_REPO = "github.com/octo/project"
_SHA = "a" * 40
_TARGET = _ReleaseTarget("github.com", "octo/project", "master", _SHA)


@pytest.mark.parametrize("collision", ["none", "tag", "branch"])
def test_default_branch_ignores_other_ref_namespaces(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, collision: str) -> None:
    repo = git_repository.init_repository(tmp_path / "repo", initial_branch="develop", commit_message="base")
    git_repository.run_git(repo, "remote", "add", "origin", str(repo))
    git_repository.run_git(repo, "fetch", "origin")
    git_repository.run_git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/develop")
    if collision == "tag":
        git_repository.run_git(repo, "tag", "origin/develop")
    if collision == "branch":
        git_repository.run_git(repo, "branch", "origin/develop")
    original = subprocess.run

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return original(command, cwd=repo, check=kwargs.pop("check", False), **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    assert releaser._get_default_branch() == "develop"  # noqa: SLF001  # pylint: disable=protected-access


class TestValidateReleaseWorkflow:
    @staticmethod
    def _build_valid_data() -> dict:
        return {
            "on": {
                "workflow_dispatch": {
                    "inputs": {
                        "expected_sha": {"type": "string", "required": True},
                        "bump": {
                            "options": ["PATCH", "MINOR", "MAJOR"],
                        },
                    },
                },
            },
        }

    def test_valid(self) -> None:
        _validate_release_workflow_dict(self._build_valid_data())

    def test_yaml_on_becomes_true_key(self) -> None:
        text = (
            "on:\n"
            "  workflow_dispatch:\n"
            "    inputs:\n"
            "      expected_sha:\n"
            "        type: string\n"
            "        required: true\n"
            "      bump:\n"
            "        options:\n"
            "          - PATCH\n"
            "          - MINOR\n"
            "          - MAJOR\n"
        )
        data = yaml.safe_load(text)
        _validate_release_workflow_dict(data)

    def test_top_level_not_dict(self) -> None:
        with pytest.raises(_ReleaserError, match="マップ"):
            _validate_release_workflow_dict(None)

    def test_missing_workflow_dispatch(self) -> None:
        data = {"on": {"push": {"branches": ["master"]}}}
        with pytest.raises(_ReleaserError, match="workflow_dispatch"):
            _validate_release_workflow_dict(data)

    def test_missing_bump(self) -> None:
        data: dict[str, Any] = {"on": {"workflow_dispatch": {"inputs": {"other": {}}}}}
        with pytest.raises(_ReleaserError, match="bump"):
            _validate_release_workflow_dict(data)

    def test_missing_required_option(self) -> None:
        data = self._build_valid_data()
        data["on"]["workflow_dispatch"]["inputs"]["bump"]["options"] = ["PATCH", "MINOR"]
        with pytest.raises(_ReleaserError, match="MAJOR"):
            _validate_release_workflow_dict(data)

    def test_old_receiver_is_not_dispatched(self) -> None:
        data = self._build_valid_data()
        del data["on"]["workflow_dispatch"]["inputs"]["expected_sha"]
        with pytest.raises(_ReleaserError, match="expected_sha"):
            _validate_release_workflow_dict(data)

    def test_options_not_list(self) -> None:
        data = self._build_valid_data()
        data["on"]["workflow_dispatch"]["inputs"]["bump"]["options"] = "PATCH"
        with pytest.raises(_ReleaserError, match="options"):
            _validate_release_workflow_dict(data)


class TestParser:
    def test_bump_lowercase_accepted(self) -> None:
        args = _build_parser().parse_args(["patch"])
        assert args.bump == "patch"

    def test_bump_optional(self) -> None:
        args = _build_parser().parse_args([])
        assert args.bump is None

    def test_bump_invalid_rejected(self) -> None:
        with pytest.raises(SystemExit):
            _build_parser().parse_args(["unknown"])


def _released(tag: str, **fields: object) -> dict[str, object]:
    return {
        "tag_name": tag,
        "draft": False,
        "prerelease": False,
        "published_at": "2026-11-29T00:00:00Z",
        "assets": [],
        **fields,
    }


_PYPI_FILES = {
    "urls": [
        {"packagetype": "bdist_wheel", "yanked": False, "size": 100, "url": "https://files.pythonhosted.org/pkg.whl"},
        {"packagetype": "sdist", "yanked": False, "size": 100, "url": "https://files.pythonhosted.org/pkg.tar.gz"},
    ],
}
_DIGEST = "sha256:" + "a" * 64


def _mock_publications(monkeypatch, repository, responses, *, tag_source=None, before_response=None):
    original = httpx.Client
    requests = []

    def respond(request):
        assert request.method in {"GET", "HEAD"}
        url = str(request.url).split("?", 1)[0]
        requests.append((request.method, url))
        if before_response is not None:
            before_response(url)
        response = responses[url]
        if url.startswith("https://ghcr.io/v2/"):
            assert request.headers["Authorization"] == "Bearer anonymous-read"
        return response

    def make_client(**kwargs):
        return original(transport=httpx.MockTransport(respond), **kwargs)

    local = Path.cwd()
    source = local if tag_source is None else tag_source
    git_repository.run_git(local, "config", f"url.{source.as_uri()}.insteadOf", f"https://github.com/ak110/{repository}.git")
    monkeypatch.setattr(releaser, "_publication_repository", lambda: f"ak110/{repository}")
    monkeypatch.setattr(httpx, "Client", make_client)
    monkeypatch.setattr(releaser, "_run_release_flow", lambda _bump: pytest.fail("一覧からReleaseを起動した"))
    return requests


class TestMainSmoke:
    @pytest.mark.parametrize(
        ("repository", "base", "partial", "missing"),
        [
            ("pytilpack", "v1.54.4", "v1.54.5", {"release", "pypi"}),
            ("pytilpack", "v1.54.4", "v1.54.5", {"pypi"}),
            ("pytilpack", "v1.54.4", "v1.54.5", {"release"}),
            ("pyfltr", "v3.34.3", "v3.36.1", {"release", "pypi", "image"}),
            ("pyfltr", "v3.34.3", "v3.36.1", {"image"}),
        ],
        ids=["pytilpack-tag", "pypi-missing", "release-missing", "pyfltr-tag", "image-missing"],
    )
    def test_unreleased_keeps_changes_in_partial_version(
        self,
        tmp_path,
        monkeypatch,
        capsys,
        repository,
        base,
        partial,
        missing,
    ) -> None:
        _setup_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        _make_commit(tmp_path, "shipped")
        git_repository.run_git(tmp_path, "tag", base)
        _make_commit(tmp_path, "not yet distributed")
        git_repository.run_git(tmp_path, "tag", partial)
        _make_commit(tmp_path, "new change")
        git_repository.run_git(tmp_path, "tag", "v99.0.0-rc.1")
        before = git_repository.run_git(tmp_path, "show-ref")
        responses = {}
        for tag in (partial, base):
            released = tag == base or "release" not in missing
            pypi = tag == base or "pypi" not in missing
            image = tag == base or "image" not in missing
            release_url = f"https://api.github.com/repos/ak110/{repository}/releases/tags/{tag}"
            responses[release_url] = httpx.Response(200, json=_released(tag)) if released else httpx.Response(404)
            pypi_url = f"https://pypi.org/pypi/{repository}/{tag[1:]}/json"
            responses[pypi_url] = httpx.Response(200, json=_PYPI_FILES) if pypi else httpx.Response(404)
            if repository == "pyfltr":
                responses["https://ghcr.io/token"] = httpx.Response(200, json={"token": "anonymous-read"})
                image_url = f"https://ghcr.io/v2/ak110/pyfltr/manifests/{tag}"
                responses[image_url] = (
                    httpx.Response(200, headers={"Docker-Content-Digest": _DIGEST}) if image else httpx.Response(404)
                )
        requests = _mock_publications(monkeypatch, repository, responses)
        with patch.object(sys, "argv", ["releaser"]), pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0
        output = capsys.readouterr().out
        assert f"部分公開 {partial}:" in output
        assert f"公開済み版: {base}" in output
        assert "not yet distributed" in output and "new change" in output and "shipped" not in output
        assert git_repository.run_git(tmp_path, "show-ref").stdout == before.stdout
        if repository == "pyfltr":
            assert [url.rsplit("/", 1)[-1] for method, url in requests if method == "HEAD"] == [partial, base]

    @pytest.mark.parametrize(
        ("repository", "artifact"),
        [("lc", "lc-v2.0.0.zip"), ("gv", "gv-v2.0.0.zip"), ("glatasks", "配備イメージのdigest")],
    )
    @pytest.mark.parametrize("published", [False, True])
    def test_unreleased_uses_repository_artifacts(
        self,
        tmp_path,
        monkeypatch,
        capsys,
        repository,
        artifact,
        published,
    ) -> None:
        _setup_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        _make_commit(tmp_path, "tagged change")
        git_repository.run_git(tmp_path, "tag", "v2.0.0")
        commit = git_repository.run_git(tmp_path, "rev-parse", "HEAD").stdout.strip()
        data = _released("v2.0.0", zipball_url="https://example.org/generated.zip")
        if published and repository == "glatasks":
            data["body"] = (
                "**最後に成功した配備の検証:** `gh attestation verify "
                f"oci://ghcr.io/ak110/glatasks@{_DIGEST} --repo ak110/GLATasks "
                f"--signer-workflow ak110/GLATasks/.github/workflows/deploy.yaml --source-digest {commit}` "
                "<!-- glatasks-deployed-image -->"
            )
        elif published:
            data["assets"] = [{"name": artifact, "state": "uploaded", "size": 42}]
        _mock_publications(
            monkeypatch,
            repository,
            {f"https://api.github.com/repos/ak110/{repository}/releases/tags/v2.0.0": httpx.Response(200, json=data)},
        )
        with patch.object(sys, "argv", ["releaser"]), pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0
        output = capsys.readouterr().out
        if published:
            assert "公開済み版: v2.0.0" in output and "未リリースコミット無し" in output
            assert "部分公開" not in output
        else:
            assert f"部分公開 v2.0.0: 不足 {artifact}" in output
            assert "tagged change" in output

    @pytest.mark.parametrize("state", ["draft", "prerelease", "yanked", "wheel-missing"])
    def test_tag_is_not_a_stable_release_without_all_artifacts(self, tmp_path, monkeypatch, capsys, state) -> None:
        _setup_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        _make_commit(tmp_path, "tagged change")
        tag = "v1.54.5"
        git_repository.run_git(tmp_path, "tag", tag)
        files = _PYPI_FILES["urls"]
        if state == "yanked":
            files = [{**file, "yanked": True} for file in files]
        elif state == "wheel-missing":
            files = [file for file in files if file["packagetype"] != "bdist_wheel"]
        _mock_publications(
            monkeypatch,
            "pytilpack",
            {
                f"https://api.github.com/repos/ak110/pytilpack/releases/tags/{tag}": httpx.Response(
                    200,
                    json=_released(tag, draft=state == "draft", prerelease=state == "prerelease"),
                ),
                f"https://pypi.org/pypi/pytilpack/{tag[1:]}/json": httpx.Response(200, json={"urls": files}),
            },
        )
        with patch.object(sys, "argv", ["releaser"]), pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0
        value = capsys.readouterr().out
        missing = "GitHub Release" if state in {"draft", "prerelease"} else "PyPI"
        assert f"部分公開 {tag}: 不足 {missing}" in value
        assert "初回公開" not in value and "tagged change" in value

    @pytest.mark.parametrize("unavailable", [False, True])
    def test_no_tags_distinguishes_first_release_from_unconfirmed(
        self,
        tmp_path,
        monkeypatch,
        capsys,
        caplog,
        unavailable,
    ) -> None:
        _setup_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        _make_commit(tmp_path, "init")
        _mock_publications(
            monkeypatch,
            "pytilpack",
            {
                "https://api.github.com/repos/ak110/pytilpack/releases": httpx.Response(200, json=[]),
                "https://pypi.org/pypi/pytilpack/json": httpx.Response(502 if unavailable else 404),
            },
        )
        with patch.object(sys, "argv", ["releaser"]), pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == int(unavailable)
        captured = capsys.readouterr()
        if unavailable:
            assert "要否は未判定" in caplog.text
            assert "初回公開" not in captured.out and "未リリースコミット無し" not in captured.out
        else:
            assert "初回公開" in captured.out and "init" in captured.out

    def test_incomplete_lookup_does_not_omit_tagged_changes(self, tmp_path, monkeypatch, capsys, caplog) -> None:
        _setup_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        _make_commit(tmp_path, "tagged change")
        git_repository.run_git(tmp_path, "tag", "v1.54.5")
        _mock_publications(
            monkeypatch,
            "pytilpack",
            {
                "https://api.github.com/repos/ak110/pytilpack/releases/tags/v1.54.5": httpx.Response(
                    200, json=_released("v1.54.5")
                ),
                "https://pypi.org/pypi/pytilpack/1.54.5/json": httpx.Response(503),
            },
        )
        with patch.object(sys, "argv", ["releaser"]), pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 1
        captured = capsys.readouterr()
        assert "確認済み GitHub Release" in captured.out and "未確認 PyPI（HTTP 503）" in captured.out
        assert "要否は未判定" in caplog.text
        assert "公開済み版:" not in captured.out and "未リリースコミット (" not in captured.out

    @pytest.mark.parametrize("tag_state", ["remote-only", "synced", "unreachable"])
    def test_unreleased_uses_reachable_remote_tag(self, tmp_path, monkeypatch, capsys, tag_state) -> None:
        local = tmp_path / "local"
        remote = tmp_path / "remote"
        _setup_git_repo(local)
        _make_commit(local, "first distributed")
        git_repository.run_git(local, "tag", "v1.0.0")
        _make_commit(local, "second distributed")
        git_repository.run_git(tmp_path, "clone", "--no-local", str(local), str(remote))
        if tag_state == "synced":
            git_repository.run_git(local, "tag", "v1.1.0")
        git_repository.run_git(remote, "config", "user.name", "test")
        git_repository.run_git(remote, "config", "user.email", "test@example.com")
        git_repository.run_git(remote, "config", "commit.gpgsign", "false")
        git_repository.run_git(remote, "tag", "-am", "published release", "v1.1.0")
        if tag_state == "unreachable":
            _make_commit(remote, "release outside target history")
            git_repository.run_git(remote, "tag", "v1.2.0")
        refs = git_repository.run_git(local, "show-ref", "--tags").stdout
        monkeypatch.chdir(local)
        requests = _mock_publications(
            monkeypatch,
            "pytilpack",
            {
                "https://api.github.com/repos/ak110/pytilpack/releases/tags/v1.1.0": httpx.Response(
                    200, json=_released("v1.1.0")
                ),
                "https://pypi.org/pypi/pytilpack/1.1.0/json": httpx.Response(200, json=_PYPI_FILES),
            },
            tag_source=remote,
        )
        with patch.object(sys, "argv", ["releaser"]), pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0
        output = capsys.readouterr().out
        assert "公開済み版: v1.1.0" in output and "未リリースコミット無し" in output
        assert "second distributed" not in output
        assert git_repository.run_git(local, "show-ref", "--tags").stdout == refs
        assert len(requests) == 2

    def test_unavailable_tag_source_is_not_a_confirmed_base(self, tmp_path, monkeypatch, capsys, caplog) -> None:
        _setup_git_repo(tmp_path)
        _make_commit(tmp_path, "init")
        git_repository.run_git(tmp_path, "tag", "v1.0.0")
        monkeypatch.chdir(tmp_path)
        requests = _mock_publications(monkeypatch, "pytilpack", {}, tag_source=tmp_path / "missing")
        with patch.object(sys, "argv", ["releaser"]), pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 1 and not requests
        assert "履歴を確認できません" in caplog.text
        output = capsys.readouterr().out
        assert "公開済み版:" not in output and "未リリースコミット (" not in output

    @pytest.mark.parametrize("movement", ["unchanged", "fast-forward", "checkout"])
    def test_unreleased_refuses_head_movement_during_publication_lookup(
        self, tmp_path, monkeypatch, capsys, caplog, movement
    ) -> None:
        _setup_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        _make_commit(tmp_path, "first distributed")
        git_repository.run_git(tmp_path, "tag", "v1.0.0")
        _make_commit(tmp_path, "second distributed")
        git_repository.run_git(tmp_path, "tag", "v1.1.0")
        if movement == "fast-forward":
            git_repository.run_git(tmp_path, "checkout", "--detach", "v1.0.0")
        refs = git_repository.run_git(tmp_path, "show-ref", "--tags").stdout

        def change_head(url: str) -> None:
            if "/releases/tags/" not in url:
                return
            if movement == "fast-forward":
                git_repository.run_git(tmp_path, "merge", "--ff-only", "v1.1.0")
            elif movement == "checkout":
                git_repository.run_git(tmp_path, "checkout", "--detach", "v1.0.0")

        _mock_publications(
            monkeypatch,
            "pytilpack",
            {
                f"https://api.github.com/repos/ak110/pytilpack/releases/tags/{tag}": httpx.Response(200, json=_released(tag))
                for tag in ("v1.0.0", "v1.1.0")
            }
            | {
                f"https://pypi.org/pypi/pytilpack/{tag[1:]}/json": httpx.Response(200, json=_PYPI_FILES)
                for tag in ("v1.0.0", "v1.1.0")
            },
            before_response=change_head,
        )
        with patch.object(sys, "argv", ["releaser"]), pytest.raises(SystemExit) as exc_info:
            main()
        output = capsys.readouterr().out
        if movement == "unchanged":
            assert exc_info.value.code == 0
            assert "公開済み版: v1.1.0" in output and "未リリースコミット無し" in output
        else:
            assert exc_info.value.code == 1
            assert "照会中にHEADが移動しました" in caplog.text and "要否は未判定" in caplog.text
            assert "公開済み版:" not in output and "未リリースコミット (" not in output
        assert git_repository.run_git(tmp_path, "show-ref", "--tags").stdout == refs

    def test_expected_error_has_no_traceback(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(sys, "argv", ["releaser", "patch"])
        with (
            patch("pytools.releaser._run_release_flow", side_effect=_ReleaserError("API取得失敗")),
            pytest.raises(SystemExit) as exc_info,
        ):
            main()
        assert exc_info.value.code == 1
        captured = capsys.readouterr()
        assert "Traceback" not in captured.out
        assert "Traceback" not in captured.err


@pytest.fixture
def _mock_gh_read_entry(monkeypatch):
    monkeypatch.setattr(releaser, "run_with_timeout", lambda *args, **kwargs: subprocess.run(*args, **kwargs))


@pytest.mark.usefixtures("_mock_gh_read_entry")
class TestGhReadPolicy:
    """GitHub読取コマンドの再試行契約を検証する。"""

    @pytest.mark.parametrize(
        "stderr",
        [
            "HTTP 500",
            "gh: HTTP 520",
            "HTTP 529",
            "Connection timed out",
            "Connection reset by peer",
            "connection refused",
            "Could not resolve host",
            "unexpected disconnect",
            "early EOF",
            'Get "https://api.github.com/repos/example/project/releases": EOF',
            "TLS handshake timeout",
        ],
    )
    def test_transient_commit_list_failure_recovers(self, stderr: str) -> None:
        sleeps: list[float] = []
        results = [
            _completed_process(returncode=1, stderr=stderr),
            _completed_process(stdout='[{"databaseId": 2}]'),
        ]
        with (
            patch("pytools.releaser.subprocess.run", side_effect=results) as run,
            patch("time.sleep", sleeps.append),
            patch("random.uniform", _upper_bound),
        ):
            runs = _list_runs_for_commit(
                _REPO,
                _SHA,
                attempts=2,
                timeout=7,
            )
        assert runs == [{"databaseId": 2}]
        assert sleeps == [1.5]
        assert run.call_count == 2
        assert run.call_args_list[0].kwargs["timeout"] == 7

    def test_timeout_for_commit_list_recovers(self) -> None:
        sleeps: list[float] = []
        results = [
            subprocess.TimeoutExpired(["gh", "run", "list"], 4, stderr=b"HTTP 502"),
            _completed_process(stdout='[{"databaseId": 3}]'),
        ]
        with (
            patch("pytools.releaser.subprocess.run", side_effect=results),
            patch("time.sleep", sleeps.append),
            patch("random.uniform", _upper_bound),
        ):
            runs = _list_runs_for_commit(
                _REPO,
                _SHA,
                attempts=2,
                timeout=4,
            )
        assert runs == [{"databaseId": 3}]
        assert sleeps == [1.5]

    @pytest.mark.parametrize("stderr", ["HTTP 404: Not Found", "HTTP 403: EOF", "Authentication failed: EOF"])
    def test_permanent_failure_is_not_retried(self, stderr: str) -> None:
        with (
            patch(
                "pytools.releaser.subprocess.run",
                return_value=_completed_process(returncode=1, stderr=stderr),
            ) as run,
            pytest.raises(_ReleaserError, match=stderr),
        ):
            _list_runs_for_commit(_REPO, _SHA, attempts=3)
        assert run.call_count == 1

    def test_retry_exhaustion_preserves_last_stderr(self) -> None:
        sleeps: list[float] = []
        results = [
            _completed_process(returncode=1, stderr="HTTP 500: first"),
            _completed_process(returncode=1, stderr="HTTP 502: second"),
            _completed_process(returncode=1, stderr="HTTP 503: last"),
        ]
        with (
            patch("pytools.releaser.subprocess.run", side_effect=results),
            pytest.raises(_ReleaserError, match="HTTP 503: last"),
            patch("time.sleep", sleeps.append),
            patch("random.uniform", _upper_bound),
        ):
            _list_runs_for_commit(_REPO, _SHA)
        assert sleeps == [1.5, 3.0]

    def test_invalid_json_is_not_retried_and_preserves_stderr(self) -> None:
        with (
            patch(
                "pytools.releaser.subprocess.run",
                return_value=_completed_process(stdout="not-json", stderr="response parse context"),
            ) as run,
            pytest.raises(_ReleaserError, match="response parse context"),
        ):
            _list_runs_for_commit(_REPO, _SHA, attempts=3)
        assert run.call_count == 1


class TestCheckRunsSuccess:
    """CI失敗時の次操作を検証する。"""

    def test_failure_guides_job_logs_with_escape_sequences(self) -> None:
        expected_command = "gh api repos/<owner>/<repo>/actions/jobs/<job ID>/logs --allow-escape-sequences"
        with pytest.raises(_ReleaserError) as exc_info:
            _check_runs_success(
                [
                    {
                        "databaseId": 1,
                        "workflowName": "CI",
                        "conclusion": "failure",
                    }
                ]
            )
        assert expected_command in str(exc_info.value)


@pytest.mark.usefixtures("_mock_gh_read_entry")
class TestWatchRun:
    """watch失敗後のrun状態判定を検証する。"""

    @pytest.mark.parametrize("conclusion", ["success", "skipped", "neutral"])
    def test_transient_view_failure_recovers_completed_success(self, conclusion: str) -> None:
        sleeps: list[float] = []
        results = [
            _completed_process(returncode=1),
            _completed_process(returncode=1, stderr="HTTP 500"),
            _completed_process(stdout=f'{{"status": "completed", "conclusion": "{conclusion}"}}'),
        ]
        with (
            patch("pytools.releaser.subprocess.run", side_effect=results) as run,
            patch("time.sleep", sleeps.append),
            patch("random.uniform", _upper_bound),
        ):
            _watch_run(
                _REPO,
                42,
                attempts=2,
                timeout=6,
                sleep=sleeps.append,
                random_uniform=_upper_bound,
            )
        assert run.call_count == 3
        assert sleeps == [1.5]
        assert run.call_args_list[1].kwargs["timeout"] == 6

    def test_view_not_found_right_after_dispatch_recovers(self) -> None:
        sleeps: list[float] = []
        results = [
            _completed_process(returncode=1),
            _completed_process(returncode=1, stderr="failed to get run: HTTP 404: Not Found"),
            _completed_process(stdout='{"status": "completed", "conclusion": "success"}'),
        ]
        with (
            patch("pytools.releaser.subprocess.run", side_effect=results) as run,
            patch("time.sleep", sleeps.append),
            patch("random.uniform", _upper_bound),
        ):
            _watch_run(_REPO, 42, attempts=2, sleep=sleeps.append, random_uniform=_upper_bound)
        assert run.call_count == 3
        assert sleeps == [1.5]

    def test_completed_failure_guides_job_logs_with_escape_sequences(self) -> None:
        expected_command = "gh api repos/<owner>/<repo>/actions/jobs/<job ID>/logs --allow-escape-sequences"
        results = [
            _completed_process(returncode=1),
            _completed_process(stdout='{"status": "completed", "conclusion": "failure"}'),
        ]
        with (
            patch("pytools.releaser.subprocess.run", side_effect=results),
            pytest.raises(_ReleaserError, match="conclusion=failure") as exc_info,
        ):
            _watch_run(_REPO, 42)
        assert expected_command in str(exc_info.value)

    def test_incomplete_run_restarts_watch(self) -> None:
        sleeps: list[float] = []
        results = [
            _completed_process(returncode=1),
            _completed_process(stdout='{"status": "in_progress", "conclusion": null}'),
            _completed_process(),
        ]
        with patch("pytools.releaser.subprocess.run", side_effect=results) as run:
            _watch_run(_REPO, 42, sleep=sleeps.append, random_uniform=_upper_bound)
        watch_calls = [call for call in run.call_args_list if call.args[0][2] == "watch"]
        assert len(watch_calls) == 2
        assert [call.args[0] for call in watch_calls] == [
            ["gh", "run", "watch", "42", f"--repo={_REPO}", "--compact", "--exit-status"],
            ["gh", "run", "watch", "42", f"--repo={_REPO}", "--compact", "--exit-status"],
        ]
        assert sleeps == [1.0]

    def test_incomplete_run_exhaustion_is_api_error(self) -> None:
        sleeps: list[float] = []
        results = [
            _completed_process(returncode=1),
            _completed_process(stdout='{"status": "pending", "conclusion": null}'),
            _completed_process(returncode=1),
            _completed_process(stdout='{"status": "pending", "conclusion": null}'),
            _completed_process(returncode=1),
            _completed_process(stdout='{"status": "pending", "conclusion": null}'),
        ]
        with (
            patch("pytools.releaser.subprocess.run", side_effect=results),
            pytest.raises(_ReleaserError, match="状態取得が再試行上限"),
        ):
            _watch_run(_REPO, 42, sleep=sleeps.append, random_uniform=_upper_bound)
        assert sleeps == [1.0, 2.0]

    def test_unclassifiable_view_is_api_error(self) -> None:
        results = [
            _completed_process(returncode=1),
            _completed_process(stdout='{"status": "unknown", "conclusion": null}'),
        ]
        with (
            patch("pytools.releaser.subprocess.run", side_effect=results),
            pytest.raises(_ReleaserError, match="状態を判定できません"),
        ):
            _watch_run(_REPO, 42)

    def test_completed_view_without_conclusion_is_api_error(self) -> None:
        results = [
            _completed_process(returncode=1),
            _completed_process(stdout='{"status": "completed", "conclusion": null}'),
        ]
        with (
            patch("pytools.releaser.subprocess.run", side_effect=results),
            pytest.raises(_ReleaserError, match="完了結果を取得できません"),
        ):
            _watch_run(_REPO, 42)

    @pytest.mark.parametrize("actual_sha", [_SHA, "b" * 40, None])
    def test_release_watches_only_the_dispatched_run(self, tmp_path: Path, actual_sha: str | None) -> None:
        workflow_path = tmp_path / ".github" / "workflows" / "release.yaml"
        workflow_path.parent.mkdir(parents=True)
        workflow_path.write_text("name: release\n", encoding="utf-8")
        with (
            patch("pytools.releaser._get_git_root", return_value=tmp_path),
            patch("pytools.releaser._ensure_default_branch", return_value="master"),
            patch("pytools.releaser._ensure_clean_working_tree"),
            patch("pytools.releaser._get_head_sha", side_effect=[_SHA, "b" * 40]) as head,
            patch(
                "pytools.releaser._run_gh_json_read",
                return_value={
                    "nameWithOwner": "octo/project",
                    "defaultBranchRef": {"name": "master"},
                    "url": "https://github.com/octo/project",
                },
            ),
            patch("pytools.releaser._push_to_remote"),
            patch("pytools.releaser._wait_for_ci") as ci,
            patch("pytools.releaser._check_release_workflow"),
            patch("pytools.releaser._dispatch_release_workflow", return_value=37) as dispatch,
            patch("pytools.releaser._view_run", return_value={"headSha": actual_sha}) as view,
            patch("pytools.releaser._watch_run") as watch,
            patch("pytools.releaser._sync_local_repo") as sync,
        ):
            if actual_sha == _SHA:
                _run_release_flow("PATCH")
                watch.assert_called_once_with(_REPO, 37)
                sync.assert_called_once()
            else:
                with pytest.raises(_ReleaserError, match="コミットが一致しません"):
                    _run_release_flow("PATCH")
                watch.assert_not_called()
                sync.assert_not_called()
        head.assert_called_once()
        ci.assert_called_once_with(tmp_path, _TARGET)
        dispatch.assert_called_once_with(_TARGET, "PATCH")
        view.assert_called_once_with(_REPO, 37)


def test_dispatch_binds_repo_ref_commit_and_response_run() -> None:
    response = _completed_process(stdout='{"workflow_run_id": 37}')
    with patch("pytools.releaser._run_release_command", return_value=response) as run:
        assert _dispatch_release_workflow(_TARGET, "PATCH") == 37
    argv = run.call_args.args[0]
    assert "/repos/octo/project/actions/workflows/release.yaml/dispatches" in argv
    assert argv[argv.index("--hostname") + 1] == "github.com"
    assert json.loads(run.call_args.kwargs["input_text"]) == {
        "ref": "master",
        "inputs": {"bump": "PATCH", "expected_sha": _SHA},
        "return_run_details": True,
    }


@pytest.mark.parametrize("response", ["", "{}", '{"workflow_run_id": true}', '{"workflow_run_id": 0}'])
def test_dispatch_does_not_fall_back_or_retry_without_run_id(response: str) -> None:
    with (
        patch("pytools.releaser._run_release_command", return_value=_completed_process(stdout=response)) as run,
        pytest.raises(_ReleaserError, match="確認前に再dispatchしない"),
    ):
        _dispatch_release_workflow(_TARGET, "PATCH")
    run.assert_called_once()


@pytest.mark.parametrize(
    ("failure", "diagnostic"),
    [
        (subprocess.TimeoutExpired("gh api", 30), "時間切れ"),
        (ProcessReclaimError(["PID 123"], []), "子プロセスを回収できません.*PID 123"),
    ],
)
def test_dispatch_does_not_retry_after_timeout(failure: Exception, diagnostic: str) -> None:
    with (
        patch("pytools.releaser._run_release_command", side_effect=failure) as run,
        pytest.raises(_ReleaserError, match=diagnostic + ".*確認前に再dispatchしない") as error,
    ):
        _dispatch_release_workflow(_TARGET, "PATCH")
    run.assert_called_once()
    assert "呼出元を再実行" not in str(error.value)


@pytest.mark.usefixtures("_mock_gh_read_entry")
def test_ci_queries_the_captured_repo_and_sha(tmp_path: Path) -> None:
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yaml").touch()
    with patch(
        "pytools.releaser.subprocess.run",
        side_effect=[
            _completed_process(stdout='{"name": "Release"}'),
            _completed_process(stdout='[{"workflowName": "CI", "status": "completed", "conclusion": "success"}]'),
            _completed_process(stdout='[{"workflowName": "CI", "status": "completed", "conclusion": "success"}]'),
        ],
    ) as run:
        _wait_for_ci(tmp_path, _TARGET)
    assert run.call_count == 3
    for invocation in run.call_args_list[1:]:
        assert f"--repo={_REPO}" in invocation.args[0]
        assert f"--commit={_SHA}" in invocation.args[0]


def test_ci_skip_does_not_resolve_a_new_commit(tmp_path: Path) -> None:
    with patch("pytools.releaser._get_head_sha") as head:
        _wait_for_ci(tmp_path, _TARGET)
    head.assert_not_called()


def _completed_process(
    *,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["gh"], returncode, stdout, stderr)


def _upper_bound(_lower: float, upper: float) -> float:
    return upper


def _setup_git_repo(path: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "master", str(path)], check=True)
    for key, value in [
        ("user.email", "test@example.com"),
        ("user.name", "test"),
        ("commit.gpgsign", "false"),
    ]:
        subprocess.run(["git", "-C", str(path), "config", key, value], check=True)


def _make_commit(path: Path, message: str) -> None:
    subprocess.run(
        ["git", "-C", str(path), "commit", "--allow-empty", "-m", message],
        check=True,
    )


def test_sync_local_repo_ignores_unreachable_extra_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`fetch.all`が有効で到達できない追加リモートがあっても、originから上流branchへfast-forwardする。"""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(origin)], check=True)
    upstream_work = tmp_path / "upstream-work"
    _setup_git_repo(upstream_work)
    _make_commit(upstream_work, "first")
    subprocess.run(["git", "-C", str(upstream_work), "push", "-q", str(origin), "master"], check=True)
    local = tmp_path / "local"
    subprocess.run(["git", "clone", "-q", str(origin), str(local)], check=True)
    subprocess.run(["git", "-C", str(local), "config", "fetch.all", "true"], check=True)
    subprocess.run(["git", "-C", str(local), "remote", "add", "offline", str(tmp_path / "missing.git")], check=True)
    _make_commit(upstream_work, "second")
    subprocess.run(["git", "-C", str(upstream_work), "push", "-q", str(origin), "master"], check=True)
    monkeypatch.chdir(local)

    _sync_local_repo()

    local_head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout
    origin_head = subprocess.run(
        ["git", "-C", str(origin), "rev-parse", "master"], capture_output=True, text=True, check=True
    ).stdout
    assert local_head == origin_head


def test_sync_local_repo_fetches_upstream_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """upstreamがorigin以外のリモートを指す場合も、そのリモートを取得して上流branchへfast-forwardする。"""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(origin)], check=True)
    upstream = tmp_path / "up.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(upstream)], check=True)
    work = tmp_path / "work"
    _setup_git_repo(work)
    _make_commit(work, "first")
    for remote in (origin, upstream):
        subprocess.run(["git", "-C", str(work), "push", "-q", str(remote), "master"], check=True)
    local = tmp_path / "local"
    subprocess.run(["git", "clone", "-q", str(origin), str(local)], check=True)
    subprocess.run(["git", "-C", str(local), "remote", "add", "upstream", str(upstream)], check=True)
    subprocess.run(["git", "-C", str(local), "fetch", "-q", "upstream"], check=True)
    subprocess.run(["git", "-C", str(local), "branch", "-q", "--set-upstream-to=upstream/master", "master"], check=True)

    _make_commit(work, "second")
    subprocess.run(["git", "-C", str(work), "push", "-q", str(upstream), "master"], check=True)
    monkeypatch.chdir(local)

    _sync_local_repo()

    local_head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout
    upstream_head = subprocess.run(
        ["git", "-C", str(upstream), "rev-parse", "master"], capture_output=True, text=True, check=True
    ).stdout
    assert local_head == upstream_head


def test_sync_local_repo_without_upstream_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """upstreamが未設定のbranchでは、取得とfast-forwardを行わずに同期できない理由を示して終える。"""
    local = tmp_path / "local"
    _setup_git_repo(local)
    _make_commit(local, "first")
    head = subprocess.run(["git", "-C", str(local), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout
    monkeypatch.chdir(local)

    with pytest.raises(_ReleaserError, match="上流ブランチが設定されていない"):
        _sync_local_repo()

    assert subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout == head


def _stale_lock_sync_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """上流に新しいcommitがあるローカルリポジトリを作り、その`.git/index.lock`のパスを返す。"""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(origin)], check=True)
    upstream_work = tmp_path / "upstream-work"
    _setup_git_repo(upstream_work)
    _make_commit(upstream_work, "first")
    subprocess.run(["git", "-C", str(upstream_work), "push", "-q", str(origin), "master"], check=True)
    local = tmp_path / "local"
    subprocess.run(["git", "clone", "-q", str(origin), str(local)], check=True)
    _make_commit(upstream_work, "second")
    subprocess.run(["git", "-C", str(upstream_work), "push", "-q", str(origin), "master"], check=True)
    monkeypatch.chdir(local)
    monkeypatch.setattr(stale_lock.psutil, "process_iter", lambda *_args, **_kwargs: iter([]))
    monkeypatch.setattr(stale_lock, "POLL_INITIAL_SECONDS", 0.02)
    monkeypatch.setattr(stale_lock, "POLL_MAX_SECONDS", 0.05)
    monkeypatch.setattr(stale_lock, "DEFAULT_WAIT_SECONDS", 0.5)
    return local / ".git" / "index.lock"


def test_sync_local_repo_recovers_from_stale_index_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """リリース後の同期は、所有者のいない`index.lock`を回収して1回だけ再実行し、上流へ追従する。"""
    lock = _stale_lock_sync_setup(tmp_path, monkeypatch)
    lock.write_bytes(b"")
    context = stale_lock.LockContext(
        git_operation=lambda: False,
        scan_git=stale_lock.ProcessScan,
        scan_updaters=stale_lock.ProcessScan,
    )
    monkeypatch.setattr(stale_lock, "command_context", lambda *_args, **_kwargs: context)

    _sync_local_repo()

    assert not lock.exists()
    local_head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout
    upstream_head = subprocess.run(["git", "rev-parse", "@{upstream}"], capture_output=True, text=True, check=True).stdout
    assert local_head == upstream_head


def test_sync_local_repo_keeps_lock_of_live_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """生存中の所有者のロックは回収せず、判定結果を標準エラーへ示して失敗する。"""
    lock = _stale_lock_sync_setup(tmp_path, monkeypatch)
    lock.write_bytes(b"")
    stale_lock.write_record(lock.parent, lock.with_name("index"), lock.stat())

    with pytest.raises(subprocess.CalledProcessError):
        _sync_local_repo()

    assert lock.exists()
    assert "回収しませんでした" in capsys.readouterr().err


@pytest.mark.parametrize("status", ["", " M tracked.txt\n", "?? notes.txt\n"])
def test_release_requires_clean_worktree_without_suggesting_shared_stash(status: str) -> None:
    result = subprocess.CompletedProcess(["git", "status", "--porcelain"], returncode=0, stdout=status)
    with patch("pytools.releaser.subprocess.run", return_value=result) as run:
        if status:
            with pytest.raises(_ReleaserError) as error:
                _ensure_clean_working_tree()
            assert "コミット" in str(error.value) and "専用worktree" in str(error.value)
            assert "stash" not in str(error.value)
        else:
            _ensure_clean_working_tree()
    assert run.call_args.args == (["git", "status", "--porcelain"],)
