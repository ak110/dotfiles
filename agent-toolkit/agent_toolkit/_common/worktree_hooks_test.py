from __future__ import annotations

import http.client
import http.server
import io
import json
import pathlib
import shlex
import subprocess
import sys
import threading
import time

import pytest

from agent_toolkit._common import worktree_hooks
from agent_toolkit._testing import git_repository, late_descendant


@pytest.mark.windows
@pytest.mark.timeout(60)
def test_project_hook_lifecycle(tmp_path: pathlib.Path) -> None:
    repo = git_repository.init_repository(tmp_path / "repo dir", initial_branch="main", commit_message="基準")
    destination = tmp_path / "hook-worktree"
    captured = tmp_path / "captured.json"
    script = repo / "hook.py"
    script.write_text(
        "import json,pathlib,subprocess,sys,os\n"
        "p=json.load(sys.stdin)\n"
        "assert p['cwd']==os.getcwd()==os.environ['CLAUDE_PROJECT_DIR']\n"
        "pathlib.Path(sys.argv[2]).write_text(json.dumps(p))\n"
        "if p['hook_event_name']=='WorktreeCreate':\n"
        " subprocess.run(['git','worktree','add','--detach',sys.argv[1]],check=True,stdout=sys.stderr)\n"
        " print(sys.argv[1])\n"
        "else:\n"
        " assert p['worktree_path']==sys.argv[1]\n"
        " subprocess.run(['git','worktree','remove',sys.argv[1]],check=True)\n",
        encoding="utf-8",
    )
    command = f'"{sys.executable}" "$CLAUDE_PROJECT_DIR/hook.py" {shlex.join([str(destination), str(captured)])}'
    settings = repo / ".claude/settings.local.json"
    settings.parent.mkdir()
    settings.write_text(
        json.dumps(
            {
                "hooks": {
                    event: [{"hooks": [{"type": "command", "command": command}]}]
                    for event in ("WorktreeCreate", "WorktreeRemove")
                }
            }
        ),
        encoding="utf-8",
    )
    assert worktree_hooks.configured(repo)
    diagnostics = tmp_path / "diagnostics"
    created = worktree_hooks.create(repo, "fixed-name", "owner", diagnostics_directory=diagnostics)
    assert created == destination
    payload = json.loads(captured.read_text(encoding="utf-8"))
    assert payload["name"] == "fixed-name" and payload["session_id"] == "owner"
    worktree_hooks.remove(repo, created, "owner", diagnostics_directory=diagnostics)
    assert not destination.exists()


@pytest.mark.parametrize(
    ("windows", "shell", "bash", "expected"),
    [
        (False, None, None, ["sh", "-c"]),
        (True, None, "bash.exe", ["bash.exe", "-c"]),
        (True, None, None, ["pwsh", "-NoProfile", "-NonInteractive", "-Command"]),
        (True, "powershell", "bash.exe", ["pwsh", "-NoProfile", "-NonInteractive", "-Command"]),
    ],
)
def test_command_hook_uses_the_shell_of_claude_code(
    monkeypatch: pytest.MonkeyPatch, windows: bool, shell: str | None, bash: str | None, expected: list[str]
) -> None:
    monkeypatch.setattr(worktree_hooks, "_git_bash", lambda: bash)
    monkeypatch.setattr(worktree_hooks.shutil, "which", lambda name: name)
    hook = {"command": '"a b" c'} | ({"shell": shell} if shell else {})
    assert worktree_hooks._command_line(hook, pathlib.Path("repo"), windows=windows) == [*expected, '"a b" c']


def test_hook_failure_preserves_diagnostic_and_partial_resource(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / "repo"
    settings = repo / ".claude/settings.local.json"
    settings.parent.mkdir(parents=True)
    partial = tmp_path / "partial"
    argv = [sys.executable, "-c", "import pathlib,sys;pathlib.Path(sys.argv[1]).mkdir();raise SystemExit(3)", str(partial)]
    command = shlex.join(argv)
    settings.write_text(
        json.dumps({"hooks": {"WorktreeCreate": [{"hooks": [{"type": "command", "command": command}]}]}}), encoding="utf-8"
    )
    diagnostics = tmp_path / "diagnostics"
    with pytest.raises(ValueError, match="終了3") as failure:
        worktree_hooks.create(repo, "fixed-name", "owner", diagnostics_directory=diagnostics)
    assert partial.is_dir()
    record_path = diagnostics / "WorktreeCreate-0.json"
    assert str(record_path) in str(failure.value)
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["exit_code"] == 3 and record["input"]["cwd"] == str(repo)
    assert record["input"]["name"] == "fixed-name" and record["input"]["session_id"] == "owner"


@pytest.mark.parametrize("hook_timeout", [3, None])
def test_hook_timeout_takes_precedence_over_caller_timeout(
    tmp_path: pathlib.Path, hook_timeout: int | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, destination = tmp_path / "repo", tmp_path / "created"
    settings = repo / ".claude/settings.local.json"
    settings.parent.mkdir(parents=True)
    release = tmp_path / "hook.release"
    bash = worktree_hooks._git_bash()
    monkeypatch.setattr(worktree_hooks, "_git_bash", lambda: bash)

    class ReadyPopen(subprocess.Popen):
        timed_calls = 0

        def communicate(self, input=None, timeout=None):
            if timeout is not None and not self.timed_calls:
                self.timed_calls += 1
                deadline = time.monotonic() + 30
                while not release.with_suffix(".ready").exists():
                    assert self.poll() is None and time.monotonic() < deadline
                    time.sleep(0.01)
                if timeout == 3:
                    release.touch()
                else:
                    assert timeout == 1
                    timeout = 0.05
            return super().communicate(input, timeout=timeout)

    monkeypatch.setattr(subprocess, "Popen", ReadyPopen)
    # Git Bashは、引数の中で続く2つの`\`を1つにして子へ渡す。 pyfltr: allow-comment(外部制約)
    source = late_descendant.held_source(release).replace("\\\\", "/")
    argv = [
        sys.executable,
        "-c",
        source + "; import sys; pathlib.Path(sys.argv[1]).mkdir(); print(sys.argv[1])",
        str(destination),
    ]
    hook: dict[str, object] = {
        "type": "command",
        "command": shlex.join(argv),
    }
    if hook_timeout is not None:
        hook["timeout"] = hook_timeout
    settings.write_text(json.dumps({"hooks": {"WorktreeCreate": [{"hooks": [hook]}]}}), encoding="utf-8")
    diagnostics = tmp_path / "diagnostics"
    if hook_timeout is None:
        with pytest.raises(ValueError, match="フックが失敗した"):
            worktree_hooks.create(repo, "fixed", "owner", timeout=1, diagnostics_directory=diagnostics)
    else:
        assert worktree_hooks.create(repo, "fixed", "owner", timeout=1, diagnostics_directory=diagnostics) == destination


def test_http_project_hook_lifecycle(tmp_path: pathlib.Path) -> None:
    repo, destination = tmp_path / "repo", tmp_path / "created"
    settings = repo / ".claude/settings.local.json"
    settings.parent.mkdir(parents=True)
    observed = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            observed.append(payload)
            if payload["hook_event_name"] == "WorktreeCreate":
                destination.mkdir()
                body = {"hookSpecificOutput": {"hookEventName": "WorktreeCreate", "worktreePath": str(destination)}}
            else:
                pathlib.Path(payload["worktree_path"]).rmdir()
                body = {}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode("utf-8"))

        def log_message(self, *args: object, **kwargs: object) -> None:
            del args, kwargs

    with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            hook = {"type": "http", "url": f"http://127.0.0.1:{server.server_port}/"}
            settings.write_text(
                json.dumps({"hooks": {event: [{"hooks": [hook]}] for event in ("WorktreeCreate", "WorktreeRemove")}}),
                encoding="utf-8",
            )
            diagnostics = tmp_path / "diagnostics"
            created = worktree_hooks.create(repo, "fixed", "owner", timeout=10, diagnostics_directory=diagnostics)
            assert created == destination
            worktree_hooks.remove(repo, created, "owner", timeout=10, diagnostics_directory=diagnostics)
            assert not destination.exists()
            assert observed[1]["worktree_path"] == str(destination)
        finally:
            server.shutdown()
            thread.join()
        assert not thread.is_alive()


@pytest.mark.parametrize("removes_on_failure", [False, True])
def test_remove_nonzero_uses_resource_presence_and_preserves_diagnostic(
    tmp_path: pathlib.Path, removes_on_failure: bool
) -> None:
    repo = tmp_path / "repo"
    settings = repo / ".claude/settings.local.json"
    settings.parent.mkdir(parents=True)
    destination, permit, calls = tmp_path / "created", tmp_path / "permit", tmp_path / "calls"
    script = tmp_path / "remove.py"
    script.write_text(
        "import json,pathlib,sys\n"
        "p=json.load(sys.stdin)\n"
        "pathlib.Path(sys.argv[1]).open('a').write(p['worktree_path']+'\\n')\n"
        "d=pathlib.Path(p['worktree_path'])\n"
        "if d.exists() and (sys.argv[3]=='remove' or pathlib.Path(sys.argv[2]).exists()): d.rmdir()\n"
        "raise SystemExit(0 if pathlib.Path(sys.argv[2]).exists() else 7)\n",
        encoding="utf-8",
    )
    argv = [sys.executable, str(script), str(calls), str(permit), "remove" if removes_on_failure else "keep"]
    command = shlex.join(argv)
    settings.write_text(
        json.dumps({"hooks": {"WorktreeRemove": [{"hooks": [{"type": "command", "command": command}]}]}}),
        encoding="utf-8",
    )
    diagnostics = tmp_path / "diagnostics"
    worktree_hooks.remove(repo, destination, "owner", diagnostics_directory=diagnostics)
    assert not calls.exists() and not diagnostics.exists()
    destination.mkdir()
    if removes_on_failure:
        worktree_hooks.remove(repo, destination, "owner", diagnostics_directory=diagnostics)
    else:
        with pytest.raises(ValueError, match="終了7"):
            worktree_hooks.remove(repo, destination, "owner", diagnostics_directory=diagnostics)
    assert destination.exists() is (not removes_on_failure)
    failed = json.loads((diagnostics / "WorktreeRemove-0.json").read_text(encoding="utf-8"))
    assert failed["exit_code"] == 7 and failed["error"]
    permit.touch()
    worktree_hooks.remove(repo, destination, "owner", diagnostics_directory=tmp_path / "retry")
    assert not destination.exists()
    assert calls.read_text(encoding="utf-8").splitlines() == [str(destination)] * (1 if removes_on_failure else 2)
    assert (tmp_path / "retry").exists() is (not removes_on_failure)


@pytest.mark.parametrize(
    "response_body",
    [
        [],
        None,
        "text",
        {"hookSpecificOutput": []},
        {"hookSpecificOutput": {"hookEventName": "WorktreeCreate", "worktreePath": 1}},
    ],
)
def test_invalid_http_response_preserves_error_and_partial_resource(tmp_path: pathlib.Path, response_body: object) -> None:
    repo, destination = tmp_path / "repo", tmp_path / "partial"
    settings = repo / ".claude/settings.local.json"
    settings.parent.mkdir(parents=True)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            destination.mkdir()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(response_body).encode("utf-8"))

        def log_message(self, *args: object, **kwargs: object) -> None:
            del args, kwargs

    with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            hook = {"type": "http", "url": f"http://127.0.0.1:{server.server_port}/"}
            settings.write_text(json.dumps({"hooks": {"WorktreeCreate": [{"hooks": [hook]}]}}), encoding="utf-8")
            diagnostics = tmp_path / "diagnostics"
            with pytest.raises(ValueError, match="HTTPフック") as failure:
                worktree_hooks.create(repo, "fixed", "owner", timeout=10, diagnostics_directory=diagnostics)
            evidence = diagnostics / "WorktreeCreate-0.json"
            assert str(evidence) in str(failure.value) and destination.is_dir()
            observed = json.loads(evidence.read_text(encoding="utf-8"))
            assert observed["error"] and json.loads(observed["stdout"]) == response_body
        finally:
            server.shutdown()
            thread.join()
        assert not thread.is_alive()


def test_truncated_http_response_is_recorded_as_hook_failure(tmp_path: pathlib.Path) -> None:
    repo, destination = tmp_path / "repo", tmp_path / "partial"
    settings = repo / ".claude/settings.local.json"
    settings.parent.mkdir(parents=True)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            destination.mkdir()
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b'{"hookSpecificOutput"')
            self.wfile.flush()
            self.close_connection = True

        def log_message(self, *args: object, **kwargs: object) -> None:
            del args, kwargs

    with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            hook = {"type": "http", "url": f"http://127.0.0.1:{server.server_port}/"}
            settings.write_text(json.dumps({"hooks": {"WorktreeCreate": [{"hooks": [hook]}]}}), encoding="utf-8")
            diagnostics = tmp_path / "diagnostics"
            with pytest.raises(ValueError, match="途中資源を保持した") as failure:
                worktree_hooks.create(repo, "fixed", "owner", timeout=10, diagnostics_directory=diagnostics)
            evidence = diagnostics / "WorktreeCreate-0.json"
            assert isinstance(failure.value.__cause__, http.client.IncompleteRead)
            assert str(evidence) in str(failure.value) and destination.is_dir()
            assert "IncompleteRead" in json.loads(evidence.read_text(encoding="utf-8"))["error"]
        finally:
            server.shutdown()
            thread.join()
        assert not thread.is_alive()


def test_diagnostic_redacts_command_response_without_changing_result(tmp_path, monkeypatch):
    monkeypatch.setattr(worktree_hooks, "_git_bash", lambda: None)
    monkeypatch.setattr(worktree_hooks, "_hooks", lambda *_args: [{"type": "command", "command": "unused", "_environment": {}}])
    monkeypatch.setattr(
        worktree_hooks.process_tree,
        "run_with_timeout",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 0, b"password=fake-output\n", b"E401 token=fake-stderr\n"),
    )
    diagnostics = tmp_path / "diagnostics"
    with pytest.raises(ValueError, match="ディレクトリ"):
        worktree_hooks.create(tmp_path, "fixed", "owner", 1, diagnostics_directory=diagnostics)
    saved = json.loads((diagnostics / "WorktreeCreate-0.json").read_text(encoding="utf-8"))
    assert "fake-output" not in saved["stdout"] and "fake-stderr" not in saved["stderr"]
    assert saved["exit_code"] == 0 and "E401" in saved["stderr"]


@pytest.mark.parametrize("kind", ["http", "exception"])
def test_diagnostic_redacts_http_and_exception(tmp_path, monkeypatch, kind):
    hook = {"type": "http", "url": "http://127.0.0.1/", "_environment": {}}
    monkeypatch.setattr(worktree_hooks, "_hooks", lambda *_args: [hook])

    def response(*_args, **_kwargs):
        if kind == "exception":
            raise OSError("E503 password=fake-exception")
        return io.BytesIO(b'{"token":"fake-response"}')

    monkeypatch.setattr(worktree_hooks.urllib.request, "urlopen", response)
    diagnostics = tmp_path / "diagnostics"
    if kind == "exception":
        with pytest.raises(ValueError, match="E503"):
            worktree_hooks.create(tmp_path, "fixed", "owner", 1, diagnostics_directory=diagnostics)
    else:
        with pytest.raises(ValueError):
            worktree_hooks.create(tmp_path, "fixed", "owner", 1, diagnostics_directory=diagnostics)
    saved = (diagnostics / "WorktreeCreate-0.json").read_text(encoding="utf-8")
    assert "fake-response" not in saved and "fake-exception" not in saved


def _configure(path: pathlib.Path, event: str, hook: dict[str, object], **settings: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"hooks": {event: [{"hooks": [hook]}]}, **settings}), encoding="utf-8")


@pytest.mark.windows
def test_command_with_args_runs_without_a_shell(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / "repo dir"
    source = (
        "import json,pathlib,sys\n"
        "p=json.load(sys.stdin)\n"
        "assert sys.argv[1:]==['a b','$HOME']\n"
        "d=pathlib.Path(p.get('worktree_path') or 'made').resolve()\n"
        "d.mkdir() if p['hook_event_name']=='WorktreeCreate' else d.rmdir()\n"
        "print(d)\n"
    )
    hook: dict[str, object] = {
        "type": "command",
        "command": sys.executable,
        "args": ["${CLAUDE_PROJECT_DIR}/hook.py", "a b", "$HOME"],
        "shell": "powershell",
    }
    _configure(repo / ".claude/settings.json", "WorktreeCreate", hook)
    _configure(repo / ".claude/settings.local.json", "WorktreeRemove", hook)
    (repo / "hook.py").write_text(source, encoding="utf-8")
    created = worktree_hooks.create(repo, "fixed", "owner", diagnostics_directory=tmp_path / "diagnostics")
    assert created == (repo / "made").resolve()
    worktree_hooks.remove(repo, created, "owner", diagnostics_directory=tmp_path / "diagnostics")
    assert not created.exists()


def test_http_headers_expand_only_allowed_variables(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MY_TOKEN", "value")
    monkeypatch.setenv("OTHER", "hidden")
    sent = {}

    def respond(request, **_kwargs):
        sent.update(request.header_items())
        return io.BytesIO(json.dumps({"hookSpecificOutput": {"hookEventName": "WorktreeCreate", "worktreePath": "."}}).encode())

    monkeypatch.setattr(worktree_hooks.urllib.request, "urlopen", respond)
    headers = {"X-Plain": "Bearer $MY_TOKEN", "X-Braced": "Bearer ${MY_TOKEN}", "X-Other": "Bearer ${OTHER}$OTHER"}
    hook: dict[str, object] = {"type": "http", "url": "http://127.0.0.1/", "headers": headers, "allowedEnvVars": ["MY_TOKEN"]}
    _configure(tmp_path / ".claude/settings.json", "WorktreeCreate", hook)
    worktree_hooks.create(tmp_path, "fixed", "owner", diagnostics_directory=tmp_path / "diagnostics")
    assert (sent["X-plain"], sent["X-braced"], sent["X-other"]) == ("Bearer value", "Bearer value", "Bearer ")


@pytest.mark.parametrize(("shared", "local", "expected"), [(True, None, False), (True, False, True), (False, True, False)])
def test_disabled_hooks_follow_settings_precedence(
    tmp_path: pathlib.Path, shared: bool, local: bool | None, expected: bool
) -> None:
    hook: dict[str, object] = {"type": "command", "command": "unused"}
    _configure(tmp_path / ".claude/settings.json", "WorktreeCreate", hook, disableAllHooks=shared)
    if local is not None:
        (tmp_path / ".claude/settings.local.json").write_text(json.dumps({"disableAllHooks": local}), encoding="utf-8")
    assert worktree_hooks.configured(tmp_path) is expected
