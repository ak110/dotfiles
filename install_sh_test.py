"""install.sh のテスト。

隔離 `$HOME` に現在のリポジトリを複製して install.sh を実行し、chezmoi による
デプロイが行われることを検証する。隔離の対象は `$HOME` と `PATH` であり、外部到達性は
遮断しない。install.sh 配下の `uv tool install` は PyPI へ到達できる状態を保つ。
ただし、公開されたばかりの大きなパッケージの取得で時間切れになるのを防ぐため、依存は `uv.lock` の版に固定する。
uvのキャッシュと検証用Pythonは親環境から再利用し、外部到達性設定（プロキシ変数）も引き継ぐ。

到達先を差し替えられる分岐は、次の手段で実 GitHub・実 HTTP への接続を置き換える。

- git clone 分岐は事前に `$FAKE_HOME/dotfiles` を用意して回避
- chezmoi ダウンロード分岐はシステムの chezmoi バイナリを `$FAKE_HOME/.local/bin/`
  にコピーして回避
- Claude Codeとnpmの導入分岐は成功する代替実行ファイルを`$FAKE_HOME/.local/bin/`に配置して回避
- Codex CLIの導入分岐は複製したリポジトリ内の導入モジュールをテスト用実装へ置き換えて回避
- miseのツールチェーン導入は隔離HOME内の代替miseで模擬し、規範配置の検査を維持する
- systemd user managerは隔離HOME内の代替systemctlで模擬する

pyfltr: allow-comment
"""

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

REPO_ROOT = pathlib.Path(__file__).resolve().parent
INSTALL_SH = REPO_ROOT / "install.sh"
# 導入処理の内側の時間上限（秒）。pytest-timeout（300秒）より先に打ち切り、
# 止まった工程を特定できる出力と残存プロセスを記録してから失敗させる。通常の所要は十数秒である。
_INSTALL_TIMEOUT_SECONDS = 240


def _run_install_sh(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """install.shを実行し、内側の時間上限に達したら止まった工程の手掛かりを含めて試験を失敗させる。

    pytest-timeoutの打ち切りでは導入処理の出力と配下のプロセスが失われ、どの工程で止まったかを特定できない。
    共通の停止処理の前に、配下のプロセスのPIDと、取得できた場合は名前を記録する。  pyfltr: allow-comment
    """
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
    """install.sh が chezmoi で配布物を配置し、個人用の規範を ~/.claude/rules/ に置く。"""
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    # 1. リポジトリを fake_home/dotfiles に複製（git clone 分岐を回避）
    fake_dotfiles = fake_home / "dotfiles"
    _copy_repo(REPO_ROOT, fake_dotfiles)
    _disable_codex_cli_setup(fake_dotfiles)
    _init_repo_with_all_files(fake_dotfiles)

    # 2. システムの chezmoi と uv を fake_home/.local/bin に配置（ダウンロード分岐を回避）。
    # uv は run_after_post-apply.sh.tmpl が `uv tool install` で dotfiles-post-apply を導入する際に必要だが、
    # 実インストール先（例: ~/.local/bin）が /usr/bin・/bin・/usr/local/bin のいずれにも無い環境では
    # 後続のPATHへ解決されず、pytools導入とルール配布が無言でスキップされる。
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
    _write_fake_cli(local_bin / "claude")
    # 実配布物の取得は速度依存で上限を超えうるため導入済み相当とし、導入経路は個別試験で確かめる  pyfltr: allow-comment
    _write_fake_cli(local_bin / "agy")
    _write_fake_cli(local_bin / "herdr")
    _write_fake_codex(local_bin / "codex", fake_home, fake_dotfiles)
    _write_fake_npm(local_bin / "npm")
    _write_fake_mise(local_bin / "mise")
    _write_fake_systemctl(local_bin / "systemctl")

    constraints = tmp_path / "constraints.txt"
    versions = _write_locked_constraints(constraints, uv_bin)

    # 3. tmuxプラグインのclone元をローカルミラーへ差し替える（実GitHubへの接続を置き換える）。
    # 戻り値のコミットSHAは末尾のアサーションで実際のclone結果と一致するか確かめる。
    mirror_base = tmp_path / "git-mirrors"
    tpm_sha = _make_git_mirror(mirror_base, "tmux-plugins/tpm.git", tag=None)
    catppuccin_sha = _make_git_mirror(mirror_base, "catppuccin/tmux.git", tag="v2.3.0")
    tmux_cpu_sha = _make_git_mirror(mirror_base, "tmux-plugins/tmux-cpu.git", tag=None)

    class _Server(socketserver.TCPServer):
        allow_reuse_address = True

    with _Server(("127.0.0.1", 0), _QuietHandler) as httpd:
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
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

    # install.shは配下の一部失敗を縮退して終了コード0で終わるため、
    # 終了コードと後段のassertの双方で原因の段を特定できるよう実行時の出力を保存する。
    stdout_log = tmp_path / "install-sh.stdout.log"
    stderr_log = tmp_path / "install-sh.stderr.log"
    stdout_log.write_text(completed.stdout, encoding="utf-8")
    stderr_log.write_text(completed.stderr, encoding="utf-8")
    assert completed.returncode == 0, (
        f"install.shが終了コード{completed.returncode}で失敗した。"
        f"\n標準出力末尾: {completed.stdout[-2500:]}\n標準エラー末尾: {completed.stderr[-2500:]}"
    )

    # 5. 個人用の規範がchezmoiで配置され、agent-toolkitの常時規範は配置されないこと。
    # agent-toolkitの規範は入口のスキル`atk-mode`と手順書が持つ。
    rules_dir = fake_home / ".claude" / "rules"
    assert (rules_dir / "myprojects-common.md").exists(), (
        f"myprojects-common.md が chezmoi でデプロイされていない（install.shの出力: {stdout_log} / {stderr_log}）"
    )
    assert not (rules_dir / "agent-toolkit").exists(), "廃止した常時規範の配布先が作られた"

    installed = _tool_versions(fake_home)
    assert "claude-agent-sdk" in installed, "pytoolsの依存が導入されていない"
    unlocked = {name: version for name, version in installed.items() if versions.get(name, version) != version}
    assert not unlocked, f"uv.lockと違う版を取得した: {unlocked}"

    plugins_dir = fake_home / ".tmux" / "plugins"
    assert (plugins_dir / "tpm").is_dir(), "tpmが導入されていない"
    assert _rev_parse_head(plugins_dir / "tpm") == tpm_sha, "tpmのclone内容がミラーと一致しない"
    assert (plugins_dir / "tmux").is_dir(), "catppuccin/tmuxが導入されていない"
    assert _rev_parse_head(plugins_dir / "tmux") == catppuccin_sha, "catppuccin/tmuxのタグ指定clone内容がミラーと一致しない"
    assert (plugins_dir / "tmux-cpu").is_dir(), "tmux-cpuが導入されていない"
    assert _rev_parse_head(plugins_dir / "tmux-cpu") == tmux_cpu_sha, "tmux-cpuのclone内容がミラーと一致しない"
    assert (fake_home / ".local" / "bin" / "claude-statusline").read_bytes() == _FAKE_BINARY, (
        "claude-statuslineバイナリが配置されていない"
    )


def _write_locked_constraints(path: pathlib.Path, uv: pathlib.Path) -> dict[str, str]:
    """`uv.lock`の版だけを許す制約を書き、名前と版の対応を返す。  pyfltr: allow-comment"""
    argv = [str(uv), "export", "--frozen", "--no-dev", "--no-hashes", "--no-emit-project", "--no-annotate", "--no-header"]
    text = subprocess.run(argv, cwd=REPO_ROOT, check=True, capture_output=True, text=True).stdout
    path.write_text(text, encoding="utf-8")
    pins = (line.partition(";")[0].strip().partition("==") for line in text.splitlines())
    return {name: version for name, separator, version in pins if separator}


def _tool_versions(home: pathlib.Path) -> dict[str, str]:
    """隔離したHOMEの`uv tool`の環境に入ったパッケージの名前と版を返す。  pyfltr: allow-comment"""
    paths = [str(path) for path in (home / ".local" / "share" / "uv" / "tools").glob("*/lib/python*/site-packages")]
    found = importlib.metadata.distributions(path=paths)
    return {re.sub(r"[-_.]+", "-", item.metadata["Name"]).lower(): item.version for item in found}


def _copy_repo(src: pathlib.Path, dst: pathlib.Path) -> None:
    """追跡・非無視ファイルのうち、導入時に使わないテストモジュールを除いて複製する。  pyfltr: allow-comment

    無視対象（仮想環境、検査のキャッシュ、`.claude/worktrees`配下の作業ツリーなど）まで複製すると、
    開発中の作業ツリーでは数GBのコピーで所要とCPU上限を超え、CIの新しいcheckoutとも条件が変わる。
    テストモジュールはCodex向け投影でも複製されるため、隔離領域に持ち込まない。
    `.git`は大きいため複製せず、配布物の生成に要るcommitは`_init_repo_with_all_files`で作る。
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
    """隔離インストールで外部取得を避けるためCodex CLI導入をテスト用実装へ置き換える。"""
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


def _write_fake_codex(path: pathlib.Path, fake_home: pathlib.Path, fake_dotfiles: pathlib.Path) -> None:
    """有効なagent-toolkitを返すCodex CLI代替実行ファイルを配置する。"""
    plugin_manifest = fake_dotfiles / "agent-toolkit" / ".codex-plugin" / "plugin.json"
    version = json.loads(plugin_manifest.read_text(encoding="utf-8"))["version"]
    plugin_root = fake_home / ".codex" / "plugins" / "cache" / "ak110-dotfiles" / "agent-toolkit" / version
    plugin_root.parent.mkdir(parents=True)
    plugin_root.symlink_to(fake_dotfiles / "agent-toolkit", target_is_directory=True)
    payload = json.dumps(
        {
            "installed": [
                {
                    "pluginId": "agent-toolkit@ak110-dotfiles",
                    "enabled": True,
                    "version": version,
                }
            ]
        }
    )
    path.write_text(f"#!/bin/sh\nprintf '%s\\n' '{payload}'\n", encoding="utf-8")
    path.chmod(0o755)


def _write_fake_npm(path: pathlib.Path) -> None:
    """Codexのglobal導入先を隔離HOMEへ向けるnpm代替実行ファイルを配置する。"""
    path.write_text(
        '#!/bin/sh\nif [ "$1" = "prefix" ]; then\n    printf "%s\\n" "$HOME/.local"\nfi\nexit 0\n',
        encoding="utf-8",
    )
    path.chmod(0o755)


def _write_fake_mise(path: pathlib.Path) -> None:
    path.write_text(
        '#!/bin/sh\nif [ "$1" = "ls" ]; then\n    printf \'%s\\n\' \'{"node":[{"version":"lts"}]}\'\nfi\nexit 0\n',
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
    """`base/rel_path`へ最小構成のgitリポジトリを作成し、コミットSHAを返す。

    戻り値は`setup_tmux_plugins`経由でcloneされた配置先が同一コミットを指すことを
    検証する際に比べる値として使う（ディレクトリの存在確認だけでは
    clone失敗を見逃すため、実際のコミット内容一致まで確認する）。
    """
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
    """親環境にある外部到達性設定だけを取り出して返す。

    install.sh配下の`uv tool install`はPyPIへの接続を要する場合があるため、
    プロキシ経由でのみ外部へ接続できるホストでは、プロキシ設定を引き継ぐ。
    存在しない変数は追加しないため、直接到達できるホストへ渡す環境は変わらない。
    HOMEやXDG_*を含む親環境全体は引き継がない（隔離の漏れが実HOMEへの書き込みとして現れるため）。
    """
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
