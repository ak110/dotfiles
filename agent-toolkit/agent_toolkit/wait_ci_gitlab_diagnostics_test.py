import json
import pathlib
import subprocess

import pytest

from agent_toolkit import wait_ci
from agent_toolkit._atk import wait_ci_gitlab_diagnostics, wait_ci_polling
from agent_toolkit._atk.wait_ci_records import FollowTarget, GitLabNotFound
from agent_toolkit._common import json_command

_REPO = "https://lab.example.test:9443/team/project"
_AUTHORITY = "lab.example.test:9443"
_SHA = "a" * 40


@pytest.mark.parametrize(
    ("registered", "expected", "mismatch"),
    [
        ({"lab.example.test": _AUTHORITY}, "--repo lab.example.test/team/project", True),
        ({"other.example.test": "other.example.test:9443"}, None, True),
        ({"lab.example.test": _AUTHORITY, "again.example.test": _AUTHORITY}, None, True),
        ({_AUTHORITY: _AUTHORITY}, None, False),
        (None, None, False),
    ],
)
def test_gitlab_404_baseline_diagnostic(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    registered: dict[str, str] | None,
    expected: str | None,
    mismatch: bool,
) -> None:
    calls = _setup_fake_glab(tmp_path, monkeypatch, registered, code=1, stderr=b"ERROR 404 Not Found.\n")
    args = _args("--write-baseline", str(tmp_path / "baseline.json"))
    assert wait_ci.main(args) == wait_ci.EXIT_GH_ERROR
    assert calls == ["pipelines", "config"]
    err = capsys.readouterr().err
    assert ("はglabの登録ホスト名と一致しない" in err) == mismatch
    assert (" と指定して再実行" in err) == (expected is not None)
    if expected is not None:
        assert expected in err
    assert "secret-fixture" not in err
    assert not (tmp_path / "baseline.json").exists()


@pytest.mark.parametrize("failure_at", ["pipelines", "jobs", "pinned"])
def test_gitlab_404_reaches_terminal_wait_diagnostic(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure_at: str,
) -> None:
    calls = _setup_fake_glab(
        tmp_path,
        monkeypatch,
        {"lab.example.test": _AUTHORITY},
        code=1,
        stderr=b"HTTP 404: Project Not Found",
        failure_at=failure_at,
    )
    mode = ("--pipeline-id", "1") if failure_at == "pinned" else ()
    args = _args("--wait-sha", _SHA, "--poll-interval", "0.001", "--registration-grace", "0.05", *mode)
    assert wait_ci.main(args) == wait_ci.EXIT_GH_ERROR
    assert calls[-1] == "config"
    assert calls.count("config") == 1
    assert failure_at in calls[:-1]
    assert "--repo lab.example.test/team/project" in capsys.readouterr().err


@pytest.mark.parametrize(("code", "stderr"), [(0, b""), (1, b"HTTP 403: Forbidden")])
def test_explicit_gitlab_token_keeps_ordinary_route(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], code: int, stderr: bytes
) -> None:
    calls = _setup_fake_glab(tmp_path, monkeypatch, {}, code=code, stderr=stderr)
    result = wait_ci.main(_args("--write-baseline", str(tmp_path / "baseline.json")))
    assert result == (wait_ci.EXIT_GH_ERROR if code else wait_ci.EXIT_SUCCESS)
    assert calls == ["pipelines"]
    err = capsys.readouterr().err
    assert "はglabの登録ホスト名と一致しない" not in err
    assert "secret-fixture" not in err


def test_override_does_not_suggest_another_host(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _setup_fake_glab(tmp_path, monkeypatch, {"lab.example.test": _AUTHORITY}, code=1, stderr=b"HTTP 404")
    monkeypatch.setenv("GITLAB_API_HOST", "other.example.test:9443")
    assert wait_ci.main(_args("--write-baseline", str(tmp_path / "baseline.json"))) == wait_ci.EXIT_GH_ERROR
    assert calls == ["pipelines"]
    err = capsys.readouterr().err
    assert "glabの登録ホストと一致するか" in err
    assert "--repo lab.example.test/team/project" not in err


def test_follow_grace_keeps_gitlab_404_diagnostic(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _setup_fake_glab(tmp_path, monkeypatch, {"lab.example.test": _AUTHORITY}, code=1, stderr=b"HTTP 404")
    now = 0.0

    def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    def fail(_sha):
        raise GitLabNotFound("glab api: HTTP 404")

    assert (
        wait_ci_polling._follow_cancelled(
            _SHA,
            5,
            1,
            1,
            sleep_fn=sleep,
            now_fn=lambda: now,
            run_list_fn=fail,
            job_list_fn=lambda _run: [],
            follow_target_fn=lambda _sha: FollowTarget("descendant", ("b" * 40,)),
            forge="gitlab",
            repository=_REPO,
            excluded_ids=frozenset(),
            reported=set(),
            save=None,
        )
        == wait_ci.EXIT_GH_ERROR
    )
    captured = capsys.readouterr()
    assert "登録猶予が経過" in captured.err
    assert "--repo lab.example.test/team/project" in captured.err
    assert calls == ["config"]


@pytest.mark.parametrize("record_option", ["--baseline", "--failure-record"])
def test_gitlab_404_preserves_fixed_record_binding(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    record_option: str,
) -> None:
    calls = _setup_fake_glab(tmp_path, monkeypatch, {"lab.example.test": _AUTHORITY}, code=1, stderr=b"HTTP 404")
    record = tmp_path / "existing.json"
    original = json.dumps(
        {
            "version": 2,
            "forge": "gitlab",
            "repository": _REPO,
            "ref": "main",
            "source_ref": "main",
            "sha": _SHA,
            "run_ids": [],
        }
    ).encode()
    record.write_bytes(original)
    mode = ("--wait-sha", _SHA) if record_option == "--failure-record" else ()
    args = _args(record_option, str(record), "--poll-interval", "0.001", "--registration-grace", "0.05", *mode)
    assert wait_ci.main(args) == wait_ci.EXIT_GH_ERROR
    err = capsys.readouterr().err
    assert "API接続先が一致する登録ホスト名は `lab.example.test`" in err
    assert "既存の待機記録では `--repo` を差し替えられない" in err
    assert "--repo lab.example.test/team/project" not in err
    assert calls.count("config") == 1
    previous = calls[:]
    args[1] = "lab.example.test/team/project"
    assert wait_ci.main(args) == wait_ci.EXIT_GH_ERROR
    assert calls == previous
    assert record.read_bytes() == original
    assert "baseline" in capsys.readouterr().err
    assert wait_ci.main(_args("--write-baseline", str(tmp_path / "new.json"))) == wait_ci.EXIT_GH_ERROR
    assert "--repo lab.example.test/team/project" in capsys.readouterr().err


def _args(*mode: str) -> list[str]:
    source = [] if "--wait-sha" in mode else ["--sha", _SHA]
    return ["--repo", _REPO, "--forge", "gitlab", "--ref", "main", "--source-ref", "main", *source, *mode]


def _setup_fake_glab(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    registered: dict[str, str] | None,
    *,
    code: int,
    stderr: bytes,
    failure_at: str = "pipelines",
) -> list[str]:
    config = tmp_path / "config.yml"
    if registered is not None:
        config.write_text(
            "hosts:\n"
            + "".join(f"  {key}:\n    api_host: {value}\n    token: secret-fixture\n" for key, value in registered.items()),
            encoding="utf-8",
        )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITLAB_TOKEN", "secret-fixture")
    monkeypatch.delenv("GITLAB_API_HOST", raising=False)
    calls: list[str] = []

    def forge(command, **options):
        assert command[0] == "glab"
        env = options["env"]
        assert env["GITLAB_HOST"] == env["GITLAB_API_HOST"] == _AUTHORITY
        assert env["GITLAB_TOKEN"] == "secret-fixture"
        if any("/jobs?" in arg for arg in command):
            calls.append("jobs")
            return subprocess.CompletedProcess(command, code, b"[]", stderr)
        if any(arg.endswith("/pipelines/1") for arg in command):
            calls.append("pinned")
            return subprocess.CompletedProcess(command, code, b"[]", stderr)
        if command[1:3] == ["ci", "list"] or any("/pipelines?" in arg for arg in command):
            calls.append("pipelines")
            if failure_at == "jobs":
                pipelines = [{"id": 1, "sha": _SHA, "ref": "main", "status": "running"}]
                return subprocess.CompletedProcess(command, 0, json.dumps(pipelines).encode(), b"")
            return subprocess.CompletedProcess(command, code, b"[]", stderr)
        assert any("/ci/lint?" in arg for arg in command), command
        calls.append("lint")
        return subprocess.CompletedProcess(command, 0, b'{"valid":true}', b"")

    def path(command, **_options):
        assert command == ["glab", "config", "path"]
        calls.append("config")
        return subprocess.CompletedProcess(command, 0, (str(config) + "\n").encode(), b"")

    monkeypatch.setattr(json_command.subprocess, "run", forge)
    monkeypatch.setattr(wait_ci_gitlab_diagnostics.process_tree, "run_with_timeout", path)
    return calls
