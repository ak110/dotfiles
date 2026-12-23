"""隔離したGitとループバックで、実CLIが起動する版照合の子を確かめる。 pyfltr: allow-comment"""

import json
import os
import pathlib
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from agent_toolkit._atk.loop import dotfiles_update
from agent_toolkit._testing import git_repository as git


def test_candidate_runs_real_version_child(tmp_path: pathlib.Path) -> None:
    bare = git.init_bare_repository(tmp_path / "origin.git", initial_branch="master")
    repo = git.init_repository(
        tmp_path / "selected-checkout",
        initial_branch="master",
        origin=str(bare),
        files={"libexec/update_dotfiles.py": "", "marker": "first"},
        commit_message="first",
    )
    other = git.init_repository(
        tmp_path / "dotfiles",
        initial_branch="master",
        files={"libexec/update_dotfiles.py": "", "other": "unrelated"},
        commit_message="separate HOME checkout",
    )
    head_other = git.git_output(other, "rev-parse", "HEAD")
    older = git.git_output(repo, "rev-parse", "HEAD")
    (repo / "marker").write_text("second", encoding="utf-8")
    published = git.commit_all(repo, "second")
    git.run_git(repo, "push", "-u", "origin", "master")

    def identity(revision: str | None) -> bytes:
        return json.dumps({"revision": revision}).encode()

    # 版を返せない応答は、取り直しの回数だけ同じものを返す。  # pyfltr: allow-comment
    unusable = [
        (identity(None), 0),
        (f'{{"revision": "{published}", "revision": "{older}"}}'.encode(), 0),
        (identity(older) + b" " * 4096, 0),
        (identity(older), 1),
    ]
    attempts = dotfiles_update._VERSION_ATTEMPTS  # noqa: SLF001
    responses = [(identity(published), 0), (identity(older), 0), *(item for item in unusable for _ in range(attempts))]
    expected = len(responses)
    paths: list[str] = []

    class Identity(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            paths.append(self.path)
            payload, missing = responses.pop(0)
            self.send_response(200)
            close_framed = len(paths) == 1
            if not close_framed:
                self.send_header("Content-Length", str(len(payload) + missing))
            self.end_headers()
            self.wfile.write(payload)

    environment = dict(os.environ)
    environment.pop("PYTHONPATH", None)
    environment.update(
        USERPROFILE=str(tmp_path),
        HOME=str(tmp_path),
        AGENT_TOOLKIT_STORAGE_ROOT=str(tmp_path / "state"),
        AGENT_TOOLKIT_PRIVATE_NOTES=str(tmp_path / "private-notes"),
        AGENT_TOOLKIT_DISABLE_BACKGROUND_SYNC="1",
        AGENT_TOOLKIT_CONFIG_SERVE_INSTALLED="true",
        AGENT_TOOLKIT_SERVE_HOST="127.0.0.1",
        PYTHONDONTWRITEBYTECODE="1",
    )
    (tmp_path / "private-notes").mkdir()
    toolkit = pathlib.Path(dotfiles_update.__file__).resolve().parents[3]
    invoke = (
        "import pathlib,sys; sys.path.insert(0,sys.argv[1]); "
        "from agent_toolkit._atk.loop import dotfiles_update; dotfiles_update._VERSION_RETRY_SECONDS = 0; "
        "from agent_toolkit import atk; atk.main(sys.argv[3:], home=pathlib.Path(sys.argv[2]))"
    )
    args = [
        sys.executable,
        "-I",
        "-c",
        invoke,
        str(toolkit),
        str(tmp_path),
        "wi",
        "process-loop",
        "dotfiles-candidate",
        "--repo",
        str(repo),
        "--no-fetch",
        "--json",
    ]

    with HTTPServer(("127.0.0.1", 0), Identity) as server:
        environment["AGENT_TOOLKIT_SERVE_PORT"] = str(server.server_port)
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            for status, reason in [
                ("up_to_date", ""),
                ("update", ""),
                *[("update", "atk serveの稼働中の版を取得できない")] * 4,
            ]:
                result = subprocess.run(
                    args, cwd=repo, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=45, check=False
                )
                assert result.returncode == 0, (result.stdout, result.stderr)
                data = json.loads(result.stdout)
                assert data["status"] == status, data
                assert data["candidate"] == published
                assert data["branch"] == "master"
                assert reason in data["reason"] and (bool(data["reason"]) or not reason)
                assert bool(reason) or status == "up_to_date" or not data["reason"]
        finally:
            server.shutdown()
            worker.join()
            assert not worker.is_alive()
    assert paths == ["/api/runtime-identity"] * expected
    assert git.git_output(repo, "rev-parse", "HEAD") == published
    assert not git.git_output(repo, "status", "--porcelain")
    assert git.git_output(other, "rev-parse", "HEAD") == head_other
    assert not git.git_output(other, "status", "--porcelain")
