"""Claude Codeクラウド向けセットアップスクリプトの公開契約を検証する。

取得元はローカルのbareリポジトリ、`uv`は呼び出しを記録するstubに置き換え、隔離した取得先と依存領域で実行する。
"""

import os
import pathlib
import stat
import subprocess
import sys

from agent_toolkit._testing.git_repository import commit_all, init_bare_repository, init_repository, run_git

_SCRIPT = pathlib.Path(__file__).resolve().parent / "install-claude-cloud.sh"


def _origin(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    bare = init_bare_repository(tmp_path / "origin.git", initial_branch="master")
    work = init_repository(
        tmp_path / "work",
        initial_branch="master",
        origin=str(bare),
        files={"agent-toolkit/scripts/launch.py": "# v1\n"},
        commit_message="初版",
    )
    run_git(work, "push", "--quiet", "origin", "master")
    return bare, work


def _uv_stub(tmp_path: pathlib.Path, *, exit_code: int = 0) -> pathlib.Path:
    """引数と`AGENT_TOOLKIT_RUNTIME_DATA`を記録して指定の終了コードで終わる`uv`を置いたディレクトリを返す。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub = bin_dir / "uv"
    stub.write_text(
        f'#!/bin/sh\nprintf \'%s|%s\\n\' "$AGENT_TOOLKIT_RUNTIME_DATA" "$*" >> "{tmp_path / "uv.log"}"\nexit {exit_code}\n',
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    return bin_dir


def _run(
    tmp_path: pathlib.Path, bare: pathlib.Path, bin_dir: pathlib.Path, *, path: str | None = None
) -> subprocess.CompletedProcess[str]:
    env = {
        "HOME": str(tmp_path / "home"),
        "PATH": path if path is not None else f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "DOTFILES_REPO_URL": f"file://{bare}",
        "DOTFILES_BRANCH": "master",
        "AGENT_TOOLKIT_CLOUD_SRC": str(tmp_path / "src"),
        "AGENT_TOOLKIT_RUNTIME_DATA": str(tmp_path / "data"),
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    return subprocess.run(["/bin/bash", str(_SCRIPT)], env=env, capture_output=True, text=True, check=False, timeout=120)


def test_first_run_clones_and_prepares(tmp_path: pathlib.Path) -> None:
    bare, _work = _origin(tmp_path)
    result = _run(tmp_path, bare, _uv_stub(tmp_path))

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "src" / "agent-toolkit" / "scripts" / "launch.py").read_text(encoding="utf-8") == "# v1\n"
    log = (tmp_path / "uv.log").read_text(encoding="utf-8").splitlines()
    launcher = tmp_path / "src" / "agent-toolkit" / "scripts" / "launch.py"
    assert log == [
        f"{tmp_path / 'data'}|run --no-cache "
        "--no-config --no-project --python 3.15 python "
        f"{launcher} --prepare-if-missing agent_toolkit/agents_server_mcp.py --check-dependencies"
    ]
    lines = result.stdout.splitlines()
    assert lines[-2:] == [
        f"CLAUDE_CODE_PLUGIN_DIRS={tmp_path / 'src' / 'agent-toolkit'}",
        f"AGENT_TOOLKIT_RUNTIME_DATA={tmp_path / 'data'}",
    ]


def test_rerun_updates_existing_checkout(tmp_path: pathlib.Path) -> None:
    bare, work = _origin(tmp_path)
    bin_dir = _uv_stub(tmp_path)
    assert _run(tmp_path, bare, bin_dir).returncode == 0
    (work / "agent-toolkit" / "scripts" / "launch.py").write_text("# v2\n", encoding="utf-8")
    commit_all(work, "更新")
    run_git(work, "push", "--quiet", "origin", "master")

    result = _run(tmp_path, bare, bin_dir)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "src" / "agent-toolkit" / "scripts" / "launch.py").read_text(encoding="utf-8") == "# v2\n"
    assert len((tmp_path / "uv.log").read_text(encoding="utf-8").splitlines()) == 2


def test_failures_report_stage(tmp_path: pathlib.Path) -> None:
    """gitの不在、取得の失敗、依存準備の失敗は、失敗した段と確認事項を標準エラーへ出力して非0で終わる。"""
    bare, _work = _origin(tmp_path)
    bin_dir = _uv_stub(tmp_path)

    missing_git = _run(tmp_path, bare, bin_dir, path=str(bin_dir))
    assert missing_git.returncode == 1
    assert "gitが見つかりません" in missing_git.stderr

    unreachable = _run(tmp_path, tmp_path / "missing.git", bin_dir)
    assert unreachable.returncode == 1
    assert "cloneできませんでした" in unreachable.stderr
    assert not (tmp_path / "uv.log").exists()

    failing_bin = _uv_stub(tmp_path / "failing", exit_code=3)
    dependency = _run(tmp_path, bare, failing_bin)
    assert dependency.returncode == 1
    assert "依存を準備できませんでした" in dependency.stderr
    assert "CLAUDE_CODE_PLUGIN_DIRS=" not in dependency.stdout


def test_guide_pipe_form_passes_custom_locations_to_script(tmp_path: pathlib.Path) -> None:
    bare, _work = _origin(tmp_path)
    bin_dir = _uv_stub(tmp_path)
    source = tmp_path / "custom-src"
    data = tmp_path / "custom-data"
    command = f'cat "$1" | AGENT_TOOLKIT_CLOUD_SRC="{source}" AGENT_TOOLKIT_RUNTIME_DATA="{data}" bash'
    env = {
        "HOME": str(tmp_path / "home"),
        "PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "DOTFILES_REPO_URL": f"file://{bare}",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    result = subprocess.run(
        ["/bin/bash", "-c", command, "pipe", str(_SCRIPT)], env=env, capture_output=True, text=True, check=False, timeout=120
    )

    assert result.returncode == 0, result.stderr
    assert (source / "agent-toolkit" / "scripts" / "launch.py").is_file()
    assert result.stdout.splitlines()[-2:] == [
        f"CLAUDE_CODE_PLUGIN_DIRS={source / 'agent-toolkit'}",
        f"AGENT_TOOLKIT_RUNTIME_DATA={data}",
    ]
    assert (tmp_path / "uv.log").read_text(encoding="utf-8").startswith(f"{data}|")


def _old_git_stubs(tmp_path: pathlib.Path) -> pathlib.Path:
    """版だけ2.43.0と答えるgitと、必ず失敗するcurlを置く。  pyfltr: allow-comment"""
    bin_dir = _uv_stub(tmp_path)
    for name, body in {
        "git": 'if [ "$1" = version ]; then echo "git version 2.43.0"; else exec /usr/bin/git "$@"; fi',
        "curl": f'echo "$*" >> "{tmp_path / "curl.log"}"; exit 22',
    }.items():
        (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    return bin_dir


def test_old_git_is_reported_and_setup_continues_when_update_fails(tmp_path: pathlib.Path) -> None:
    bare, _work = _origin(tmp_path)
    result = _run(tmp_path, bare, _old_git_stubs(tmp_path))

    assert result.returncode == 0, result.stderr
    assert "2.43.0は2.47より古い" in result.stdout
    assert "git 2.43.0のまま続ける" in result.stderr
    assert "keyserver.ubuntu.com" in (tmp_path / "curl.log").read_text(encoding="utf-8")


def test_new_git_is_not_updated(tmp_path: pathlib.Path) -> None:
    bare, _work = _origin(tmp_path)
    bin_dir = _old_git_stubs(tmp_path)
    git = bin_dir / "git"
    git.write_text(git.read_text(encoding="utf-8").replace("2.43.0", "2.47.0"), encoding="utf-8")
    result = _run(tmp_path, bare, bin_dir)

    assert result.returncode == 0, result.stderr
    assert "gitの更新" not in result.stdout
    assert not (tmp_path / "curl.log").exists()


def test_setup_starts_dependency_sync_in_a_fresh_environment(tmp_path: pathlib.Path) -> None:
    """依存がない環境で、実物の`launch.py`が依存の同期を始めるところまで通す。  pyfltr: allow-comment"""
    bare, _work = _origin(tmp_path)
    bin_dir = _uv_stub(tmp_path)
    launcher = _SCRIPT.parent / "agent-toolkit" / "scripts" / "launch.py"
    (bin_dir / "uv").write_text(
        "#!/bin/bash\n"
        f'echo "$1" >> "{tmp_path / "uv.log"}"\n'
        '[ "$1" = run ] || exit 3\n'
        "while [[ $1 != */launch.py ]]; do shift; done\n"
        f'exec "{sys.executable}" "{launcher}" "${{@:2}}"\n',
        encoding="utf-8",
    )
    result = _run(tmp_path, bare, bin_dir)

    assert (tmp_path / "uv.log").read_text(encoding="utf-8").split() == ["run", "sync"], result.stderr
    assert result.returncode == 1
    assert "依存を準備できませんでした" in result.stderr
