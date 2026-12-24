"""CI待機と通知が共有するforge起動・ログ取得の契約を検証する。"""

import base64
import os
import pathlib
import platform
import shlex
import shutil
import subprocess
import sys

import pytest

from agent_toolkit._git import forge_cli


@pytest.mark.parametrize("forge,job", [("github", False), ("github", True), ("gitlab", False), ("gitlab", True)])
def test_failure_commands_are_explicit_and_noninteractive(forge: str, job: bool) -> None:
    """共通案内が対象と識別子を指定し、job未確定時は取得とtraceの順になる。"""
    repository = f"{forge}.example.com/group/repo"
    commands = forge_cli.failure_log_commands(forge, repository, "24", job=job)
    if forge == "github":
        job_log = ("gh", "api", "repos/group/repo/actions/jobs/{}/logs", "--allow-escape-sequences")
        job_log += ("--hostname", "github.example.com")
        if job:
            assert commands == (tuple(part.format("24") for part in job_log),)
        else:
            assert commands == (
                ("gh", "run", "view", "24", "--repo", repository, "--json", "jobs", "--jq", forge_cli.GITHUB_JOB_LIST),
                tuple(part.format("<job ID>") for part in job_log),
            )
        assert not any("--log-failed" in command for command in commands)
    elif job:
        assert commands == (("glab", "ci", "trace", "24", "--repo", f"https://{repository}"),)
    else:
        assert commands[0] == (
            "glab",
            "ci",
            "get",
            "--repo",
            "https://gitlab.example.com/group/repo",
            "-p",
            "24",
            "-d",
            "--status=failed",
            "-F",
            "json",
        )
        assert commands[1] == (
            "glab",
            "ci",
            "trace",
            "<job ID>",
            "--repo",
            f"https://{repository}",
        )
    action = forge_cli.failure_next_action(forge, repository, "24", job=job)
    assert all(shlex.join(command) in action for command in commands)


@pytest.mark.parametrize(
    "repository", ["group/sub/repo", "git.example.org/group/sub/repo", "ssh://git@git.example.org:2222/group/sub/repo.git"]
)
def test_repository_selector_preserves_api_environment(monkeypatch: pytest.MonkeyPatch, repository: str) -> None:
    monkeypatch.setenv("GITLAB_HOST", "git.example.org")
    monkeypatch.setenv("GITLAB_API_HOST", "api.example.org:8443")
    monkeypatch.setenv("GLAB_API_PROTOCOL", "http")
    environment = forge_cli.glab_environment(repository)
    assert environment["GITLAB_HOST"] == "git.example.org"
    assert environment["GITLAB_API_HOST"] == "api.example.org:8443"
    assert environment["GLAB_API_PROTOCOL"] == "http"


@pytest.mark.parametrize(
    "variables,expected",
    [
        ({"GL_HOST": "third.example.org"}, "third.example.org"),
        ({"GITLAB_URI": "second.example.org", "GL_HOST": "third.example.org"}, "second.example.org"),
        (
            {"GITLAB_HOST": "first.example.org", "GITLAB_URI": "second.example.org", "GL_HOST": "third.example.org"},
            "first.example.org",
        ),
    ],
)
def test_public_host_environment_priority(monkeypatch: pytest.MonkeyPatch, variables: dict[str, str], expected: str) -> None:
    for name in ("GITLAB_HOST", "GITLAB_URI", "GL_HOST", "GITLAB_API_HOST", "GLAB_API_PROTOCOL", "API_PROTOCOL"):
        monkeypatch.delenv(name, raising=False)
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    repository = "http://unused.example.org:1234/group/repo"
    environment = forge_cli.glab_environment(repository, prefer_environment=True)
    assert environment["GITLAB_HOST"] == expected
    assert "GITLAB_API_HOST" not in environment
    assert "GLAB_API_PROTOCOL" not in environment
    assert forge_cli.failure_log_commands("gitlab", repository, "9", job=True, prefer_environment=True) == (
        ("glab", "ci", "trace", "9", "--repo", f"https://{expected}/group/repo"),
    )


@pytest.mark.parametrize(
    "repository,host,protocol",
    [
        ("http://git.example.org:40108/group/repo", "git.example.org:40108", "http"),
        ("https://git.example.org/group/repo", "git.example.org", "https"),
        ("ssh://git@git.example.org:2222/group/repo.git", "git.example.org", None),
    ],
)
def test_api_endpoint_distinguishes_http_and_ssh_ports(
    monkeypatch: pytest.MonkeyPatch, repository: str, host: str, protocol: str | None
) -> None:
    for name in ("GITLAB_HOST", "GITLAB_URI", "GL_HOST", "GITLAB_API_HOST", "GLAB_API_PROTOCOL", "API_PROTOCOL"):
        monkeypatch.delenv(name, raising=False)
    environment = forge_cli.glab_environment(repository)
    assert environment["GITLAB_HOST"] == host
    assert environment.get("GITLAB_API_HOST") == (host if protocol else None)
    assert environment.get("GLAB_API_PROTOCOL") == protocol
    assert forge_cli.glab_repository(repository) == f"{protocol or 'https'}://{host}/group/repo"


@pytest.mark.parametrize("shell_host", ["gitlab.example.org", "gitlab.other.example"])
def test_inferred_gitlab_log_guidance_on_windows(monkeypatch: pytest.MonkeyPatch, shell_host: str) -> None:
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setenv("GITLAB_HOST", shell_host)
    monkeypatch.setenv("GLAB_API_PROTOCOL", "http")
    monkeypatch.delenv("GLAB_ENABLE_CI_AUTOLOGIN", raising=False)
    repository = "gitlab.example.org/group/repo"
    action = forge_cli.failure_next_action("gitlab", repository, "24", inferred_host=True)
    assert "`env " not in action
    assert "待機を実行したシェル" in action
    assert action.count('`powershell.exe -NoProfile -Command "') == 2
    assert "pwsh" not in action
    assert "glab 'ci' 'get'" in action
    assert "glab 'ci' 'trace' '<job ID>'" in action
    if shell_host == "gitlab.example.org":
        assert "Remove-Item" not in action
        assert "$env:" not in action
        assert "'http://gitlab.example.org/group/repo'" in action
    else:
        assert "Remove-Item Env:GLAB_API_PROTOCOL -ErrorAction SilentlyContinue" in action
        assert "[Environment]::SetEnvironmentVariable('GITLAB_HOST','gitlab.example.org')" in action
        assert "'https://gitlab.example.org/group/repo'" in action


@pytest.mark.linux_vm
@pytest.mark.skipif(sys.platform != "linux", reason="模擬glabはLinuxのshスクリプト")
def test_inferred_gitlab_child_powershell_inherits_api_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    if shutil.which("pwsh") is None:
        pytest.skip("pwshがインストールされていない")
    hostname = "gitlab.example.org"
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setenv("GITLAB_HOST", hostname)
    monkeypatch.setenv("GITLAB_API_HOST", "custom-api.example:8443")
    monkeypatch.setenv("GLAB_API_PROTOCOL", "http")
    monkeypatch.setenv("GITLAB_TOKEN", "test-token")
    monkeypatch.setenv("GLAB_ENABLE_CI_AUTOLOGIN", "true")
    monkeypatch.setenv("GITLAB_CI", "true")
    monkeypatch.setenv("CI_SERVER_FQDN", "gitlab.other.example")
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    glab = tmp_path / "glab"
    glab.write_text(
        """#!/bin/sh
set -eu
test "$GITLAB_HOST" = gitlab.example.org
test "$GITLAB_API_HOST" = custom-api.example:8443
test "$GLAB_API_PROTOCOL" = http
test "$GITLAB_TOKEN" = test-token
test -z "${GLAB_ENABLE_CI_AUTOLOGIN+x}"
test "$1" = ci
test "$2" = trace
test "$3" = 24
test "$4" = --repo
test "$5" = http://gitlab.example.org/group/repo
printf '%s\\n' 'mock glab ok'
""",
        encoding="utf-8",
    )
    glab.chmod(0o700)
    action = forge_cli.failure_next_action("gitlab", f"{hostname}/group/repo", "24", job=True, inferred_host=True)
    assert "待機を実行したシェル" in action
    assert "custom-api.example:8443" not in action
    assert "test-token" not in action
    prefix = 'powershell.exe -NoProfile -Command "'
    command = next(part for part in action.split("`") if part.startswith(prefix))
    command = "pwsh" + command.removeprefix("powershell.exe")
    assert "Remove-Item Env:GLAB_ENABLE_CI_AUTOLOGIN" in command
    result = subprocess.run(
        ["pwsh", "-NoProfile", "-NonInteractive", "-Command", f"{command}; exit $LASTEXITCODE"],
        timeout=15,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.splitlines() == ["mock glab ok"]


def test_inferred_gitlab_windows_script_shields_arguments_from_parent_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setenv("GITLAB_HOST", "gitlab.example.org")
    monkeypatch.setenv("GLAB_API_PROTOCOL", "https")
    monkeypatch.delenv("GLAB_ENABLE_CI_AUTOLOGIN", raising=False)
    repository = 'gitlab.example.org/group/repo%PATH%!VAR!$HOME"`“”'
    action = forge_cli.failure_next_action("gitlab", repository, "24", job=True, inferred_host=True)
    script = action.split(' -Command "', 1)[1].split('"`', 1)[0]
    assert not any(char in script for char in '"“”$`%!')
    encoded = base64.b64encode(f"https://{repository}".encode()).decode("ascii")
    assert f"FromBase64String('{encoded}')" in script
