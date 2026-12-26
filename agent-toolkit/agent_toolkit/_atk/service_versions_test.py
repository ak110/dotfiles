import argparse
import contextlib
import json
import pathlib
import subprocess
import sys

import psutil
import pytest

from agent_toolkit._atk import serve_config as config
from agent_toolkit._atk import service_versions as versions
from agent_toolkit._atk.serve import app as serve_app
from agent_toolkit._atk.serve import command, state
from agent_toolkit._common import published_distribution
from agent_toolkit._common.service_code_identity import code_digest
from agent_toolkit._testing import distribution_files


def git(repo: pathlib.Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, encoding="utf-8", capture_output=True).stdout.strip()


def publish(repo: pathlib.Path, version: str) -> str:
    manifest = repo / "agent-toolkit" / ".claude-plugin" / "plugin.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"version": version}), encoding="utf-8")
    module = repo / "agent-toolkit" / "agent_toolkit" / "main.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text(f"VERSION = {version!r}\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", version)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture(name="publication")
def _publication(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, str]:
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-b", "develop")
    first = publish(origin, "1.0.0")
    checkout = tmp_path / "dotfiles"
    git(tmp_path, "clone", str(origin), str(checkout))
    return origin, checkout, first


def test_versions_command_passes_published_oid(monkeypatch, tmp_path):
    def show(repo, *, published, published_branch, serve_address, agents, isolated_agents):
        assert repo == tmp_path
        assert published == "1" * 40
        assert published_branch is None
        assert serve_address is None
        assert agents == (False, None)
        assert isolated_agents is None
        return 1

    monkeypatch.setattr(versions, "dotfiles_checkout", lambda _home: tmp_path)
    monkeypatch.setattr(versions, "show_versions", show)
    parser = argparse.ArgumentParser()
    command.build_parser(parser)
    args = parser.parse_args(["versions", "--published", "1" * 40, "--skip-serve"])
    assert command.dispatch(args, home=tmp_path) == 1


@pytest.mark.parametrize(
    ("service", "unit", "expected"), [("false", True, 0), ("true", False, 1), (None, False, 0), (None, True, 1)]
)
def test_versions_covers_only_a_resident_serve(publication, monkeypatch, capsys, tmp_path, service, unit, expected):
    _origin, checkout, published = publication
    shared = versions.published_plugin(checkout, published, "develop")
    flag = "AGENT_TOOLKIT_CONFIG_SERVE_SERVICE"
    if service is None:
        monkeypatch.delenv(flag, raising=False)
    else:
        monkeypatch.setenv(flag, service)
    unit_path = tmp_path / "atk-serve.service"
    if unit:
        unit_path.touch()
    monkeypatch.setattr(config, "linux_unit_path", lambda: unit_path)
    monkeypatch.setattr(versions, "dotfiles_checkout", lambda _home: checkout)
    calls = []
    monkeypatch.setattr(versions, "serve_identity", lambda *address, **_kwargs: calls.append(address))
    parser = argparse.ArgumentParser()
    command.build_parser(parser)
    args = parser.parse_args(["versions", "--published", published, "--published-branch", "develop"])
    result = command.dispatch(args, home=checkout, agents_version=lambda: (True, shared))
    assert result == expected
    out = capsys.readouterr().out
    if expected == 0:
        assert "serve_service" in out and not calls
        assert "バージョンを取得できません" not in out
    else:
        assert "atk serve: バージョンを取得できません" in out and len(calls) == 1


@pytest.mark.parametrize("skip_serve", (["--skip-serve"], []))
def test_stopped_agents_server_is_not_a_version_failure(publication, monkeypatch, capsys, skip_serve):
    _origin, checkout, published = publication
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_SERVE_SERVICE", "false")
    monkeypatch.setattr(versions, "dotfiles_checkout", lambda _home: checkout)
    parser = argparse.ArgumentParser()
    command.build_parser(parser)
    args = parser.parse_args(["versions", "--published", published, "--published-branch", "develop", *skip_serve])
    result = command.dispatch(args, home=checkout, agents_version=lambda: (False, None))
    out = capsys.readouterr().out
    assert result == 0
    assert "agents_server: 担当ごとに起動した時のバージョンで動き" in out
    assert "バージョンを取得できません" not in out


@pytest.mark.parametrize("applied", (True, False))
def test_comparison_without_a_resident_service_uses_the_checkout(publication, monkeypatch, capsys, applied):
    origin, checkout, published = publication
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_SERVE_SERVICE", "false")
    monkeypatch.setattr(versions, "comparison_checkout", lambda _cwd: checkout)
    if not applied:
        published = publish(origin, "1.0.1")
        git(checkout, "fetch", "origin")
    parser = argparse.ArgumentParser()
    command.build_parser(parser)
    argv = ["versions", "--published", published, "--published-branch", "develop", "--comparison-json"]
    assert command.dispatch(parser.parse_args(argv), home=checkout) == 0
    assert json.loads(capsys.readouterr().out)["status"] == ("match" if applied else "mismatch")


@pytest.mark.parametrize("shared_status", ("match", "older", "unavailable"))
def test_cli_isolated_version_does_not_decide_publication(publication, monkeypatch, capsys, shared_status):
    _origin, checkout, published = publication
    shared_identity = versions.published_plugin(checkout, published, "develop")
    assert shared_identity is not None
    older_identity = "0.9.0/" + "b" * 64
    shared = {"match": shared_identity, "older": older_identity, "unavailable": None}[shared_status]
    isolated = older_identity if shared_status == "match" else shared_identity
    monkeypatch.setattr(versions, "dotfiles_checkout", lambda _home: checkout)
    parser = argparse.ArgumentParser()
    command.build_parser(parser)
    args = parser.parse_args(["versions", "--published", published, "--published-branch", "develop", "--skip-serve"])
    result = command.dispatch(
        args,
        home=checkout,
        agents_version=lambda: (True, shared),
        isolated_agents_version=lambda: ("agents-server-isolated-test", isolated),
    )
    lines = capsys.readouterr().out.splitlines()
    assert result == (0 if shared_status == "match" else 1)
    assert lines[1] == versions.VersionCheck("agents_server", shared, shared_identity).message()
    assert "agents-server-isolated-test" in lines[2]
    assert isolated.partition("/")[0] in lines[2]
    assert "実際のMCP接続先" in lines[3]


@pytest.mark.asyncio
async def test_two_publications_require_runtime_activation(publication, tmp_path):
    origin, checkout, first = publication
    running_agents = versions.published_plugin(checkout, first, "develop")
    assert running_agents is not None
    notes = tmp_path / "notes"
    notes.mkdir()

    def start():
        app = serve_app.create_app(notes, config.ServeConfig("127.0.0.1", 28766), state.ServeState(notes))
        serve_app.register_version_routes(
            app, checkout, versions.RunningCode(checkout / "agent-toolkit"), agents_version=lambda: (True, running_agents)
        )
        return app.test_client()

    client = start()
    previous = first
    for version in ("1.0.1", "1.0.2"):
        published = publish(origin, version)
        assert versions.latest_publication(checkout, local_only=True) == (previous, "develop")
        assert versions.latest_publication(checkout) == (published, "develop")
        assert versions.published_plugin(checkout, published, "develop") is None
        unavailable = await (await client.get("/api/runtime-versions")).get_json()
        assert "atk serve: 公開OIDを含むか確認できません" in unavailable[0]
        assert "公開バージョン: 配布バージョン不明" in unavailable[0]
        assert published not in unavailable[0]
        assert unavailable[1].startswith("agents_server: 公開コミットが未取得（")
        assert f"公開: {published[:12]}）" in unavailable[1]
        git(checkout, "pull", "--ff-only")

        assert (await (await client.get("/api/runtime-identity")).get_json())["revision"] == previous
        warnings = await (await client.get("/api/runtime-versions")).get_json()
        assert warnings == [
            "atk serve: 公開バージョンと不一致（未反映）（稼働バージョン: 配布バージョン不明、"
            f"公開バージョン: {versions.revision_version(checkout, published, 'develop')}）",
            versions.VersionCheck(
                "agents_server", running_agents, versions.published_plugin(checkout, published, "develop")
            ).message(),
        ]
        assert warnings[1].startswith("agents_server: 公開バージョンと不一致")
        assert previous not in warnings[0] and published not in warnings[0]
        assert version in warnings[0]
        assert version in warnings[1]

        client = start()
        assert await (await client.get("/api/runtime-versions")).get_json() == warnings[1:]
        running_agents = versions.published_plugin(checkout, published, "develop")
        assert (await (await client.get("/api/runtime-identity")).get_json())["revision"] == published
        assert not await (await client.get("/api/runtime-versions")).get_json()
        previous = published

    publish(checkout, "1.0.3")
    client = start()
    assert versions.latest_publication(checkout)[0] == previous
    assert not await (await client.get("/api/runtime-versions?view=browser")).get_json()

    publish(checkout, "1.0.4")
    assert not await (await client.get("/api/runtime-versions")).get_json(), (
        "作業ツリーが先行しても、公開済みのバージョンを含む間は知らせない"
    )

    publish(origin, "1.0.5")
    git(checkout, "fetch", "origin")
    details = await (await client.get("/api/runtime-versions")).get_json()
    assert [detail.partition("（稼働")[0] for detail in details] == [
        f"{service}: 公開バージョンと不一致（未反映）" for service in ("atk serve", "agents_server")
    ]
    browser = await (await client.get("/api/runtime-versions?view=browser")).get_json()
    assert browser == [
        {"service": service, "status": "mismatch", "detail": detail}
        for service, detail in zip(("atk serve", "agents_server"), details, strict=True)
    ]

    git(checkout, "remote", "set-url", "origin", str(tmp_path / "missing"))
    warnings = await (await client.get("/api/runtime-versions")).get_json()
    assert len(warnings) == 2
    assert all("バージョンを取得できません" in warning for warning in warnings)


def test_publication_warning_preserves_reason_and_redacts_credentials(publication, monkeypatch, caplog):
    _, checkout, _ = publication
    original = versions._git

    def fail_ls_remote(repo, *args):
        if args[0] == "ls-remote":
            raise subprocess.CalledProcessError(128, ["git", *args], stderr="Connection reset; token=private-example")
        return original(repo, *args)

    monkeypatch.setattr(versions, "_git", fail_ls_remote)
    assert versions.latest_publication(checkout) == (None, None)
    assert "Connection reset" in caplog.text
    assert "[REDACTED]" in caplog.text
    assert "private-example" not in caplog.text


@pytest.mark.parametrize(
    ("failing", "expected"),
    [
        ("archive", "agents_serverの公開中のバージョンを取得できない: TimeoutExpired"),
        ("merge-base", "atk serveの稼働中のバージョンが公開OIDを含むか確認できない: 終了128: fatal: bad object"),
    ],
)
def test_comparison_reports_why_a_target_cannot_be_checked(publication, monkeypatch, caplog, capsys, failing, expected):
    _origin, checkout, published = publication
    git(checkout, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "ahead")
    running = git(checkout, "rev-parse", "HEAD")
    original = versions.git_command.run

    def fail(argv, *args, **kwargs):
        if "archive" in argv and failing == "archive":
            raise subprocess.TimeoutExpired(argv, 5)
        if "merge-base" in argv and failing == "merge-base":
            raise subprocess.CalledProcessError(128, argv, stderr="fatal: bad object")
        return original(argv, *args, **kwargs)

    versions._published_plugin.cache_clear()
    monkeypatch.setattr(versions.git_command, "run", fail)
    monkeypatch.setattr(versions, "serve_identity", lambda *_args, **_kwargs: versions.ServeIdentity(running))
    code = versions.show_versions(
        checkout,
        published=published,
        serve_address=("127.0.0.1", 1),
        agents=(True, "1.0.0.1/" + "0" * 64),
        published_branch="develop",
        comparison_json=True,
    )
    assert code == 1 and json.loads(capsys.readouterr().out)["status"] is None
    assert expected in caplog.text


def test_agents_digest_matches_published_modules_and_detects_local_changes(publication):
    _origin, checkout, published = publication
    root = checkout / "agent-toolkit"
    module = root / "agent_toolkit" / "main.py"
    version = "1.0.0.1"
    generation = code_digest(version, [(module.relative_to(root), module.read_bytes())])
    expected = versions.published_plugin(checkout, published, "develop")
    assert expected == f"{version}/{generation}"

    changed_generation = code_digest(version, [(module.relative_to(root), b"locally modified")])
    assert versions.VersionCheck("agents_server", f"{version}/{changed_generation}", expected).status == "mismatch"


def test_unbumped_develop_publications_distinguish_runtime_versions(publication):
    origin, checkout, first = publication
    previous = versions.published_plugin(checkout, first, "develop")
    assert previous is not None and previous.startswith("1.0.0.1/")
    git(origin, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "update")
    git(checkout, "pull", "--ff-only")
    current = versions.latest_publication(checkout)[0]
    expected = versions.published_plugin(checkout, current, "develop")
    assert expected is not None and expected.startswith("1.0.0.2/")
    result = versions.VersionCheck("agents_server", previous, expected)
    assert result.status == "mismatch"
    assert "稼働バージョン: 1.0.0.1、公開バージョン: 1.0.0.2" in result.message()
    git(checkout, "switch", "-c", "master")
    released = versions.published_plugin(checkout, current, "master")
    assert released is not None and released.startswith("1.0.0/")


def _release(checkout: pathlib.Path, name: str, version: str, module: str) -> pathlib.Path:
    marketplace = checkout / published_distribution.LOCAL_MARKETPLACE
    root = distribution_files.write_distribution(marketplace / "releases" / name / "agent-toolkit", version)
    for file in ("scripts/launch.py", "scripts/atk.cmd", "agent_toolkit/atk.py", "agent_toolkit/module.py"):
        (root / file).write_text(module, encoding="utf-8")
    return root


def _publish_release(checkout: pathlib.Path, name: str, commit: str) -> None:
    distribution_files.publish(checkout, name)
    source = checkout / published_distribution.LOCAL_MARKETPLACE / published_distribution.PUBLISHED_SOURCE
    source.write_text(json.dumps({"commit": commit}), encoding="utf-8")


def _status(checkout: pathlib.Path, published: str, identity: versions.ServeIdentity) -> str:
    [check] = versions.check_versions(
        checkout,
        published,
        published_branch="develop",
        serve_revision=identity.revision,
        serve_version=identity.version,
        include_serve=True,
        agents=(False, None),
    )
    return check.status


def test_a_served_distribution_reports_the_commit_whose_content_it_runs(publication):
    _origin, checkout, first = publication
    running = versions.RunningCode(_release(checkout, "a", "1.0.0.1", "same"))
    _publish_release(checkout, "a", first)
    assert (running.identity().revision, running.identity().version) == (first, "1.0.0.1")

    unchanged = publish(checkout, "1.0.1")
    assert _status(checkout, unchanged, running.identity()) == "mismatch", "公開しただけで、配布物はまだ前のバージョン"
    _release(checkout, "b", "1.0.1.2", "same")
    _publish_release(checkout, "b", unchanged)
    assert (running.identity().revision, running.identity().version) == (unchanged, "1.0.1.2")
    assert _status(checkout, unchanged, running.identity()) == "match", "中身が同じ配布物は再起動なしで反映済み"
    assert _status(checkout, first, running.identity()) == "match"

    changed = publish(checkout, "1.0.2")
    _release(checkout, "c", "1.0.2.3", "changed")
    _publish_release(checkout, "c", changed)
    assert running.identity().revision == unchanged
    assert _status(checkout, changed, running.identity()) == "mismatch"


def test_a_served_distribution_knows_its_commit_even_if_first_asked_after_the_next_publication(publication):
    _origin, checkout, first = publication
    root = _release(checkout, "a", "1.0.0.1", "old")
    _publish_release(checkout, "a", first)
    running = versions.RunningCode(root)
    changed = publish(checkout, "1.0.1")
    _release(checkout, "b", "1.0.1.2", "new")
    _publish_release(checkout, "b", changed)

    assert (running.identity().revision, running.identity().version) == (first, "1.0.0.1")
    assert _status(checkout, changed, running.identity()) == "mismatch"


def test_a_distribution_published_without_its_source_commit_keeps_the_last_answer(publication):
    _origin, checkout, first = publication
    running = versions.RunningCode(_release(checkout, "a", "1.0.0.1", "old"))
    _publish_release(checkout, "a", first)
    assert running.identity().revision == first
    _release(checkout, "b", "1.0.1.2", "new")
    distribution_files.publish(checkout, "b")
    assert running.identity().revision == first

    source = checkout / published_distribution.LOCAL_MARKETPLACE / published_distribution.PUBLISHED_SOURCE
    source.unlink()
    distribution_files.publish(checkout, "a")
    assert running.identity().revision == first


def test_startup_revision_does_not_identify_dirty_package(publication):
    _origin, checkout, published = publication
    assert versions.startup_revision(checkout) == published
    (checkout / "agent-toolkit" / "agent_toolkit" / "local.py").touch()
    assert versions.startup_revision(checkout) is None


@pytest.mark.parametrize("route", (None, "develop", "master"))
def test_same_oid_requires_publication_route(publication, monkeypatch, capsys, route):
    origin, checkout, published = publication
    git(origin, "branch", "master", published)
    git(checkout, "switch", "-c", "local-name")
    identity = versions.published_plugin(checkout, published, route or "develop")
    assert identity is not None
    monkeypatch.setattr(versions, "dotfiles_checkout", lambda _home: checkout)
    parser = argparse.ArgumentParser()
    command.build_parser(parser)
    argv = ["versions", "--published", published, "--skip-serve"]
    if route is not None:
        argv.extend(("--published-branch", route))
    result = command.dispatch(parser.parse_args(argv), home=checkout, agents_version=lambda: (True, identity))
    output = capsys.readouterr().out
    assert result == (1 if route is None else 0)
    assert ("公開の配布経路を特定できません" in output) is (route is None)


def test_unfetched_publication_guides_fetch_instead_of_unavailable(publication, capsys):
    origin, checkout, first = publication
    identity = versions.published_plugin(checkout, first, "develop")
    published = publish(origin, "1.0.1")

    assert versions.show_versions(checkout, published=None, serve_address=None, agents=(True, identity)) == 1

    lines = capsys.readouterr().out.splitlines()
    assert f"agents_server: 公開コミットが未取得（稼働バージョン: 1.0.0.1、公開: {published[:12]}）" in lines
    assert lines[-1] == f"`git -C {checkout} fetch origin`で公開コミットを取り込んだ後に、同じコマンドで再確認してください。"
    assert not any("バージョンを取得できません" in line for line in lines)


def test_explicit_oid_without_route_rejects_unreachable_origin(publication, capsys):
    _origin, checkout, published = publication
    identity = versions.published_plugin(checkout, published, "develop")
    assert identity is not None
    git(checkout, "remote", "set-url", "origin", str(checkout / "missing-origin"))
    assert versions.show_versions(checkout, published=published, serve_address=None, agents=(True, identity)) == 1
    assert "公開の配布経路を特定できません" in capsys.readouterr().out


@pytest.mark.parametrize("checkout_branch", ("develop", "master"))
@pytest.mark.parametrize("target_branch", ("develop", "master"))
def test_explicit_route_uses_same_oid_labels_independently_of_checkout(
    publication, capsys, monkeypatch, checkout_branch, target_branch
):
    origin, checkout, published = publication
    git(origin, "branch", "master", published)
    git(checkout, "fetch", "origin", "master:refs/remotes/origin/master")
    if checkout_branch == "master":
        git(checkout, "switch", "--track", "origin/master")
    identity = versions.published_plugin(checkout, published, "develop")
    assert identity is not None
    monkeypatch.setattr(versions, "serve_identity", lambda *_args, **_kwargs: versions.ServeIdentity(published))
    result = versions.show_versions(
        checkout,
        published=published,
        published_branch=target_branch,
        serve_address=("127.0.0.1", 1234),
        agents=(True, identity),
    )
    lines = capsys.readouterr().out.splitlines()
    label = "1.0.0.1" if target_branch == "develop" else "1.0.0"
    assert lines[0] == f"公開バージョン: {label}"
    assert "Git OIDが一致" in lines[1]
    assert "配布バージョン不明" in lines[1]
    assert all(line.endswith(f"公開バージョン: {label}）") for line in lines[1:3])
    assert (f"照合ブランチ: {target_branch}、追跡ブランチ: {checkout_branch}" in lines) is (target_branch != checkout_branch)
    assert result == (1 if target_branch == "master" else 0)
    assert ("同じOIDのdevelopブランチと一致" in lines[2]) is (target_branch == "master")
    assert "未反映" not in lines[2]


def test_explicit_route_does_not_treat_an_unmatched_fingerprint_as_other_route(publication, capsys):
    _origin, checkout, published = publication
    identity = versions.published_plugin(checkout, published, "develop")
    assert identity is not None
    running_version, _, fingerprint = identity.partition("/")
    other_fingerprint = ("0" if fingerprint[0] != "0" else "1") + fingerprint[1:]
    result = versions.show_versions(
        checkout,
        published=published,
        published_branch="master",
        serve_address=None,
        agents=(True, f"{running_version}/{other_fingerprint}"),
    )
    assert result == 1
    output = capsys.readouterr().out
    assert "未反映" in output
    assert "同じOIDのdevelopブランチと一致" not in output


@pytest.mark.parametrize(("has_upstream", "same_oid"), ((True, True), (False, True), (True, False)))
def test_explicit_route_with_only_serve_reports_oid_without_guessing_its_distribution(
    publication, capsys, monkeypatch, has_upstream, same_oid
):
    _origin, checkout, published = publication
    if not has_upstream:
        git(checkout, "branch", "--unset-upstream")
    other = "0" * 40 if published != "0" * 40 else "1" * 40
    monkeypatch.setattr(
        versions, "serve_identity", lambda *_args, **_kwargs: versions.ServeIdentity(published if same_oid else other)
    )

    def unexpected_plugin_check(*_):
        pytest.fail("照合対象外のagents_serverの配布版を取得した")

    monkeypatch.setattr(versions, "published_plugin", unexpected_plugin_check)
    result = versions.show_versions(
        checkout, published=published, published_branch="master", serve_address=("127.0.0.1", 1234), agents=(False, None)
    )
    output = capsys.readouterr().out
    assert result == (0 if same_oid else 1)
    assert ("Git OIDが一致" if same_oid else "公開OIDを含むか確認できません") in output
    assert "稼働バージョン: 配布バージョン不明" in output
    assert f"追跡ブランチ: {'develop' if has_upstream else '確認不能'}" in output


@pytest.mark.parametrize("serving", ("head", "behind_head", "older", "diverged", "missing", "shallow"))
def test_serve_ahead_of_publication_contains_published_oid(publication, capsys, monkeypatch, serving):
    _origin, checkout, published = publication
    head = publish(checkout, "1.0.1")
    if serving == "behind_head":
        running = head
        publish(checkout, "1.0.2")
    elif serving == "older":
        running = published
        published = head
    elif serving == "missing":
        running = "0" * len(head)
    elif serving == "shallow":
        running = head
        shallow_file = pathlib.Path(git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "shallow"))
        shallow_file.write_text(f"{running}\n", encoding="ascii")
    elif serving == "diverged":
        git(checkout, "switch", "--detach", published)
        git(checkout, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "base")
        base = git(checkout, "rev-parse", "HEAD")
        git(checkout, "switch", "develop")
        published = base
        running = head
    else:
        running = head
    monkeypatch.setattr(versions, "serve_identity", lambda *_args, **_kwargs: versions.ServeIdentity(running))
    result = versions.show_versions(
        checkout, published=published, published_branch="develop", serve_address=("127.0.0.1", 1234), agents=(False, None)
    )
    output = capsys.readouterr().out
    contained = serving in {"head", "behind_head"}
    assert result == (0 if contained else 1)
    expected = {
        "head": "公開OIDを含む（より新しいバージョンで稼働）",
        "behind_head": "公開OIDを含む（より新しいバージョンで稼働）",
        "older": "Git OIDが不一致（未反映）",
        "diverged": "Git OIDが不一致（未反映）",
        "missing": "公開OIDを含むか確認できません",
        "shallow": "公開OIDを含むか確認できません",
    }
    assert expected[serving] in output
    assert ("更新・再起動" in output) is not contained
    check = versions.check_versions(
        checkout,
        published,
        published_branch="develop",
        serve_revision=running,
        include_serve=True,
        agents=(False, None),
    )
    assert [item.status for item in check] == ["match" if contained else "mismatch"]


@pytest.mark.parametrize("advanced", ("develop", "master"))
def test_explicit_oid_does_not_guess_from_a_single_matching_tip(publication, advanced):
    origin, checkout, revision = publication
    git(origin, "branch", "master", revision)
    git(origin, "switch", advanced)
    publish(origin, "1.0.1")
    branch = "master" if advanced == "develop" else "develop"
    identity = versions.published_plugin(checkout, revision, branch)
    assert identity is not None
    assert versions.show_versions(checkout, published=revision, serve_address=None, agents=(True, identity)) == 1


@pytest.mark.parametrize("actions", ([], ["logs"]))
def test_explicit_route_rejected_outside_versions(tmp_path, actions):
    parser = argparse.ArgumentParser()
    command.build_parser(parser)
    with pytest.raises(SystemExit) as error:
        command.dispatch(parser.parse_args([*actions, "--published-branch", "develop"]), home=tmp_path)
    assert error.value.code == 2


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("missing", "生存は未確認（索引を確認できない）"),
        ("invalid", "生存は未確認（索引を確認できない）"),
        ("current-only", "生存を0件確認"),
        ("reused-pid", "生存を0件確認"),
        ("only-unknown", "生存は未確認（判定不能1件）"),
        ("live-and-unknown", "生存を1件確認、判定不能1件"),
        ("reservation-without-receipt", "生存を0件確認"),
        ("reservation-with-dead-receipt", "生存を0件確認"),
        ("reservation-with-live-receipt", "生存を1件確認"),
        ("reservation-with-broken-receipt", "生存は未確認（判定不能1件）"),
        ("reservation-with-null-receipt", "生存は未確認（判定不能1件）"),
        ("ready-without-process", "生存は未確認（判定不能1件）"),
        ("empty-entry", "生存は未確認（判定不能1件）"),
        pytest.param(
            "wrong-scope-marker",
            "生存を0件確認",
            marks=pytest.mark.skipif(sys.platform != "linux", reason="Linuxの管理領域の生存印"),
        ),
        pytest.param(
            "same-scope-marker",
            "生存を1件確認",
            marks=pytest.mark.skipif(sys.platform != "linux", reason="Linuxの管理領域の生存印"),
        ),
        pytest.param(
            "inaccessible-start",
            "生存は未確認（判定不能1件）",
            marks=pytest.mark.skipif(sys.platform != "linux", reason="Linuxで生存PIDの世代識別を読めない場合"),
        ),
    ],
)
def test_versions_reports_only_confirmed_non_accepting_generations(publication, tmp_path, monkeypatch, capsys, case, expected):
    from agent_toolkit._common import agents_generation_index, process_identity, service_distribution
    from agent_toolkit._testing.service_index_support import hold_alive

    _origin, checkout, published = publication
    current = versions.published_plugin(checkout, published, "develop")
    directory = tmp_path / "state" / "services" / "agents-server"
    directory.mkdir(parents=True)
    monkeypatch.setattr(service_distribution, "normal_namespace", lambda _caller: directory)
    monkeypatch.setattr(versions, "dotfiles_checkout", lambda _home: checkout)
    caller = psutil.Process()
    pid = caller.pid
    identity = process_identity.ProcessIdentity.capture(caller)
    if identity.start_id is None:
        started = round(identity.create_time * 10_000_000) + 116444736000000000
    else:
        started = int(identity.start_id.rsplit(":", 1)[-1])
    process = f"{pid}:{started}"
    generations: dict[str, dict[str, object]] = {"current": {"process": process}}
    snapshot = {"schema": 1, "current": "current", "generations": generations}
    stale = f"{pid}:{started + 10_000_000}"
    if case in {"reused-pid", "live-and-unknown", "wrong-scope-marker", "same-scope-marker"}:
        generations["gone"] = {"process": stale}
    if case in {"only-unknown", "live-and-unknown"}:
        generations["unknown"] = {"version": "1.2.3", "process": 123}
    if case.startswith("reservation-"):
        generations["reserved"] = {"version": "1.2.3", "ready": False}
        receipt = {
            "reservation-with-dead-receipt": json.dumps({"process": stale}),
            "reservation-with-live-receipt": json.dumps({"process": process}),
            "reservation-with-broken-receipt": "[]",
            "reservation-with-null-receipt": json.dumps({"process": None}),
        }.get(case)
        if receipt is not None:
            (directory / "reserved.json").write_text(receipt, encoding="utf-8")
    if case == "ready-without-process":
        generations["published"] = {"version": "1.2.3", "ready": True}
    if case == "empty-entry":
        generations["empty"] = {}
    if case == "live-and-unknown":
        generations["live"] = {"process": process}
    if case == "inaccessible-start":
        generations["inaccessible"] = {"process": process}

        def unavailable(_pid):
            raise ValueError("起動世代の記録を解釈できない")

        monkeypatch.setattr(process_identity, "_linux_stat", unavailable)
        assert agents_generation_index.generation_process_liveness(process) is False
    index = directory / "generations.json"
    if case != "missing":
        index.write_text("invalid" if case == "invalid" else json.dumps(snapshot), encoding="utf-8")
    parser = argparse.ArgumentParser()
    command.build_parser(parser)
    args = parser.parse_args(["versions", "--published", published, "--published-branch", "develop", "--skip-serve"])
    with contextlib.ExitStack() as stack:
        if case == "wrong-scope-marker":
            stack.enter_context(hold_alive(directory.with_name("agents-server-isolated"), stale))
        if case == "same-scope-marker":
            stack.enter_context(hold_alive(directory, stale))
        before = sorted(path.name for path in directory.iterdir())
        assert command.dispatch(args, home=checkout, agents_version=lambda: (True, current)) == 0
        assert sorted(path.name for path in directory.iterdir()) == before
    output = capsys.readouterr().out
    assert "公開バージョン:" in output and "一致" in output
    assert f"agents_server: 共有索引で現行受付先ではない世代の{expected}" in output
    details = [line for line in output.splitlines() if line.startswith("  判定不能: ")]
    if case in {"only-unknown", "live-and-unknown"}:
        assert details == ["  判定不能: unknown（1.2.3）: process欄が形式不一致（123）"]
    elif case == "reservation-with-broken-receipt":
        assert details == ["  判定不能: reserved（1.2.3）: 受付記録を読めない（ValueError）"]
    elif case == "reservation-with-null-receipt":
        assert details == ["  判定不能: reserved（1.2.3）: process欄が形式不一致（None）"]
    elif case == "ready-without-process":
        assert details == ["  判定不能: published（1.2.3）: 予約でない項目にprocess欄が無い"]
    elif case == "empty-entry":
        assert details == ["  判定不能: empty（不明）: 予約でない項目にprocess欄が無い"]
    elif case == "inaccessible-start":
        assert details == [f"  判定不能: inaccessible（不明）: プロセスの権限拒否か開始時刻の不明（{process}）"]
    else:
        assert details == []


@pytest.mark.parametrize("json_mode", [False, True])
def test_versions_skips_generation_registry_when_not_for_people(publication, monkeypatch, capsys, json_mode):
    from agent_toolkit._common import agents_generation_index

    _origin, checkout, published = publication
    current = versions.published_plugin(checkout, published, "develop")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_SERVE_SERVICE", "true")
    monkeypatch.setattr(versions, "dotfiles_checkout", lambda _home: checkout)
    monkeypatch.setattr(versions, "comparison_checkout", lambda _cwd: checkout)
    monkeypatch.setattr(versions, "serve_identity", lambda *_args, **_kwargs: versions.ServeIdentity(published))
    monkeypatch.setattr(agents_generation_index, "observe_non_accepting", lambda _directory: pytest.fail("世代索引は読まない"))
    parser = argparse.ArgumentParser()
    command.build_parser(parser)
    args = parser.parse_args(
        [
            "versions",
            "--published",
            published,
            "--published-branch",
            "develop",
            "--comparison-json" if json_mode else "--skip-agents-server",
        ]
    )
    assert command.dispatch(args, home=checkout, agents_version=lambda: (True, current)) == 0
    output = capsys.readouterr().out
    if json_mode:
        assert json.loads(output) == {"status": "match", "published": published, "branch": "develop", "checkout": str(checkout)}
    else:
        assert "共有索引" not in output


@pytest.mark.parametrize("contained", [True, False])
def test_a_host_without_services_is_checked_by_its_checkout(
    publication, capsys: pytest.CaptureFixture[str], contained: bool
) -> None:
    _origin, checkout, published = publication
    if not contained:
        git(checkout, "checkout", "--orphan", "older")
        git(checkout, "commit", "--allow-empty", "-m", "older")
    result = versions.show_versions(
        checkout, published=published, published_branch="develop", serve_address=None, agents=(False, None)
    )
    assert result == (0 if contained else 1)
    output = capsys.readouterr().out
    assert ("公開コミットを含む\n" in output) is contained
    assert ("再確認してください" in output) is not contained
