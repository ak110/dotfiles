import json
import logging
import time

import psutil
from agent_toolkit._common import json_lines

from pytools._internal import (
    claude_common,
    codex_daemon_clients,
    codex_plugin_cache,
    codex_runtime,
    common,
    log_format,
    post_apply_outcome,
)

logger = logging.getLogger(__name__)

# ネイティブのoperation lock最大375秒、停止猶予最大300秒、強制終了確認10秒、起動30秒と応答の余裕。
# pyfltr: allow-comment(判断の理由)
_COMMAND_TIMEOUT = 720.0
# 更新の段の上限（830秒）の中に収める。作業がない時だけ始めるため、停止の既定の猶予60秒と起動30秒を見込む。
# pyfltr: allow-comment(判断の理由)
_UPDATE_TIMEOUT = 120.0


def restart(timeout: float = _COMMAND_TIMEOUT) -> str | None:
    codex = codex_runtime.find_runtime_launcher()
    if codex is None:
        return "再起動の失敗: codexが見つからない。PATHを確認して再実行する。"
    result = common.run_subprocess(
        [str(codex), "app-server", "daemon", "restart"],
        timeout=timeout,
        tag="codex",
        env=codex_runtime.shared_daemon_environment(),
    )
    if result is None:
        return (
            "再起動の失敗: codexを起動できないか、時間内に終わらなかった。`codex app-server daemon version`で状態を確認する。"
        )
    status = _status(result.stdout)
    if result.returncode != 0 or status != "restarted":
        detail = (result.stderr or result.stdout).strip()[-2000:]
        return (
            f"再起動の失敗: 終了コード{result.returncode}、status={status}: {detail}。"
            "`codex app-server daemon version`で状態を確認し、停止したままなら`codex app-server daemon start`で起動する。"
        )
    return None


def _status(stdout: str) -> str | None:
    for line in reversed(json_lines.split_lines(stdout)):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get("status"), str):
            return value["status"]
    return None


def run() -> post_apply_outcome.PostApplyOutcome:
    installed_at = _plugins_installed_at()
    if installed_at is None:
        return post_apply_outcome.PostApplyOutcome()
    try:
        with log_format.timed(logger, "共有デーモンの起動時刻の確認"):
            started_at = codex_daemon_clients.daemon_started_at()
    except psutil.Error as error:
        return _postponed(f"共有デーモンの起動時刻を確かめられない（{error}）")
    if started_at is None or started_at >= installed_at:
        return post_apply_outcome.PostApplyOutcome()
    if _out_of_time():
        return _postponed("更新の残り時間が足りない")
    with log_format.timed(logger, "つながっている会話の確認"):
        judgement = codex_daemon_clients.judge()
    for line in codex_daemon_clients.describe(judgement):
        logger.info("    %s", line)
    if judgement.verdict == "not-running":
        return post_apply_outcome.PostApplyOutcome()
    if judgement.verdict != "no-clients":
        return _postponed(_reason(judgement))
    if _out_of_time():
        return _postponed("更新の残り時間が足りない")
    with log_format.timed(logger, "共有デーモンの停止と起動"):
        failure = restart(_UPDATE_TIMEOUT)
    if failure is not None:
        return post_apply_outcome.PostApplyOutcome(
            notices=(post_apply_outcome.PostApplyNotice(f"Codexの共有デーモンを更新後のプラグインへ替えられない。{failure}"),)
        )
    logger.info("    Codexの共有デーモンを再起動した")
    return post_apply_outcome.PostApplyOutcome(changed=True)


def _plugins_installed_at() -> float | None:
    return codex_plugin_cache.last_installed_at(
        codex_runtime.codex_home() / "plugins" / "cache" / claude_common.MARKETPLACE_NAME
    )


def _out_of_time() -> bool:
    deadline = common.update_stage_deadline()
    return deadline is not None and deadline - time.time() < _UPDATE_TIMEOUT


def _reason(judgement: codex_daemon_clients.Judgement) -> str:
    match judgement.verdict:
        case "clients":
            return "Codexの会話がつながっている"
        case "executor-only":
            return "この更新を実行したCodexの会話がつながっている"
        case "working":
            return "端末を閉じた後も作業が続いているか、状態を確かめられない会話がある"
        case _:
            return judgement.reason


def _postponed(reason: str) -> post_apply_outcome.PostApplyOutcome:
    return post_apply_outcome.PostApplyOutcome(
        notices=(
            post_apply_outcome.PostApplyNotice(
                f"Codexの共有デーモンは、更新前のプラグインのまま残した。理由: {reason}。"
                "次の`update-dotfiles`がもう一度再起動を試すため、対応は要らない。"
                "すぐに替えたい時は、Codexの会話を終えてから`codex-daemon-restart`を実行する。",
                warning=False,
            ),
        )
    )
