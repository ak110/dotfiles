import http.server
import importlib.metadata
import json
import os
import pathlib
import re
import shutil
import socketserver
import subprocess
import sys
import threading
import typing

import pytest
from agent_toolkit._common import process_tree

from pytools._internal import codex_plugin_manifests

REPO_ROOT = pathlib.Path(__file__).resolve().parent
INSTALL_SH = REPO_ROOT / "install.sh"
_INSTALL_TIMEOUT_SECONDS = 240
_FAKE_COMMANDS = ("claude", "agy", "herdr", "codex", "npm", "mise", "systemctl")


def _run_install_sh(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    with process_tree.process_scope(
        ["bash", str(INSTALL_SH)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=_INSTALL_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            remaining = [process_tree.describe(child) for child in process_tree.collect_descendants(process.pid)]
            failure = process_tree.stop_owned_process(process, context="install_sh_test")
            try:
                stdout, stderr = process.communicate(timeout=5 if failure is not None else None)
            except subprocess.TimeoutExpired:
                stdout, stderr = "", ""
            pytest.fail(
                f"install.shが{_INSTALL_TIMEOUT_SECONDS}秒で終わらなかった。"
                "標準出力の最後の行が完了した工程、残っていたプロセスが止まった工程の手掛かりである。"
                "\n残っていたプロセス:\n"
                + ("\n".join(remaining) or "（なし）")
                + f"\n標準出力末尾: {stdout[-2500:]}\n標準エラー末尾: {stderr[-2500:]}"
                + ("" if failure is None else f"\n回収できなかったプロセス: {failure.residual}")
            )
    assert process.returncode is not None
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)


@pytest.mark.cpu_limit(
    4.73,
    reason=(
        "CI 45649246608の初回・再試行は本体と全ワーカーが最大1.581秒未満、後始末が3.255〜3.599秒。"
        "後始末は従来の全体上限6.23秒だけで判定する"
    ),
    call_limit=1.59,
)
@pytest.mark.skipif(shutil.which("chezmoi") is None, reason="chezmoi未インストール")
@pytest.mark.timeout(300)
@pytest.mark.usefixtures("share_package_caches")
def test_install_sh_deploys_distribution(tmp_path: pathlib.Path):
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    fake_dotfiles = fake_home / "dotfiles"
    _copy_repo(REPO_ROOT, fake_dotfiles)
    _disable_codex_cli_setup(fake_dotfiles)
    _init_repo_with_all_files(fake_dotfiles)

    chezmoi_bin = shutil.which("chezmoi")
    assert chezmoi_bin is not None
    local_bin = fake_home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    isolated_path = f"{local_bin}:/usr/bin:/bin:/usr/local/bin"
    uv_bin = _usable_uv_binary(fake_home, isolated_path)
    uv_cache_dir = os.environ["UV_CACHE_DIR"]
    assert pathlib.Path(uv_cache_dir).is_absolute()
    shutil.copy2(chezmoi_bin, local_bin / "chezmoi")
    shutil.copy2(uv_bin, local_bin / "uv")

    shutil.copy2(uv_bin.with_name("uvx"), local_bin / "uvx")
    # `install.sh`の最初の`uv run --python 3.15`は、Pythonがなければ取得する。`UV_PYTHON`を渡すこの試験では取得が
    # 起きず、起動確認の`uv python find 3.15`は`UV_PYTHON`を見ない。 pyfltr: allow-comment(外部制約)
    (local_bin / "python3.15").symlink_to(pathlib.Path(sys.executable).resolve())
    _write_fake_claude(local_bin / "claude", fake_dotfiles)
    _write_fake_cli(local_bin / "agy")
    _write_fake_cli(local_bin / "herdr")
    _write_fake_codex(local_bin / "codex", fake_home, fake_dotfiles)
    _write_fake_npm(local_bin / "npm")
    _write_fake_mise(local_bin / "mise")
    _write_fake_systemctl(local_bin / "systemctl")
    fakes = {path: path.read_bytes() for path in map(local_bin.joinpath, _FAKE_COMMANDS)}

    constraints = tmp_path / "constraints.txt"
    versions = _write_locked_constraints(constraints, uv_bin)

    mirror_base = tmp_path / "git-mirrors"
    tpm_sha = _make_git_mirror(mirror_base, "tmux-plugins/tpm.git", tag=None)
    catppuccin_sha = _make_git_mirror(mirror_base, "catppuccin/tmux.git", tag="v2.3.0")
    tmux_cpu_sha = _make_git_mirror(mirror_base, "tmux-plugins/tmux-cpu.git", tag=None)

    class _Server(socketserver.TCPServer):
        allow_reuse_address = True

    with _Server(("127.0.0.1", 0), _QuietHandler) as httpd:
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            env = {
                "HOME": str(fake_home),
                "PATH": isolated_path,
                "LANG": "C.UTF-8",
                "UV_CACHE_DIR": uv_cache_dir,
                "UV_PYTHON": sys.executable,
                "UV_CONSTRAINT": str(constraints),
                "DOTFILES_TMUX_PLUGIN_ORIGIN_BASE": f"file://{mirror_base}",
                "DOTFILES_STATUSLINE_DOWNLOAD_URL": f"http://127.0.0.1:{port}/binary",
                **_external_reachability_env(),
            }
            completed = _run_install_sh(env)
        finally:
            httpd.shutdown()
            thread.join()

    stdout_log = tmp_path / "install-sh.stdout.log"
    stderr_log = tmp_path / "install-sh.stderr.log"
    stdout_log.write_text(completed.stdout, encoding="utf-8")
    stderr_log.write_text(completed.stderr, encoding="utf-8")
    assert completed.returncode == 0, (
        f"install.shが終了コード{completed.returncode}で失敗した。"
        f"\n標準出力末尾: {completed.stdout[-2500:]}\n標準エラー末尾: {completed.stderr[-2500:]}"
    )

    replaced = [path.name for path, content in fakes.items() if path.read_bytes() != content]
    assert not replaced, f"偽の実行ファイルを、外部から取得した本物が置き換えた: {replaced}"

    rules_dir = fake_home / ".claude" / "rules"
    assert (rules_dir / "agent-toolkit-personal" / "myprojects-common.md").exists(), (
        f"個人の規範がClaude Codeへつながっていない（install.shの出力: {stdout_log} / {stderr_log}）"
    )
    assert "# myprojects-common.md" in (fake_home / ".codex" / "AGENTS.md").read_text(encoding="utf-8")
    assert (fake_home / ".claude" / "skills" / "operate-ak110-projects" / "SKILL.md").exists()
    assert not (rules_dir / "agent-toolkit").exists(), "廃止した常時規範の配布先が作られた"

    installed = _tool_versions(fake_home)
    assert "claude-agent-sdk" in installed, "pytoolsの依存が導入されていない"
    unlocked = {name: version for name, version in installed.items() if versions.get(name, version) != version}
    assert not unlocked, f"uv.lockと違うバージョンを取得した: {unlocked}"

    plugins_dir = fake_home / ".tmux" / "plugins"
    assert (plugins_dir / "tpm").is_dir(), "tpmが導入されていない"
    assert _rev_parse_head(plugins_dir / "tpm") == tpm_sha, "tpmのクローン内容がミラーと一致しない"
    assert (plugins_dir / "tmux").is_dir(), "catppuccin/tmuxが導入されていない"
    assert _rev_parse_head(plugins_dir / "tmux") == catppuccin_sha, "catppuccin/tmuxのタグ指定クローン内容がミラーと一致しない"
    assert (plugins_dir / "tmux-cpu").is_dir(), "tmux-cpuが導入されていない"
    assert _rev_parse_head(plugins_dir / "tmux-cpu") == tmux_cpu_sha, "tmux-cpuのクローン内容がミラーと一致しない"
    assert (fake_home / ".local" / "bin" / "claude-statusline").read_bytes() == _FAKE_BINARY, (
        "claude-statuslineバイナリが配置されていない"
    )


def _write_locked_constraints(path: pathlib.Path, uv: pathlib.Path) -> dict[str, str]:
    """`uv tool install`は`uv.lock`を使わず、公開直後の大きな配布物の取得で時間切れになる。 pyfltr: allow-comment(外部制約)"""
    argv = [str(uv), "export", "--frozen", "--no-dev", "--no-hashes", "--no-emit-project", "--no-annotate", "--no-header"]
    text = subprocess.run(argv, cwd=REPO_ROOT, check=True, capture_output=True, text=True).stdout
    path.write_text(text, encoding="utf-8")
    pins = (line.partition(";")[0].strip().partition("==") for line in text.splitlines())
    return {name: version for name, separator, version in pins if separator}


def _tool_versions(home: pathlib.Path) -> dict[str, str]:
    paths = [str(path) for path in (home / ".local" / "share" / "uv" / "tools").glob("*/lib/python*/site-packages")]
    found = importlib.metadata.distributions(path=paths)
    return {re.sub(r"[-_.]+", "-", item.metadata["Name"]).lower(): item.version for item in found}


def _copy_repo(src: pathlib.Path, dst: pathlib.Path) -> None:
    """無視対象（仮想環境、検査のキャッシュ、`.claude/worktrees`配下の作業ツリーなど）まで複製すると、開発中の作業ツリー
    では数GBのコピーで所要とCPU上限を超え、CIの新しいチェックアウトとも条件が変わる。 pyfltr: allow-comment(判断の理由)
    """
    listed = subprocess.run(
        ["git", "-C", str(src), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        check=True,
        capture_output=True,
    ).stdout
    for name in sorted(set(os.fsdecode(listed).split("\0")) - {""}):
        if name.endswith("_test.py"):
            continue
        source = src / name

        if not source.is_symlink() and not source.exists():
            continue
        target = dst / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target, follow_symlinks=False)


def _usable_uv_binary(home: pathlib.Path, isolated_path: str) -> pathlib.Path:
    env = {"HOME": str(home), "PATH": isolated_path, "LANG": "C.UTF-8"}
    for directory in os.get_exec_path():
        candidate = (pathlib.Path(directory) / "uv").absolute()
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            continue
        try:
            result = subprocess.run([str(candidate), "--version"], env=env, capture_output=True, text=True, check=False)
        except OSError:
            continue
        if result.returncode == 0 and result.stdout.startswith("uv "):
            return candidate
    raise AssertionError("隔離HOMEで起動できるuv実行ファイルが見つからない")


def _disable_codex_cli_setup(repo: pathlib.Path) -> None:
    module = repo / "pytools" / "_internal" / "setup_codex_cli.py"
    module.write_text(
        '"""install.sh統合テスト用のCodex CLI導入スタブ。"""\n\n'
        "from pytools._internal import post_apply_outcome\n\n\n"
        "def run() -> post_apply_outcome.PostApplyOutcome:\n"
        '    """外部取得を行わず未変更として返す。"""\n'
        "    return post_apply_outcome.PostApplyOutcome()\n\n\n"
        "update = run\n\n\n"
        "def is_installed() -> bool:\n"
        '    """導入済みとして返す。"""\n'
        "    return True\n\n\n"
        "is_usable = is_installed\n",
        encoding="utf-8",
    )


def _write_fake_cli(path: pathlib.Path) -> None:
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)


def _write_fake_claude(path: pathlib.Path, fake_dotfiles: pathlib.Path) -> None:
    """`pytools/_internal/install_claude_plugins.py`は、導入後の一覧にないプラグインを工程の失敗にする。 pyfltr: allow-comment(連動先)"""
    catalog = json.loads((fake_dotfiles / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    payload = json.dumps(
        [{"id": f"{item['name']}@ak110-dotfiles", "scope": "user", "version": item["version"]} for item in catalog["plugins"]]
    )
    path.write_text(
        f"#!/bin/sh\nif [ \"$1 $2\" = 'plugin list' ]; then\n    printf '%s\\n' '{payload}'\nfi\nexit 0\n", encoding="utf-8"
    )
    path.chmod(0o755)


def _write_fake_codex(path: pathlib.Path, fake_home: pathlib.Path, fake_dotfiles: pathlib.Path) -> None:
    installed: list[dict[str, object]] = []
    for name in ("agent-basics", "agent-toolkit"):
        plugin_manifest = fake_dotfiles / name / ".codex-plugin" / "plugin.json"
        version = codex_plugin_manifests.codex_version(json.loads(plugin_manifest.read_text(encoding="utf-8"))["version"])
        plugin_root = fake_home / ".codex" / "plugins" / "cache" / "ak110-dotfiles" / name / version
        plugin_root.parent.mkdir(parents=True)
        plugin_root.symlink_to(fake_dotfiles / name, target_is_directory=True)
        installed.append({"pluginId": f"{name}@ak110-dotfiles", "enabled": True, "version": version})
    payload = json.dumps({"installed": installed})
    path.write_text(f"#!/bin/sh\nprintf '%s\\n' '{payload}'\n", encoding="utf-8")
    path.chmod(0o755)


def _write_fake_npm(path: pathlib.Path) -> None:
    path.write_text(
        '#!/bin/sh\nif [ "$1" = "prefix" ]; then\n    printf "%s\\n" "$HOME/.local"\nfi\nexit 0\n',
        encoding="utf-8",
    )
    path.chmod(0o755)


def _write_fake_mise(path: pathlib.Path) -> None:
    """更新の処理は、バージョンを読めないか公開中の最新より古い`mise`を、公式のインストーラーで置き換える。 pyfltr: allow-comment(連動先)"""
    path.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        "--version) echo '9999.1.1 linux-x64 (9999-01-01)' ;;\n"
        """ls) printf '%s\\n' '{"node":[{"version":"lts"}]}' ;;\n"""
        "esac\n",
        encoding="utf-8",
    )
    path.chmod(0o755)


def _write_fake_systemctl(path: pathlib.Path) -> None:
    path.write_text(
        '#!/bin/sh\nif [ "$2" = "show" ]; then\n    printf "ActiveState=active\\nNRestarts=0\\n"\nfi\nexit 0\n',
        encoding="utf-8",
    )
    path.chmod(0o755)


def _make_git_mirror(base: pathlib.Path, rel_path: str, *, tag: str | None) -> str:
    repo = base / rel_path
    repo.mkdir(parents=True)
    (repo / "README.md").write_text("stub\n", encoding="utf-8")
    _init_repo_with_all_files(repo)
    if tag:
        subprocess.run(["git", "-C", str(repo), "tag", tag], check=True)
    return _rev_parse_head(repo)


def _init_repo_with_all_files(repo: pathlib.Path) -> None:
    subprocess.run(["git", "init", "--initial-branch=master", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "test"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "--all"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "stub"], check=True, capture_output=True)


def _external_reachability_env() -> dict[str, str]:
    keys = ("http_proxy", "https_proxy", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")
    return {key: os.environ[key] for key in keys if key in os.environ}


def _rev_parse_head(repo: pathlib.Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()


_FAKE_BINARY = b"\x7fELF\x02\x01\x01FAKE_STATUSLINE_BINARY"


class _QuietHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 -- http.serverが呼ぶメソッド名の命名規約
        payload = _FAKE_BINARY
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        del args, kwargs


@pytest.mark.skipif(sys.platform != "linux", reason="Linuxの初期導入")
@pytest.mark.parametrize(
    ("listed", "list_status", "copy_status"),
    [(False, 42, 0), (True, 42, 0), (True, 0, 43), (False, 0, 0), (True, 0, 0)],
)
def test_backup_before_apply(tmp_path: pathlib.Path, listed: bool, list_status: int, copy_status: int) -> None:
    (tmp_path / "dotfiles").mkdir()
    (tmp_path / ".config-file").write_bytes(b"original")
    commands = tmp_path / ".local/bin"
    commands.mkdir(parents=True)
    output = "echo .config-file" if listed else ":"
    managed = f'if [ "$1" = managed ]; then {output}; exit {list_status}; fi\n[ "$1" = init ] && touch "$HOME/applied"'
    scripts = {"uv": "echo full", "chezmoi": managed}
    if copy_status:
        scripts["cp"] = f"exit {copy_status}"
    for name, body in scripts.items():
        script = commands / name
        script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        script.chmod(0o755)
    result = _run_install_sh({**os.environ, "HOME": str(tmp_path)})
    assert result.returncode == (list_status or copy_status), result.stderr
    assert (tmp_path / "applied").exists() == (result.returncode == 0)
    if listed and not result.returncode:
        (backup,) = (tmp_path / ".dotfiles-backup").glob("*/.config-file")
        assert backup.read_bytes() == b"original"
