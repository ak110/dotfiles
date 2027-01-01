#!/usr/bin/env -S uv run --no-cache --script
# /// script
# requires-python = ">=3.15"
# dependencies = ["psutil==7.2.2"]
# ///
"""約3日前のdotfilesから現行HEADへの実更新経路を隔離環境で検証する。"""

from __future__ import annotations

import argparse
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence

from check_rejection import Check

if __name__ == "__main__":
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "agent-toolkit"))

import psutil  # noqa: E402
from agent_toolkit._common.diagnostic_redaction import redact_secrets  # noqa: E402
from check_update_dotfiles_diagnostics import UpgradeCheckError, update_log_files, verify_update_logs
from check_update_dotfiles_environment import (
    UserEnvironmentRegistry,
    WindowsUserEnvironment,
    isolated_environment,
    leak_message,
    profile_watch_dirs,
    register_upgrade_checkout,
    require_inside,
    restore_and_compare,
    snapshot_profile,
    verify_upgrade_environment,
)

_BRANCH = "upgrade-check"
_AGE_HOURS = 72
_RECENT_DAYS = 7


class UnsafeWindowsUpgradeEnvironment(UpgradeCheckError):
    pass


Runner = Callable[..., subprocess.CompletedProcess[str]]


def _configure_standard_streams() -> None:
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if isinstance(sys.stderr, io.TextIOWrapper):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def run_command(
    arguments: Sequence[str | os.PathLike[str]],
    *,
    cwd: pathlib.Path | None = None,
    env: dict[str, str] | None = None,
    runner: Runner = subprocess.run,
    diagnostic: pathlib.Path | None = None,
) -> subprocess.CompletedProcess[str]:
    command = [os.fspath(argument) for argument in arguments]
    started = time.perf_counter()
    status: int | str = "起動失敗"
    result = None
    if diagnostic is not None:
        diagnostic.write_text(redact_secrets(f"工程開始: {command!r}\n"), encoding="utf-8")
    try:
        result = runner(command, cwd=cwd, env=env, check=False, capture_output=True, text=True, encoding="utf-8")
        status = result.returncode
    except OSError as error:
        raise UpgradeCheckError(
            f"子プロセスを起動できなかった: {command!r}: {error}。"
            "先頭の実行ファイルの導入状況・PATHと作業ディレクトリの権限を修正して検証を再実行する。"
        ) from error
    finally:
        measurement = redact_secrets(
            f"工程計測: 所要={time.perf_counter() - started:.3f}秒 終了状態={status} コマンド={command!r}"
        )
        print(measurement, file=sys.stderr)
        if diagnostic is not None:
            with diagnostic.open("a", encoding="utf-8") as out:
                out.write(f"{measurement}\n")
                if result is not None:
                    out.write(redact_secrets(f"標準出力:\n{result.stdout}\n標準エラー:\n{result.stderr}\n"))
    if result.returncode == 0:
        return result
    if result.stdout:
        sys.stdout.write(redact_secrets(result.stdout))
    if result.stderr:
        sys.stderr.write(redact_secrets(result.stderr))
    raise UpgradeCheckError(
        f"子プロセスが終了コード{result.returncode}で失敗した: {command!r}。"
        "直前の標準出力・標準エラーにあるGit・依存導入・chezmoi適用の問題を解消して検証を再実行する。"
    )


def _git_value(repo: pathlib.Path, *arguments: str, runner: Runner = subprocess.run) -> str:
    value = run_command(("git", "-C", repo, *arguments), runner=runner).stdout.strip()
    if not value:
        raise UpgradeCheckError(
            f"Gitが値を返さなかった: {arguments!r}。git logで対象コミットと履歴を確認し、"
            "浅いクローンならgit fetch --unshallowで履歴を取得して検証を再実行する。"
        )
    return value


def resolve_old_commit(repo: pathlib.Path, current_oid: str, *, runner: Runner = subprocess.run) -> str:
    """更新元にする旧バージョンの公開コミットを、公開履歴の第一親から選ぶ。

    第一親だけをたどるのは、配布されなかった取り込み前のコミットを旧バージョンの候補から除くためである。
    pyfltr: allow-comment(判断の理由)
    """
    timestamp = int(_git_value(repo, "show", "-s", "--format=%ct", current_oid, runner=runner))
    cutoff = timestamp - (_AGE_HOURS * 60 * 60)
    try:
        published = _git_value(repo, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/master^{commit}", runner=runner)
    except UpgradeCheckError as error:
        raise UpgradeCheckError(
            "公開履歴の参照origin/masterを解決できない。"
            "git fetch origin refs/heads/master:refs/remotes/origin/master で取得してから検証を再実行する。"
        ) from error
    return _git_value(repo, "rev-list", "--first-parent", "-1", f"--before=@{cutoff}", published, runner=runner)


def windows_old_commit(repo: pathlib.Path, event: str, branch: str, *, runner: Runner = subprocess.run) -> str:
    """Windowsの検証で更新元にする旧バージョンの公開コミットを選ぶ。

    作業ブランチのプッシュでは、現在のコミットの祖先にある公開済みのバージョンから選ぶ。
    分岐後の公開を取り込んでいない作業ブランチでも検証できるようにするためである。
    pyfltr: allow-comment(判断の理由)
    """
    current = _git_value(repo, "rev-parse", "HEAD", runner=runner)
    published = "refs/remotes/origin/master"
    if event == "push" and branch not in {"develop", "master"} and not branch.startswith(("release/", "ci-candidate/")):
        ancestors = set(_git_value(repo, "rev-list", current, runner=runner).splitlines())
        releases = _git_value(repo, "rev-list", "--first-parent", published, runner=runner).splitlines()
        old = next((oid for oid in releases if oid in ancestors), None)
        if not old:
            raise UpgradeCheckError(
                Check.MISTAKE.explain(
                    "取り込み済みの公開済みのバージョンがない。origin/masterの履歴を取得し、取り込んで再実行する。"
                )
            )
    else:
        timestamp = _git_value(repo, "show", "-s", "--format=%ct", current, runner=runner)
        old = _git_value(repo, "rev-list", "--first-parent", "-1", f"--before=@{timestamp}", published, runner=runner)
    return _git_value(repo, "rev-parse", f"{old}^1", runner=runner) if old == current else old


def require_ancestor(repo: pathlib.Path, old_oid: str, current_oid: str, *, runner: Runner = subprocess.run) -> None:
    """masterのリリースがdevelopへ取り込まれる前のdevelopを更新先にすると、配布物のバージョンが更新元より下がり、
    dotfilesユーザーの更新では起きない降格を検証する。
    2026-12-06には、降格でWindowsの`codex plugin add`が失敗し、原因を取り込み漏れと区別できなかった。
    pyfltr: allow-comment(判断の理由)
    """
    command = ["git", "-C", os.fspath(repo), "merge-base", "--is-ancestor", old_oid, current_oid]
    try:
        result = runner(command, check=False, capture_output=True, text=True, encoding="utf-8")
    except OSError as error:
        raise UpgradeCheckError(
            f"子プロセスを起動できなかった: {command!r}: {error}。Gitの導入状況とPATHを修正して検証を再実行する。"
        ) from error
    if result.returncode == 0:
        return
    if result.returncode == 1:
        raise UpgradeCheckError(
            Check.MISTAKE.explain(
                f"更新元{old_oid}が更新先{current_oid}の祖先ではない。"
                "masterのリリースが更新先のブランチへ取り込まれていないと、配布物のバージョンが更新元より下がる。"
                "リリースの取り込み漏れなら統合先のworktreeで"
                f"atk run-script merge-release -- --target-worktree <統合先> --release-head {old_oid}を実行し、"
                "取り込んだコミットで検証を再実行する。意図した更新元なら更新先の祖先を--old-refへ指定する"
            )
        )
    raise UpgradeCheckError(
        f"更新元と更新先の関係を判定できなかった（終了コード{result.returncode}）: {command!r}: {result.stderr.strip()}。"
        "git logで両コミットが手元にあるかを確かめ、浅いクローンならgit fetch --unshallowで履歴を取得して検証を再実行する。"
    )


def select_old_commit(
    repo: pathlib.Path, current: str, windows_ci: Sequence[str] | None, *, runner: Runner = subprocess.run
) -> str:
    """CIの浅いチェックアウトでは、選ぶのに足りる最近の履歴だけを先に取得する。
    全履歴の取得は、転送が滞ると3分以上かかることがある。 pyfltr: allow-comment(判断の理由)
    """

    def select() -> str:
        old = (
            windows_old_commit(repo, *windows_ci, runner=runner)
            if windows_ci
            else resolve_old_commit(repo, current, runner=runner)
        )
        require_ancestor(repo, old, current, runner=runner)
        return old

    def fetch(*options: str) -> None:
        # 2つの参照を1回で取得すると、チェックアウト済みのコミットの履歴が浅いまま残る。 pyfltr: allow-comment(外部制約)
        for ref in (current, "+refs/heads/master:refs/remotes/origin/master"):
            run_command(("git", "-C", repo, "fetch", "--quiet", "--no-tags", *options, "origin", ref), runner=runner)

    if _git_value(repo, "rev-parse", "--is-shallow-repository", runner=runner) != "true":
        return select()
    since = int(_git_value(repo, "show", "-s", "--format=%ct", current, runner=runner)) - _RECENT_DAYS * 24 * 60 * 60
    try:
        # 期間内のコミットがない参照では、取得自体が失敗する。 pyfltr: allow-comment(外部制約)
        fetch(f"--shallow-since=@{since}")
        return select()
    except UpgradeCheckError as error:
        print(f"最近の履歴では更新元を確かめられないため、全部の履歴を取得する: {error}", file=sys.stderr)
    if _git_value(repo, "rev-parse", "--is-shallow-repository", runner=runner) == "true":
        run_command(("git", "-C", repo, "fetch", "--quiet", "--no-tags", "--unshallow", "origin", current), runner=runner)
    fetch()
    return select()


def old_python_pin(repo: pathlib.Path, old_oid: str, *, runner: Runner = subprocess.run) -> str | None:
    listed = run_command(("git", "-C", repo, "ls-tree", "--name-only", old_oid, "--", ".python-version"), runner=runner)
    if not listed.stdout.strip():
        return None
    return _git_value(repo, "show", f"{old_oid}:.python-version", runner=runner)


def platform_entrypoint(repo: pathlib.Path, platform_name: str) -> list[str]:
    if platform_name == "windows":
        return ["cmd.exe", "/d", "/c", str(repo / "bin" / "update-dotfiles.cmd")]
    if platform_name == "linux":
        return ["bash", str(repo / "bin" / "update-dotfiles")]
    raise UpgradeCheckError(f"未対応のプラットフォームである: {platform_name}")


def verify_updated_oid(actual_oid: str, expected_oid: str) -> None:
    if actual_oid != expected_oid:
        raise UpgradeCheckError(
            Check.MISTAKE.explain(
                f"更新後HEADが現行HEADと一致しない: expected={expected_oid} actual={actual_oid}。"
                "成功として扱わず、git pull工程のログと両コミットIDから原因を調べて直す。"
            )
        )


def create_local_remote(
    source_repo: pathlib.Path,
    bare_repo: pathlib.Path,
    old_oid: str,
    *,
    runner: Runner = subprocess.run,
) -> None:
    run_command(("git", "clone", "--bare", source_repo, bare_repo), runner=runner)
    run_command(("git", "--git-dir", bare_repo, "update-ref", f"refs/heads/{_BRANCH}", old_oid), runner=runner)


def run_upgrade_check(
    source_repo: pathlib.Path,
    platform_name: str,
    *,
    runner: Runner = subprocess.run,
    registry: UserEnvironmentRegistry | None = None,
    profile_env: Mapping[str, str] | None = None,
    keep_verification_root: bool = False,
    old_ref: str | None = None,
    windows_ci: Sequence[str] | None = None,
) -> None:
    r"""`keep_verification_root`は、ジョブ終了時に破棄される使い捨てのCIランナーで検証ルートの削除を省く。
    Windowsでは導入物を含む検証ルートの削除だけで約1分を要するためである。 pyfltr: allow-comment(判断の理由)
    """
    if (platform_name == "windows" or sys.platform == "win32") and not (
        os.environ.get("GITHUB_ACTIONS") == "true"
        and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
        and os.environ.get("RUNNER_OS") == "Windows"
    ):
        raise UnsafeWindowsUpgradeEnvironment(
            Check.DATA.explain(
                "Windowsの更新経路の検証は、HOMEを分けてもWinGetなどのユーザー単位の登録を共有し、実環境を変更し得るため開始しない。"
                "使い捨てのGitHub-hosted Windows CIの update-dotfiles-upgrade (windows) ジョブで実行してください。"
            )
        )
    # 名前解決は親のmiseのshimを返し得るため、このスクリプトを起動したuv本体を環境変数`UV`から取る。
    # uvは0.6.0以降、起動したすべての子プロセスへ`UV`を渡す（https://docs.astral.sh/uv/reference/environment/ ）。
    # pyfltr: allow-comment(外部制約)
    uv_path = os.environ.get("UV")
    if not uv_path:
        raise UpgradeCheckError(
            "環境変数UVが無い。uv run --no-cache --script scripts/check_update_dotfiles_upgrade.py で起動し直す。"
        )
    current_oid = _git_value(source_repo, "rev-parse", "HEAD", runner=runner)
    old_oid = (
        select_old_commit(source_repo, current_oid, windows_ci, runner=runner)
        if old_ref is None
        else _git_value(source_repo, "rev-parse", "--verify", "--end-of-options", f"{old_ref}^{{commit}}", runner=runner)
    )
    if old_oid == current_oid:
        raise UpgradeCheckError(
            Check.MISTAKE.explain(
                "更新元と更新先が同じコミットのため更新を検証できない。更新先より前のコミットを指定してください。"
            )
        )
    require_ancestor(source_repo, old_oid, current_oid, runner=runner)
    print(f"更新検証を開始する: old={old_oid} current={current_oid}")

    if platform_name == "windows" and registry is None:
        registry = WindowsUserEnvironment()
    elif platform_name != "windows":
        registry = None
    watch_dirs = profile_watch_dirs(os.environ if profile_env is None else profile_env, platform_name)
    profile_before = snapshot_profile(watch_dirs)
    saved_registry = registry.read() if registry is not None else None
    try:
        _run_isolated_upgrade(
            source_repo,
            platform_name,
            old_oid,
            current_oid,
            pathlib.Path(uv_path),
            runner=runner,
            keep_verification_root=keep_verification_root,
        )
    except BaseException:
        leaks = restore_and_compare(registry, saved_registry, watch_dirs, profile_before)
        if leaks:
            print(leak_message(leaks), file=sys.stderr)
        raise
    leaks = restore_and_compare(registry, saved_registry, watch_dirs, profile_before)
    if leaks:
        raise UpgradeCheckError(Check.DATA.explain(leak_message(leaks)))


def script_python_requirement(script: pathlib.Path) -> str:
    try:
        text = script.read_text(encoding="utf-8")
        (block,) = re.findall(r"(?m)^# /// script\n((?:^#(?: .*)?\n)+?)^# ///$", text)
        requirement = tomllib.loads("\n".join(line[2:] for line in block.splitlines())).get("requires-python")
    except (OSError, ValueError) as error:
        raise UpgradeCheckError(f"更新スクリプトのPython要件を読めない: {script}。更新を起動しない。") from error
    if not isinstance(requirement, str) or not requirement.strip():
        raise UpgradeCheckError(Check.MISTAKE.explain(f"更新スクリプトのPython要件が無い: {script}。更新を起動しない。"))
    return requirement


def verify_upgrade_inputs(
    root: pathlib.Path,
    checkout: pathlib.Path,
    bare_repo: pathlib.Path,
    env: dict[str, str],
    platform_name: str,
    *,
    runner: Runner,
) -> None:
    checkout = require_inside(root, "checkout", checkout)
    bare_repo = require_inside(root, "検証用の上流", bare_repo)
    config = verify_upgrade_environment(root, env, platform_name)
    try:
        settings = json.loads(config.read_text(encoding="utf-8"))
        registered = json.loads(settings["repositories"])["github.com/ak110/dotfiles"]["path"]
    except (KeyError, OSError, ValueError, TypeError) as error:
        raise UpgradeCheckError(
            Check.DATA.explain(f"検証用のチェックアウト登録を確認できない: {config}。更新を起動しない。")
        ) from error
    if require_inside(root, "チェックアウト登録", registered) != checkout:
        raise UpgradeCheckError(Check.DATA.explain(f"検証用のチェックアウトと登録が一致しない: {config}。更新を起動しない。"))
    branch = run_command(("git", "symbolic-ref", "HEAD"), cwd=checkout, env=env, runner=runner).stdout.strip()
    if branch != f"refs/heads/{_BRANCH}":
        raise UpgradeCheckError(Check.DATA.explain(f"検証用でないGitのブランチ: {branch}。更新を起動しない。"))
    upstream = run_command(
        ("git", "for-each-ref", "--format=%(upstream:remotename) %(upstream:remoteref)", branch),
        cwd=checkout,
        env=env,
        runner=runner,
    ).stdout.strip()
    if upstream != f"origin refs/heads/{_BRANCH}":
        raise UpgradeCheckError(
            Check.DATA.explain(f"検証用でないGitの上流ブランチ: {branch} -> {upstream}。更新を起動しない。")
        )
    for command in (("remote", "get-url", "--all", "origin"), ("remote", "get-url", "--push", "--all", "origin")):
        urls = run_command(("git", *command), cwd=checkout, env=env, runner=runner).stdout.splitlines()
        if len(urls) != 1 or require_inside(root, "Gitの上流", urls[0]) != bare_repo:
            raise UpgradeCheckError(Check.DATA.explain("Gitの上流が検証用の上流と一致しない。更新を起動しない。"))
    uv_name = "uv.exe" if platform_name == "windows" else "uv"
    uv = require_inside(root, "uv", pathlib.Path(env["UV_TOOL_BIN_DIR"]) / uv_name)
    env["UV_MANAGED_PYTHON"] = "1"
    install_dir = require_inside(root, "管理Pythonの導入先", env["UV_PYTHON_INSTALL_DIR"])
    script = require_inside(root, "更新スクリプト", checkout / "libexec" / "update_dotfiles.py")
    requirement = script_python_requirement(script)
    env.pop("UV_PYTHON", None)
    if platform_name == "windows":
        run_command(
            (uv, "python", "install", "--no-bin", "--no-registry", "--", requirement), cwd=checkout, env=env, runner=runner
        )
    python = run_command(
        (uv, "python", "find", "--no-project", "--system", "--", requirement), cwd=checkout, env=env, runner=runner
    ).stdout.strip()
    env["UV_PYTHON"] = str(require_inside(install_dir, "Python", python))


# 単独起動で`agent_toolkit`をインポートせず、`_common/service_distribution.py`の`NAMESPACE_NAME`をコピーする。
# pyfltr: allow-comment(連動先)
_SERVICE_NAMESPACE = re.compile(r"agents-server(?:-(?:standard|elevated))?(?:-isolated-[0-9a-f]{64})?")


def _upgrade_service_processes(root: pathlib.Path) -> tuple[list[psutil.Process], list[psutil.Process]]:
    launchers, services = [], []
    for process in psutil.process_iter():
        try:
            args = process.cmdline()
            if len(args) < 4:
                continue
            target = pathlib.Path(args[-3])
            if target.parts[-3:] != ("agent_toolkit", "_agents_server", "service.py"):
                continue
            directory = pathlib.Path(args[-2])
            if (
                not directory.is_absolute()
                or directory.parent.name != "services"
                or directory.parent.parent.name != "agent-toolkit"
                or not _SERVICE_NAMESPACE.fullmatch(directory.name)
                or not directory.resolve().is_relative_to(root)
            ):
                continue
            if "--agents-service" in args[:-3]:
                launchers.append(process)
            elif len(args) == 4:
                services.append(process)
        except psutil.NoSuchProcess, psutil.AccessDenied:
            continue
    return launchers, services


def _stop_upgrade_services(root: pathlib.Path) -> None:
    root = root.resolve()

    def stop_selected_services(processes: Sequence[psutil.Process]) -> None:
        for process in processes:
            try:
                process.terminate()
            except psutil.NoSuchProcess:
                continue
        _, remaining = psutil.wait_procs(processes, timeout=36)
        if remaining:
            raise UpgradeCheckError(f"管理サービスが終了しません: PID {[p.pid for p in remaining]}")

    launchers, _ = _upgrade_service_processes(root)
    stop_selected_services(launchers)
    _, services = _upgrade_service_processes(root)
    stop_selected_services(services)
    remaining_launchers, remaining_services = _upgrade_service_processes(root)
    if remaining_launchers or remaining_services:
        raise UpgradeCheckError("停止確認時に検証用の管理サービスが残っています")


def _run_isolated_upgrade(
    source_repo: pathlib.Path,
    platform_name: str,
    old_oid: str,
    current_oid: str,
    uv_path: pathlib.Path,
    *,
    runner: Runner,
    keep_verification_root: bool,
) -> None:
    with tempfile.TemporaryDirectory(prefix="update-dotfiles-upgrade-", delete=False) as temp_name:
        if keep_verification_root:
            print(f"検証ルートを削除せずに残す: {temp_name}")
        try:
            _perform_isolated_upgrade(
                source_repo,
                platform_name,
                old_oid,
                current_oid,
                uv_path,
                runner=runner,
                temp_name=temp_name,
                save_initial_diagnostics=keep_verification_root and platform_name == "linux",
            )
        finally:
            original_error = sys.exception()
            try:
                _stop_upgrade_services(pathlib.Path(temp_name))
            except (UpgradeCheckError, OSError, psutil.Error) as error:
                original = f"。元の診断: {original_error}" if original_error is not None else ""
                raise UpgradeCheckError(
                    f"管理サービスの回収に失敗したため検証ルートを保持: {temp_name}: {error}{original}"
                ) from error
            if not keep_verification_root:
                shutil.rmtree(temp_name)


def _perform_isolated_upgrade(
    source_repo: pathlib.Path,
    platform_name: str,
    old_oid: str,
    current_oid: str,
    uv_path: pathlib.Path,
    *,
    runner: Runner,
    temp_name: str,
    save_initial_diagnostics: bool,
) -> None:
    temp_root = pathlib.Path(temp_name)
    bare_repo = temp_root / "remote.git"
    home = temp_root / "home"
    checkout = home / "dotfiles"
    home.mkdir(parents=True)
    create_local_remote(source_repo, bare_repo, old_oid, runner=runner)
    run_command(("git", "clone", "--branch", _BRANCH, bare_repo, checkout), runner=runner)
    env = isolated_environment(home, pathlib.Path(uv_path), platform_name, temp_root)
    verify_upgrade_environment(temp_root.resolve(), env, platform_name)
    # 更新元のロックに対応するwheelがないPythonをuvが選ばないよう、初期適用だけ固定する。
    # pyfltr: allow-comment(判断の理由)
    initial_env = dict(env)
    if (pin := old_python_pin(source_repo, old_oid, runner=runner)) is not None:
        initial_env["UV_PYTHON"] = pin
    initial_apply = ("chezmoi", "init", f"--source={checkout}", "--apply")
    diagnostics = temp_root / "initial-apply"
    if save_initial_diagnostics:
        diagnostics.mkdir()
        (diagnostics / "commits.log").write_text(f"旧バージョン={old_oid}\n更新先={current_oid}\n", encoding="utf-8")

    def apply_old_version(attempt: int) -> None:
        if not save_initial_diagnostics:
            run_command(initial_apply, cwd=checkout, env=initial_env, runner=runner)
            return
        evidence = diagnostics / f"attempt-{attempt}"
        evidence.mkdir()
        try:
            run_command(initial_apply, cwd=checkout, env=initial_env, runner=runner, diagnostic=evidence / "apply.log")
        finally:
            state = home / ".local" / "state" / "agent-toolkit"
            for log in sorted(state.glob("*.log*")):
                if log.suffix != ".lock" and log.is_file() and not log.is_symlink():
                    (evidence / log.name).write_text(
                        redact_secrets(log.read_text(encoding="utf-8", errors="replace")), encoding="utf-8"
                    )

    try:
        apply_old_version(1)
    except UpgradeCheckError as first_error:
        # 更新元の並行起動の競合は検証対象で直せないため、同じ検証ホームで1回だけ再試行する。
        # pyfltr: allow-comment(判断の理由)
        print(
            redact_secrets(
                f"更新元コミット{old_oid}の初期適用に失敗したため、同じコミットで1回だけ再試行する。元の診断: {first_error}"
            ),
            file=sys.stderr,
        )
        try:
            apply_old_version(2)
        except UpgradeCheckError as error:
            old_time = _git_value(source_repo, "show", "-s", "--format=%cI", old_oid, runner=runner)
            raise UpgradeCheckError(
                "更新元の初期適用が1回の再試行でも失敗し、検証対象への更新は未実行である。"
                f"更新元コミット={old_oid}、更新元コミット時刻={old_time}、検証対象コミット={current_oid}。"
                "更新元の不具合が後で修正されている場合、同じ検証対象で再実行しても同じ更新元が選ばれるため解消しない。"
                "更新元から検証対象までのgit logで該当工程の修正コミットを探す。"
                "修正を含む公開コミットを更新元に指定すると、初期適用を再確認できる。"
                "更新元自体の不具合でなければ、子プロセスの出力にある問題を解消して再実行する。"
                f"元の診断: {error}"
            ) from error
    run_command(("git", "--git-dir", bare_repo, "update-ref", f"refs/heads/{_BRANCH}", current_oid), runner=runner)
    verify_upgrade_environment(temp_root.resolve(), env, platform_name)
    register_upgrade_checkout(checkout, env, platform_name)
    verify_upgrade_inputs(temp_root.resolve(), checkout, bare_repo, env, platform_name, runner=runner)
    for log in update_log_files(home):
        log.unlink()
    updated = run_command(platform_entrypoint(checkout, platform_name), cwd=checkout, env=env, runner=runner)
    verify_update_logs(
        home,
        stdout=updated.stdout,
        stderr=updated.stderr,
        platform_name=platform_name,
        unpublished_release_tags=release_tags(source_repo, current_oid, runner=runner),
    )
    actual_oid = _git_value(checkout, "rev-parse", "HEAD", runner=runner)
    verify_updated_oid(actual_oid, current_oid)
    print(f"更新経路を確認した: {old_oid} -> {actual_oid}")


def release_tags(repo: pathlib.Path, current_oid: str, *, runner: Runner = subprocess.run) -> frozenset[str]:
    """検証対象のコミットのランチャーとstatusLineに対応する配布タグを返す。

    配布物はCIの成功後にリリースのワークフローが公開するため、同じCIの検証の時点では存在しない場合がある。
    このタグだけを探して見つからない案内に限り、更新の失敗と区別する。 pyfltr: allow-comment(判断の理由)
    """
    crates = ("atk-launcher", "claude-statusline")
    oids = {crate: _git_value(repo, "rev-parse", f"{current_oid}:rust/{crate}", runner=runner) for crate in crates}
    return frozenset(tag for crate, oid in oids.items() for tag in (f"{crate}-{oid}", f"{crate}-develop-{oid}"))


def main() -> int:
    _configure_standard_streams()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", choices=("linux", "windows"), required=True)
    parser.add_argument("--repo", type=pathlib.Path, default=pathlib.Path.cwd())
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--windows-ci", nargs=2, metavar=("EVENT", "BRANCH"), help="WindowsのCIで更新元を選ぶ")
    source.add_argument("--old-ref", help="更新元のコミット。省略時は更新先の72時間前までにmasterで公開した最新のコミット")
    parser.add_argument(
        "--keep-verification-root",
        action="store_true",
        help="検証ルートを削除せずに終了する。ジョブ終了時に破棄される使い捨てのCIランナーだけで指定する",
    )
    args = parser.parse_args()
    try:
        run_upgrade_check(
            args.repo.resolve(),
            args.platform,
            keep_verification_root=args.keep_verification_root,
            old_ref=args.old_ref,
            windows_ci=args.windows_ci,
        )
    except UnsafeWindowsUpgradeEnvironment as error:
        print(error, file=sys.stderr)
        return 1
    except (OSError, ValueError, UpgradeCheckError) as error:
        old_argument = f' --old-ref "{args.old_ref}"' if args.old_ref is not None else ""
        print(
            f"update-dotfilesの更新経路の検証に失敗した: {redact_secrets(str(error)).removesuffix('。')}。上記の対処を行い、"
            "uv run --no-cache --script scripts/check_update_dotfiles_upgrade.py "
            f'--platform {args.platform} --repo "{args.repo}"{old_argument}'
            "を再実行してください。解消しない場合は、この失敗ログから原因を調べて直してください。",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
