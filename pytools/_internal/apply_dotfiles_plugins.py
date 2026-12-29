import logging
import shutil
import subprocess
import time
from pathlib import Path

import platformdirs

from pytools._internal import common, connect_personal_norms, log_format, plugin_warmup, post_apply_outcome

logger = logging.getLogger(__name__)

_APPLY_STAGE_TIMEOUT = 300.0
_APPLY_COMMAND_TIMEOUT = 180.0


def run() -> post_apply_outcome.PostApplyOutcome:
    deadline = time.monotonic() + _APPLY_STAGE_TIMEOUT
    root = common.find_dotfiles_root()
    if root is None:
        return _outcome(False, [], ["dotfilesのルートを解決できません"])
    plugins_root = root / "plugins"
    if not plugins_root.exists():
        return post_apply_outcome.PostApplyOutcome()
    plugins = sorted((path for path in plugins_root.iterdir() if path.is_dir()), key=lambda path: path.name)
    if not plugins:
        return post_apply_outcome.PostApplyOutcome()
    chezmoi = shutil.which("chezmoi")
    uv = common.resolve_uv_path()
    if chezmoi is None or uv is None:
        return post_apply_outcome.PostApplyOutcome(
            notices=(
                post_apply_outcome.PostApplyNotice(
                    "dotfilesプラグインをスキップしました。chezmoiとuvを導入してupdate-dotfilesを再実行してください。"
                ),
            ),
        )
    notices: list[post_apply_outcome.PostApplyNotice] = []
    failures: list[str] = []
    main_paths = (
        _managed(chezmoi, root, [], deadline=deadline)
        if any((path / ".chezmoi-source").is_dir() for path in plugins)
        else set()
    )
    if main_paths is None:
        return _outcome(False, notices, ["本体のchezmoi managedに失敗しました"])
    state_root = Path(platformdirs.user_state_dir("dotfiles", appauthor=False)) / "plugins"
    changed = False
    for plugin in plugins:
        if time.monotonic() >= deadline:
            failures.append(f"{plugin.name}以降: プラグイン反映が{_APPLY_STAGE_TIMEOUT:g}秒の上限に達しました")
            break
        try:
            changed = (
                _apply_plugin(plugin, chezmoi, uv, state_root, main_paths, notices, failures, deadline=deadline) or changed
            )
        except OSError as error:
            failures.append(f"{plugin.name}: {error}")
    return _outcome(changed, notices, failures)


def _apply_plugin(
    plugin: Path,
    chezmoi: str,
    uv: Path,
    state_root: Path,
    main_paths: set[str],
    notices: list[post_apply_outcome.PostApplyNotice],
    failures: list[str],
    *,
    deadline: float,
) -> bool:
    if (plugin / ".git").exists():
        remaining = _command_deadline(deadline) - time.monotonic()
        result = (
            common.run_subprocess(["git", "ls-files", "--unmerged"], cwd=plugin, timeout=remaining) if remaining > 0 else None
        )
        if result is None or result.returncode:
            failures.append(f"{plugin.name}: Gitの競合を確認できません: {common.format_cli_error(result)}")
            return False
        if result.stdout:
            failures.append(f"{plugin.name}: Gitの競合を解消するまで配布を見送ります")
            return False
    source = plugin / ".chezmoi-source"
    changed = False
    if source.is_dir():
        state = state_root / plugin.name / "chezmoistate.boltdb"
        state.parent.mkdir(parents=True, exist_ok=True)
        state_args = [f"--persistent-state={state}"]
        paths = _managed(chezmoi, source, state_args, deadline=deadline)
        if paths is None:
            failures.append(f"{plugin.name}: chezmoi managedに失敗しました")
            return False
        for target in sorted(main_paths & paths):
            notices.append(
                post_apply_outcome.PostApplyNotice(
                    f"dotfilesプラグイン {plugin.name} が本体の配布先 {target} を上書きします。"
                    "プラグインの内容を使う場合は対応不要です。重なりを解消する場合はプラグインの配布物を変更してください。"
                )
            )
        connect_personal_norms.release_skill_links(paths)
        if not _execute(
            plugin, "apply", [chezmoi, "apply", "--force", f"--source={source}", *state_args], failures, deadline=deadline
        ):
            return False
        changed = True
    script = plugin / "post_apply.py"
    if script.is_file():
        argv = [str(uv), "run", "--no-project", "--script", str(script)]
        changed = _execute(plugin, "post_apply.py", argv, failures, deadline=deadline) or changed
    return changed


def _managed(chezmoi: str, source: Path, state_args: list[str], *, deadline: float) -> set[str] | None:
    remaining = _command_deadline(deadline) - time.monotonic()
    if remaining <= 0:
        return None
    result = common.run_subprocess(
        [
            chezmoi,
            "managed",
            "--path-style=absolute",
            "--include=files,symlinks",
            "--nul-path-separator",
            f"--source={source}",
            *state_args,
        ],
        timeout=remaining,
    )
    if result is None or result.returncode != 0:
        logger.error("chezmoi managed (%s): %s", source, common.format_cli_error(result))
        return None
    return set(result.stdout.split("\0")) - {""}


def _command_deadline(deadline: float) -> float:
    return min(deadline, time.monotonic() + _APPLY_COMMAND_TIMEOUT)


def _execute(plugin: Path, operation: str, argv: list[str], failures: list[str], *, deadline: float) -> bool:
    def run(remaining: float) -> subprocess.CompletedProcess[str] | None:
        return common.run_subprocess(argv, cwd=plugin, env_overrides={"PYTHONIOENCODING": "utf-8:replace"}, timeout=remaining)

    deadline = _command_deadline(deadline)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        failures.append(f"{plugin.name}: {operation}を開始する前に反映の時間上限に達しました")
        return False
    result = (
        plugin_warmup.run_with_uv_dependency_retry(run, deadline=deadline) if operation == "post_apply.py" else run(remaining)
    )
    if result is not None:
        if result.stdout:
            logger.info(
                "%s %s stdout:\n%s",
                plugin.name,
                operation,
                result.stdout,
                extra=log_format.SHOW if operation == "post_apply.py" else None,
            )
        if result.stderr:
            logger.info("%s %s stderr:\n%s", plugin.name, operation, result.stderr, extra=log_format.SHOW)
    if result is None or result.returncode != 0:
        code = "起動失敗または時間切れ" if result is None else f"exit {result.returncode}"
        failures.append(f"{plugin.name}: {operation} ({code}): {common.format_cli_error(result)}")
        return False
    return True


def _outcome(
    changed: bool,
    notices: list[post_apply_outcome.PostApplyNotice],
    failures: list[str],
) -> post_apply_outcome.PostApplyOutcome:
    return post_apply_outcome.PostApplyOutcome(
        changed=changed,
        notices=tuple(notices),
        failure=" / ".join(failures) or None,
        next_action=(
            "表示されたプラグインの配布物・post_apply.pyとコマンド出力を確認し、"
            "原因を解消してupdate-dotfilesを再実行してください。"
            if failures
            else None
        ),
    )
