import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import yaml
from agent_toolkit._testing import git_repository

from pytools import releaser
from pytools._internal.releaser_test_support import make_commit, setup_git_repo
from pytools.releaser import (
    _build_parser,
    _ReleaserError,
    _validate_release_workflow_dict,
    main,
)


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
    assert releaser._get_default_branch() == "develop"  # noqa: SLF001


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


def _mock_publications(monkeypatch, repository, responses, *, tag_source=None, before_response=None, limited=False):
    original = httpx.Client
    requests = []

    original_command = releaser._run_release_command

    def command(args, **kwargs):
        if args[0] != "gh":
            return original_command(args, **kwargs)
        assert limited and args == ["gh", "auth", "token", "--hostname", "github.com", "--no-refresh"]
        return subprocess.CompletedProcess(args, 0, stdout="test-release-read\n")

    monkeypatch.setattr(releaser, "_run_release_command", command)

    def respond(request):
        assert request.method in {"GET", "HEAD"}
        url = str(request.url).split("?", 1)[0]
        requests.append((request.method, url))
        if before_response is not None:
            before_response(url)
        if limited and request.url.host == "api.github.com":
            if "Authorization" not in request.headers:
                return httpx.Response(403)
            assert request.headers["Authorization"] == "Bearer test-release-read"
        else:
            assert "test-release-read" not in str(request.headers.raw)
        response = responses[url]
        if isinstance(response, list):
            response = response[int(request.url.params["page"]) - 1]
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


def _stage_distribution_name(repository: Path, name: str) -> None:
    (repository / "pyproject.toml").write_text(f'[project]\nname = "{name}"\ndescription = "配布物"\n', encoding="utf-8")
    git_repository.run_git(repository, "add", "pyproject.toml")


def _run_unreleased(capsys: pytest.CaptureFixture[str]) -> tuple[int | str | None, str]:
    with patch.object(sys, "argv", ["releaser"]), pytest.raises(SystemExit) as exc_info:
        main()
    return exc_info.value.code, capsys.readouterr().out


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
        setup_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        _stage_distribution_name(tmp_path, repository)
        make_commit(tmp_path, "shipped")
        git_repository.run_git(tmp_path, "tag", base)
        make_commit(tmp_path, "not yet distributed")
        git_repository.run_git(tmp_path, "tag", partial)
        make_commit(tmp_path, "new change")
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
        requests = _mock_publications(monkeypatch, repository, responses, limited=True)
        code, output = _run_unreleased(capsys)
        assert code == 0
        assert f"部分公開 {partial}:" in output
        assert f"公開済みタグ: {base}" in output
        assert "not yet distributed" in output and "new change" in output and "shipped" not in output
        assert git_repository.run_git(tmp_path, "show-ref").stdout == before.stdout
        if repository == "pyfltr":
            assert [url.rsplit("/", 1)[-1] for method, url in requests if method == "HEAD"] == [partial, base]

    @pytest.mark.parametrize(
        ("repository", "state"),
        [
            (repo, state)
            for repo in ("pyfltr", "pytilpack")
            for state in ("complete", "missing", "sdist-missing", "release-error", "pypi-error")
        ]
        + [("pyfltr", "image-missing"), ("pyfltr", "image-error")],
    )
    def test_release_base_uses_the_name_declared_by_each_tag(
        self, tmp_path, monkeypatch, capsys, caplog, repository, state
    ) -> None:
        setup_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        _stage_distribution_name(tmp_path, repository)
        make_commit(tmp_path, "old distribution")
        git_repository.run_git(tmp_path, "tag", "v1.0.0")
        new_name = repository + "2"
        _stage_distribution_name(tmp_path, new_name)
        make_commit(tmp_path, "new distribution")
        git_repository.run_git(tmp_path, "tag", "-am", "new distribution", "v2.0.0")
        _stage_distribution_name(tmp_path, "unrelated")
        make_commit(tmp_path, "later change")
        (tmp_path / "pyproject.toml").write_text("[project]\nname = false\n", encoding="utf-8")
        refs = git_repository.run_git(tmp_path, "show-ref").stdout
        old_url = f"https://pypi.org/pypi/{repository}/1.0.0/json"
        new_url = f"https://pypi.org/pypi/{new_name}/2.0.0/json"
        release_url = f"https://api.github.com/repos/ak110/{repository}/releases/tags"
        responses = {
            f"{release_url}/v1.0.0": httpx.Response(200, json=_released("v1.0.0")),
            f"{release_url}/v2.0.0": (
                httpx.Response(502) if state == "release-error" else httpx.Response(200, json=_released("v2.0.0"))
            ),
            old_url: httpx.Response(200, json=_PYPI_FILES),
            f"https://pypi.org/pypi/{repository}/2.0.0/json": httpx.Response(200, json=_PYPI_FILES),
            new_url: {
                "missing": httpx.Response(404),
                "sdist-missing": httpx.Response(200, json={"urls": _PYPI_FILES["urls"][:1]}),
                "pypi-error": httpx.Response(503),
            }.get(state, httpx.Response(200, json=_PYPI_FILES)),
        }
        if repository == "pyfltr":
            responses["https://ghcr.io/token"] = httpx.Response(200, json={"token": "anonymous-read"})
            for tag in ("v1.0.0", "v2.0.0"):
                status = {"image-missing": 404, "image-error": 502}.get(state, 200) if tag == "v2.0.0" else 200
                responses[f"https://ghcr.io/v2/ak110/pyfltr/manifests/{tag}"] = httpx.Response(
                    status, headers={"Docker-Content-Digest": _DIGEST}
                )
        requests = _mock_publications(monkeypatch, repository, responses, limited=state == "release-error")
        code, output = _run_unreleased(capsys)
        pypi = [url for _, url in requests if url.startswith("https://pypi.org/")]
        assert git_repository.run_git(tmp_path, "show-ref").stdout == refs
        if state in {"missing", "sdist-missing", "image-missing"}:
            assert code == 0 and pypi == [new_url, old_url]
            missing = "GHCR v2.0.0" if state == "image-missing" else f"PyPI {new_name}"
            assert f"部分公開 v2.0.0: 不足 {missing}" in output
            assert "公開済みタグ: v1.0.0" in output
            assert "new distribution" in output and "later change" in output
        elif state == "complete":
            assert code == 0 and pypi == [new_url]
            assert "公開済みタグ: v2.0.0" in output and "later change" in output
            assert "new distribution" not in output
        else:
            assert code == 1 and pypi == [new_url]
            assert "リリース要否は未判定" in caplog.text
            assert all(text not in output for text in ("初回公開", "公開済みタグ:", "未リリースコミット ("))

    @pytest.mark.parametrize(
        "manifest",
        [
            None,
            b"[project",
            b"[project]\nversion = '2.0.0'\n",
            b"[project]\nname = ['pytilpack2']\n",
            b"[project]\nname = 'pyfltr2'\n",
        ],
        ids=["missing-file", "invalid-toml", "missing-name", "invalid-type", "wrong-repository"],
    )
    def test_unreadable_tag_distribution_name_leaves_release_unconfirmed(
        self, tmp_path, monkeypatch, capsys, caplog, manifest
    ) -> None:
        setup_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        if manifest is not None:
            (tmp_path / "pyproject.toml").write_bytes(manifest)
            git_repository.run_git(tmp_path, "add", "pyproject.toml")
        make_commit(tmp_path, "unknown distribution")
        git_repository.run_git(tmp_path, "tag", "v2.0.0")
        (tmp_path / "pyproject.toml").write_text("[project]\nname = 'pytilpack2'\n", encoding="utf-8")
        url = "https://api.github.com/repos/ak110/pytilpack/releases/tags/v2.0.0"
        requests = _mock_publications(monkeypatch, "pytilpack", {url: httpx.Response(200, json=_released("v2.0.0"))})
        code, output = _run_unreleased(capsys)
        assert code == 1 and requests == [("GET", url)]
        assert "未確認 PyPI" in output and "リリース要否は未判定" in caplog.text
        assert all(text not in output for text in ("初回公開", "公開済みタグ:", "未リリースコミット ("))

    @pytest.mark.parametrize(
        ("repository", "artifact"),
        [("lc", "lc-v2.0.0.zip"), ("gv", "gv-v2.0.0.zip"), ("glatasks", "配備イメージのダイジェスト")],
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
        setup_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        make_commit(tmp_path, "tagged change")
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
        code, output = _run_unreleased(capsys)
        assert code == 0
        if published:
            assert "公開済みタグ: v2.0.0" in output and "未リリースコミット無し" in output
            assert "部分公開" not in output
        else:
            assert f"部分公開 v2.0.0: 不足 {artifact}" in output
            assert "tagged change" in output

    @pytest.mark.parametrize("state", ["draft", "prerelease", "yanked", "wheel-missing"])
    def test_tag_is_not_a_stable_release_without_all_artifacts(self, tmp_path, monkeypatch, capsys, state) -> None:
        setup_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        _stage_distribution_name(tmp_path, "pytilpack")
        make_commit(tmp_path, "tagged change")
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
            limited=True,
        )
        code, output = _run_unreleased(capsys)
        assert code == 0
        missing = "GitHub Release" if state in {"draft", "prerelease"} else "PyPI pytilpack"
        assert f"部分公開 {tag}: 不足 {missing}" in output
        assert "初回公開" not in output and "tagged change" in output

    @pytest.mark.parametrize(("old_status", "new_status"), [(404, 404), (404, 200), (404, 502), (502, 404), (200, 404)])
    def test_no_tags_distinguishes_first_release_from_unconfirmed(
        self,
        tmp_path,
        monkeypatch,
        capsys,
        caplog,
        old_status,
        new_status,
    ) -> None:
        setup_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        make_commit(tmp_path, "init")
        requests = _mock_publications(
            monkeypatch,
            "pytilpack",
            {
                "https://api.github.com/repos/ak110/pytilpack/releases": httpx.Response(200, json=[]),
                "https://pypi.org/pypi/pytilpack/json": httpx.Response(old_status, json={"urls": []}),
                "https://pypi.org/pypi/pytilpack2/json": httpx.Response(new_status, json={"urls": []}),
            },
            limited=True,
        )
        code, output = _run_unreleased(capsys)
        unavailable = old_status != 404 or new_status != 404
        assert code == int(unavailable)
        if old_status == 404:
            assert requests[-1] == ("GET", "https://pypi.org/pypi/pytilpack2/json")
        if unavailable:
            assert "要否は未判定" in caplog.text
            assert "初回公開" not in output and "未リリースコミット無し" not in output
        else:
            assert "初回公開" in output and "init" in output

    @pytest.mark.parametrize("state", ["drafts", "published", "unreadable", "denied"])
    def test_authenticated_release_list_skips_only_drafts(self, tmp_path, monkeypatch, capsys, caplog, state):
        setup_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        make_commit(tmp_path, "init")
        last = [] if state == "drafts" else [_released("v1.0.0")]
        pages = [
            httpx.Response(200, json=[{"draft": True}] * 100),
            httpx.Response(403, text="test-release-read") if state == "unreadable" else httpx.Response(200, json=last),
        ]
        _mock_publications(monkeypatch, "gv", {"https://api.github.com/repos/ak110/gv/releases": pages}, limited=True)
        if state == "denied":
            command = releaser._run_release_command

            def denied(args, **kwargs):
                if args[0] == "gh":
                    return subprocess.CompletedProcess(args, 1, stdout="test-release-read", stderr="test-release-read")
                return command(args, **kwargs)

            monkeypatch.setattr(releaser, "_run_release_command", denied)
        code, output = _run_unreleased(capsys)
        assert "test-release-read" not in output + caplog.text
        if state == "drafts":
            assert code == 0 and "初回公開" in output
        else:
            assert code == 1 and "要否は未判定" in caplog.text and "初回公開" not in output

    def test_incomplete_lookup_does_not_omit_tagged_changes(self, tmp_path, monkeypatch, capsys, caplog) -> None:
        setup_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        _stage_distribution_name(tmp_path, "pytilpack")
        make_commit(tmp_path, "tagged change")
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
        code, output = _run_unreleased(capsys)
        assert code == 1
        assert "確認済み GitHub Release" in output and "未確認 PyPI pytilpack（HTTP 503）" in output
        assert "要否は未判定" in caplog.text
        assert "公開済みタグ:" not in output and "未リリースコミット (" not in output

    @pytest.mark.parametrize("tag_state", ["remote-only", "synced", "unreachable"])
    def test_unreleased_uses_reachable_remote_tag(self, tmp_path, monkeypatch, capsys, tag_state) -> None:
        local = tmp_path / "local"
        remote = tmp_path / "remote"
        setup_git_repo(local)
        _stage_distribution_name(local, "pytilpack")
        make_commit(local, "first distributed")
        git_repository.run_git(local, "tag", "v1.0.0")
        make_commit(local, "second distributed")
        git_repository.run_git(tmp_path, "clone", "--no-local", str(local), str(remote))
        if tag_state == "synced":
            git_repository.run_git(local, "tag", "v1.1.0")
        git_repository.run_git(remote, "config", "user.name", "test")
        git_repository.run_git(remote, "config", "user.email", "test@example.com")
        git_repository.run_git(remote, "config", "commit.gpgsign", "false")
        git_repository.run_git(remote, "tag", "-am", "published release", "v1.1.0")
        if tag_state == "unreachable":
            make_commit(remote, "release outside target history")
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
        code, output = _run_unreleased(capsys)
        assert code == 0
        assert "公開済みタグ: v1.1.0" in output and "未リリースコミット無し" in output
        assert "second distributed" not in output
        assert git_repository.run_git(local, "show-ref", "--tags").stdout == refs
        assert len(requests) == 2

    def test_unavailable_tag_source_is_not_a_confirmed_base(self, tmp_path, monkeypatch, capsys, caplog) -> None:
        setup_git_repo(tmp_path)
        make_commit(tmp_path, "init")
        git_repository.run_git(tmp_path, "tag", "v1.0.0")
        monkeypatch.chdir(tmp_path)
        requests = _mock_publications(monkeypatch, "pytilpack", {}, tag_source=tmp_path / "missing")
        code, output = _run_unreleased(capsys)
        assert code == 1 and not requests
        assert "履歴を確認できません" in caplog.text
        assert "公開済みタグ:" not in output and "未リリースコミット (" not in output

    @pytest.mark.parametrize("movement", ["unchanged", "fast-forward", "checkout"])
    def test_unreleased_refuses_head_movement_during_publication_lookup(
        self, tmp_path, monkeypatch, capsys, caplog, movement
    ) -> None:
        setup_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        _stage_distribution_name(tmp_path, "pytilpack")
        make_commit(tmp_path, "first distributed")
        git_repository.run_git(tmp_path, "tag", "v1.0.0")
        make_commit(tmp_path, "second distributed")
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
        code, output = _run_unreleased(capsys)
        if movement == "unchanged":
            assert code == 0
            assert "公開済みタグ: v1.1.0" in output and "未リリースコミット無し" in output
        else:
            assert code == 1
            assert "照会中にHEADが移動しました" in caplog.text and "要否は未判定" in caplog.text
            assert "公開済みタグ:" not in output and "未リリースコミット (" not in output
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
