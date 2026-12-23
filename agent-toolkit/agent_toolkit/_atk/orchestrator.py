"""本作業の起動前にモデル候補の解決と可用性の判定を行う。  pyfltr: allow-comment

`atk wi process-loop`と`atk run-skill`はどちらも、`orchestrate_engine`のengine順と各engineの上位段位モデルから
組んだ候補列で本作業のClaude CodeまたはCodexを選ぶ。
可用性判定は応答内容を使わず、engine単位の起動の成否と利用上限だけを観測するため、候補のengineの軽量段位のモデルと
effort `low`を軽量起動で使う。候補モデル固有の利用上限とeffortの無視は判定しない。
候補の解決、副作用のない可用性判定、利用上限の解除待ちおよび正常終了の判定を本モジュールへ集め、両コマンドから同じ関数を呼ぶ。コマンドごとに異なるのは端末タイトル、可用性判定の
プロンプトの生成元、利用上限の待機の記録先と失敗時の案内の文言だけであり、呼び出し側が`ProbeContext`で渡す。
"""

from __future__ import annotations

import contextlib
import dataclasses
import os
import pathlib
import subprocess
import sys
import threading
import time
import typing
from collections.abc import Callable, Iterable, Mapping

from agent_toolkit._atk import claude_code_mode, config_resolution, usage_limit_policy
from agent_toolkit._atk import claude_connection as _connection
from agent_toolkit._atk import codex_connection as _codex_connection
from agent_toolkit._atk import config as _config
from agent_toolkit._common import antigravity_cli, windows_job
from agent_toolkit._common import claude_connection as _claude_settings
from agent_toolkit._common import claude_usage_limit as _claude_usage_limit
from agent_toolkit._common import codex_usage_limit as _codex_usage_limit
from agent_toolkit._common import console_title as _console_title
from agent_toolkit._common import delegated_session as _delegated_session
from agent_toolkit._common import display_time as _display_time
from agent_toolkit._common import host_homes as _host_homes
from agent_toolkit._common import inherited_venv as _inherited_venv
from agent_toolkit._common import mcp_environment as _mcp_environment
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common import process_tree as _process_tree
from agent_toolkit._common.json_lines import split_lines
from agent_toolkit._common.rejection import Check
lazy from agent_toolkit._atk import claude_usage_refresh

RESTART_SPEC_ENV = "AGENT_TOOLKIT_RESTART_SPEC"

# Claude Codeの`/exit`による終了は0、Function hooksがない場合のSIGTERMによる終了は残りの値で正常終了とする。
_CLAUDE_NORMAL_EXIT_CODES: frozenset[int] = frozenset({0, -15, 15, 143})

# Codexがexit-sessionスキル経由で終了する場合のOS別正常終了集合。
_CODEX_NORMAL_EXIT_CODES_POSIX: frozenset[int] = frozenset({0, -15})
_CODEX_NORMAL_EXIT_CODES_WINDOWS: frozenset[int] = frozenset({0})

UsageLimitState = _claude_usage_limit.UsageLimitState | _codex_usage_limit.UsageLimitState

# 可用性判定のeffortとClaudeのシステムプロンプト。応答内容を使わないため最小の費用で起動する。
_PROBE_EFFORT = "low"
_PROBE_SYSTEM_PROMPT = "OKだけを返す。"

_PROBE_TIMEOUT_SECONDS = 180.0
"""モデル候補の可用性判定の時間上限。

無人のprocess-loopが結果を待つため有限にする。利用上限で再試行を待ち続けるCLIを、起動できない候補と同じく
次の候補へ進める値として決めた（実測に基づく値ではない）。
"""


@dataclasses.dataclass(frozen=True)
class ProbeContext:
    title: str | None
    """判定のたびに戻す端末タイトル。子プロセスが書き換えたタイトルを起動元の表示へ戻す。"""

    prompt: str
    """可用性判定の固定プロンプト。受領した側がユーザーの発話と区別できる`atk-auto`要素で囲む。"""

    record_wait: Callable[[str, UsageLimitState, float], None] | None = None
    """利用上限の解除待ちに入るたびに、候補、上限の状態と待機秒を記録する処理。"""

    notify: Callable[[str, str | None], None] | None = None
    """判定の経過（次の操作が`None`）と候補ごとの失敗（次の操作を伴う）を受け取る処理。

    省略時は経過を標準出力へ、失敗を次の操作とともに標準エラーへ書く。
    結果行だけを標準出力へ書くコマンドは、経過と失敗を自身のログへ送る。
    """

    claude_connection: _connection.Connection | None = None
    """可用性判定で使う接続。巡回では起動・再開とも現行の接続順から選ぶ。  pyfltr: allow-comment"""

    record_connection: Callable[[str, str, tuple[str, ...]], None] | None = None

    codex_providers: tuple[str, ...] = ()
    """Codexの候補で順に可用性を判定するprovider ID。空の場合はproviderを指定せず`config.toml`の通常設定に従う。"""

    validate_environment: Callable[[Mapping[str, str], Mapping[str, str]], None] | None = None

    role: typing.Literal["cli", "orchestrate"] = "orchestrate"
    subscription_only: bool = False
    wait_for_limits: bool = True
    """偽なら、全候補が上限でも解除を待たずに`NoAvailableCandidateError`を送出する。  pyfltr: allow-comment"""
    cancelled: threading.Event | None = None


def _notify(context: ProbeContext, message: str, next_action: str | None = None) -> None:
    """判定の経過と失敗を呼び出し側の出力先へ送る。"""
    if context.notify is not None:
        context.notify(message, next_action)
    elif next_action is None:
        print(message)
    else:
        _next_action.report(message, next_action=next_action)


class NoAvailableCandidateError(Exception):
    """すべての候補の可用性判定に失敗したことを表す。最後に失敗した候補の内容を持つ。"""

    def __init__(self, orchestrator: str, returncode: int, detail: str) -> None:
        super().__init__(f"{orchestrator}: exit code {returncode}: {detail}")
        self.orchestrator = orchestrator
        self.returncode = returncode
        self.detail = detail


def _claude_cli_reason(env: Mapping[str, str]) -> str:
    reason = config_resolution.claude_cli_subscription_reason()
    if reason not in {"imminent", "reached"}:
        return reason
    try:
        _connection.configured_connection("payg", env=env, interactive=True)
        subscription = _connection.configured_connection("subscription", env=env, interactive=True)
        if claude_usage_refresh.claude_account_matches(subscription, env):
            return reason
    except OSError, ValueError, subprocess.TimeoutExpired:
        pass
    return "unknown"


def child_env(*, drop: Iterable[str] = ()) -> dict[str, str]:
    env = os.environ.copy()
    _inherited_venv.strip_inherited_venv(env)
    _mcp_environment.strip_conversation_context(env)
    for name in drop:
        env.pop(name, None)
    return env


def session_env(
    env: dict[str, str],
    orchestrator: str,
    *,
    platform: str = os.name,
) -> dict[str, str]:
    result = env.copy()
    if orchestrator == "claude":
        result["CLAUDE_CODE_RETRY_WATCHDOG"] = "1"
    elif orchestrator == "agy":
        result = antigravity_cli.launch_environment(result, windows=platform == "nt")
        result["AI_AGENT"] = "1"
    if platform == "nt" and orchestrator == "codex":
        shim_dir = pathlib.Path(__file__).resolve().parents[1] / "windows-shims"
        inherited_path = result.get("PATH", "")
        result["PATH"] = os.pathsep.join((str(shim_dir), inherited_path))
    return result


def resolve_specs(
    *,
    rerun_action: str,
    raise_error: bool = False,
    model_type: str = "orchestrate",
    required_engine: str | None = None,
    on_excluded: Callable[[tuple[str, str, str], str], None] | None = None,
) -> list[tuple[str, str, str]]:
    """工程別の候補を解決し、解決できないCodexの候補だけを外して返す。  pyfltr: allow-comment

    外した候補は`on_excluded`へ1件ずつ渡す。すべての候補を外したときだけ設定の失敗として扱う。
    """
    try:
        candidates = _config.parse_unresolved_model_candidates(model_type)
        if required_engine is not None and any(engine != required_engine for engine, _, _ in candidates):
            raise _next_action.ActionableError(
                Check.MISTAKE.explain("観測用run-skillの候補に、隔離先を実子へ引き継げないホストが含まれている"),
                next_action="試行用のモデル設定でClaude Codeの候補だけを指定する",
            )
    except _next_action.ActionableError as error:
        message = f"{model_type}のモデル設定を読めません。{error}"
        if raise_error:
            raise _next_action.ActionableError(message, next_action=error.next_action) from error
        _next_action.report_failure(message, next_action=error.next_action)
        sys.exit(2)
    resolved, excluded = _config.resolve_available_catalog(candidates)
    if resolved:
        if on_excluded is not None:
            for candidate, reason in excluded.items():
                on_excluded(candidate, reason)
        return resolved
    reasons = "。".join(f"{_format_candidates([candidate])}: {reason}" for candidate, reason in excluded.items())
    message = f"{model_type}のCodexモデル解決に失敗しました（候補: {_format_candidates(candidates)}）。{reasons}"
    next_action = f"`codex`へのログインと`atk config usage`の工程別の候補を確認してから{rerun_action}"
    if raise_error:
        raise _next_action.ActionableError(message, next_action=next_action)
    _next_action.report_failure(message, next_action=next_action)
    sys.exit(2)


def _format_candidates(candidates: list[tuple[str, str, str]]) -> str:
    return ",".join(f"{engine}:{model}/{effort}" for engine, model, effort in candidates)


def select_available(
    candidates: list[tuple[str, str, str]], env: dict[str, str], cwd: pathlib.Path, context: ProbeContext
) -> tuple[str, str, str]:
    orchestrator, model, effort, _, _ = select_available_with_provider(candidates, env, cwd, context)
    return orchestrator, model, effort


def select_available_with_provider(
    candidates: list[tuple[str, str, str]], env: dict[str, str], cwd: pathlib.Path, context: ProbeContext
) -> tuple[str, str, str, str | None, _connection.Connection | None]:
    """候補を先頭から事前に試し、最初に可用な3つ組と、Codexで判定したprovider IDを返す。  pyfltr: allow-comment

    `context.codex_providers`を渡したCodexの候補は、providerごとに使用順で判定し、最初に成功したproviderを返す。
    期間配分の方針が待つClaudeの上限では、同じClaudeの接続だけを試し、解除後に候補を試し直す。
    `run-skill`は、別の接続へ移らない方針なら残る接続も試さず、週予算に見込み額が収まらない従量課金も試さない。
    待たないClaudeの上限とCodexの上限は次候補を先に試し、全候補失敗時に最も早い解除まで待って先頭から判定する。
    待たないCodexの上限は失敗とし、待つ対象に数えない。
    待機の回数と総時間に上限を置かない。上限を含まない全候補の失敗は`NoAvailableCandidateError`を送出する。
    """
    if context.subscription_only:
        candidates = [item for item in candidates if item[0] in {"claude", "codex"}]
        if not candidates:
            raise NoAvailableCandidateError("process-loop", 1, "--cli-subscriptionではClaudeかCodexの候補が必要です。")
    probe_models: dict[str, str] = {}
    role = context.role
    two_pass = role == "orchestrate"
    missing_claude: ValueError | None = None

    def _report_connection(event: str, reason: str, kinds: tuple[str, ...]) -> None:
        if context.record_connection is not None:
            context.record_connection(event, reason, kinds)

    def _claude_conns(payg_mode: config_resolution.PaygMode) -> tuple[_connection.Connection, ...]:
        nonlocal missing_claude
        if not any(engine == "claude" for engine, _, _ in candidates):
            return ()
        if context.subscription_only:
            try:
                selected = _connection.configured_connection("subscription", env=env, interactive=True)
            except ValueError as error:
                missing_claude = error
                _report_connection("candidates", "subscription_only", ())
                return ()
            _report_connection("candidates", "subscription_only", ("subscription",))
            return (selected,)
        if role == "cli":
            reason = _claude_cli_reason(env)
            choices = _connection.candidates(
                role, env=env, cli=True, payg_mode=payg_mode, orchestrator_prefer_payg=reason in {"imminent", "reached"}
            )
            kinds = tuple(item.kind for item in choices.connections)
            _report_connection("candidates", "unmanaged" if kinds == ("inherit",) else reason, kinds)
            if "payg" not in kinds:
                _report_connection(
                    "excluded",
                    "payg_unconfigured" if _connection.payg_budget_status("claude").allowed else "payg_budget",
                    ("payg",),
                )
        else:
            choices = _connection.candidates(role, env=env, cli=True, payg_mode=payg_mode)
        for diagnostic in choices.warnings:
            _notify(context, diagnostic, "Claude接続設定を確認する")
        conns = choices.connections
        if conns and role != "cli" and context.claude_connection is not None and payg_mode != "only":
            saved = _connection.apply_current_settings(context.claude_connection, role=role, env=env, cli=True)
            if payg_mode == "exclude" and saved.kind == "payg":
                pass
            else:
                conns = (saved, *(item for item in conns if item.kind != saved.kind))
        if not conns and (missing_claude is None or choices.diagnostics):
            try:
                choices.require_first()
            except ValueError as error:
                missing_claude = error
        return conns

    def _codex_provs(payg_mode: config_resolution.PaygMode) -> tuple[str | None, ...]:
        if not any(engine == "codex" for engine, _, _ in candidates):
            return ()
        if context.subscription_only:
            if "subscription" not in config_resolution.allocation_kinds("codex"):
                _notify(context, config_resolution.ALLOCATION_DENIAL)
                return ()
            if _codex_connection.chatgpt_login(_codex_connection.subscription_environment(env)):
                return (_codex_connection.SUBSCRIPTION_PROVIDER,)
            _notify(
                context,
                "--cli-subscriptionで使えるCodexのサブスクリプション接続がありません。",
                "codex loginでChatGPTにログインする",
            )
            return ()
        if _codex_connection.managed():
            entries, _ = _codex_connection.orchestrator_providers(env, role=role, payg_mode=payg_mode)
            providers = tuple(provider for _, provider in entries)
            if context.codex_providers:
                return tuple(provider for provider in context.codex_providers if provider in providers)
            return providers
        if payg_mode == "only":
            return ()
        return context.codex_providers or (_codex_connection.SUBSCRIPTION_PROVIDER,)

    if not two_pass:
        pass_configs: list[
            tuple[
                config_resolution.PaygMode,
                list[tuple[str, str, str]],
                tuple[_connection.Connection, ...],
                tuple[str | None, ...],
            ]
        ] = [("all", candidates, _claude_conns("all"), _codex_provs("all"))]
    else:
        regular_claude = _claude_conns("exclude")
        regular_codex = _codex_provs("exclude")
        payg_claude = _claude_conns("only")
        payg_codex = _codex_provs("only")
        payg_candidates = [
            item for item in candidates if (item[0] == "claude" and payg_claude) or (item[0] == "codex" and payg_codex)
        ]
        prefer = not context.subscription_only and not context.codex_providers and context.claude_connection is None
        pass_configs = [
            (mode, batch, payg_claude, payg_codex) if mode == "only" else (mode, batch, regular_claude, regular_codex)
            for mode, batch in config_resolution.payment_passes(role, candidates, payg_candidates, prefer)
        ]

    if missing_claude is not None and not any(conns for _, _, conns, _ in pass_configs):
        if all(engine == "claude" for engine, _, _ in candidates):
            raise NoAvailableCandidateError("claude", 1, str(missing_claude)) from missing_claude
        _notify(context, str(missing_claude), "設定済みの別の候補を試す")

    while True:
        last_failure = (candidates[-1][0], 1, "")
        claude_limits: list[tuple[str, UsageLimitState]] = []
        deferred_limits: list[tuple[str, UsageLimitState]] = []
        retry_claude = False
        for pass_index, (_payg_mode, pass_candidates, claude_connections, codex_providers) in enumerate(pass_configs):
            has_later_claude = any(
                any(engine == "claude" for engine, _, _ in later_candidates)
                for _, later_candidates, _, _ in pass_configs[pass_index + 1 :]
            )
            for orchestrator, model, effort in pass_candidates:
                connections = claude_connections if orchestrator == "claude" else (None,)
                providers = codex_providers if orchestrator == "codex" else (None,)
                if orchestrator == "claude" and not connections:
                    continue
                if orchestrator == "codex" and not providers:
                    continue
                candidate_claude_limits: list[tuple[str, UsageLimitState]] = []
                stays = False
                for connection, provider in ((connection, provider) for connection in connections for provider in providers):
                    if (
                        role == "cli"
                        and connection is not None
                        and connection.kind == "payg"
                        and not _connection.payg_budget_status("claude").allowed
                    ):
                        _report_connection("excluded", "payg_budget", ("payg",))
                        continue
                    if (
                        role == "orchestrate"
                        and connection is not None
                        and connection.kind == "payg"
                        and not config_resolution.payg_turn_fits("claude", model=model, role=role)
                    ):
                        last_failure = (orchestrator, 1, "従量課金の見込み額が週予算の残りに収まらない")
                        continue
                    candidate = f"{orchestrator}:{model}/{effort}"
                    if connection is not None:
                        candidate += f" (connection: {connection.kind})"
                    elif provider:
                        candidate += f" (provider: {provider})"
                    selected_context = dataclasses.replace(context, claude_connection=connection)
                    outcome = _probe_candidate(
                        orchestrator, probe_models, env, cwd, candidate, selected_context, codex_provider=provider
                    )
                    if outcome is None:
                        if connection is not None:
                            _report_connection("selected", "available", (connection.kind,))
                        return orchestrator, model, effort, provider, connection
                    usage_limit, failure = outcome
                    if connection is not None:
                        _report_connection(
                            "excluded", "usage_limit" if usage_limit is not None else "unavailable", (connection.kind,)
                        )
                    if usage_limit is not None:
                        waits_now = (
                            orchestrator == "claude"
                            and context.wait_for_limits
                            and usage_limit_policy.should_wait(orchestrator, usage_limit.limit_type)
                        )
                        limits = candidate_claude_limits if waits_now else deferred_limits
                        limits.append((candidate, usage_limit))
                        last_failure = (orchestrator, 1, usage_limit.describe())
                        stays = (
                            waits_now
                            and role == "orchestrate"
                            and "connection" not in usage_limit_policy.routes(orchestrator, usage_limit.limit_type)
                        )
                        if stays:
                            break
                    else:
                        assert failure is not None
                        last_failure = failure
                if candidate_claude_limits:
                    if stays or not has_later_claude:
                        # 同じClaude会話を保つ。接続候補をすべて評価した後だけ解除を待つ。
                        now = time.time()

                        def delay_seconds(item: tuple[str, UsageLimitState], observed_at: float = now) -> float:
                            return item[1].delay_seconds(observed_at)

                        candidate, usage_limit = min(candidate_claude_limits, key=delay_seconds)
                        _wait_for_usage_limit(candidate, usage_limit, context)
                        retry_claude = True
                        break
                    claude_limits.extend(candidate_claude_limits)
            if retry_claude:
                break
        if retry_claude:
            if role == "cli":
                pass_configs = [("all", candidates, _claude_conns("all"), _codex_provs("all"))]
            continue
        if claude_limits:
            now = time.time()
            candidate, usage_limit = min(claude_limits, key=lambda item: item[1].delay_seconds(now))
            _wait_for_usage_limit(candidate, usage_limit, context)
            continue
        if not deferred_limits or not context.wait_for_limits:
            raise NoAvailableCandidateError(*last_failure)
        now = time.time()
        candidate, usage_limit = min(deferred_limits, key=lambda item: item[1].delay_seconds(now))
        _wait_for_usage_limit(candidate, usage_limit, context)
        if role == "cli":
            pass_configs = [("all", candidates, _claude_conns("all"), _codex_provs("all"))]


def is_normal_session_exit(orchestrator: str, returncode: int, *, platform: str = os.name) -> bool:
    if orchestrator == "claude":
        return returncode in _CLAUDE_NORMAL_EXIT_CODES
    if orchestrator == "agy":
        return returncode == 0
    if platform == "nt":
        return returncode in _CODEX_NORMAL_EXIT_CODES_WINDOWS
    return returncode in _CODEX_NORMAL_EXIT_CODES_POSIX


def _launch(command: list[str], **kwargs: typing.Any) -> subprocess.CompletedProcess[typing.Any]:
    """時間上限で子孫まで止める起動の唯一の箇所。テスト基盤（`_testing/pytest_plugin.py`）が起動の差し替えに使う。"""
    return _process_tree.run_with_timeout(command, **kwargs)


def _probe_model(orchestrator: str) -> str:
    stages = ("chores_fast", "review_fast")
    if orchestrator == "agy":
        stages += ("chores", "review", "write", "execute", "orchestrate")
    for stage in stages:
        for engine, model, _effort in _config.parse_unresolved_model_candidates(stage):
            if engine == orchestrator:
                return _config.resolve_catalog([(engine, model, _PROBE_EFFORT)])[0][1]
    if orchestrator == "agy":
        raise ValueError(
            Check.MISTAKE.explain(
                "どの工程の候補にもAntigravityのモデルがありません。`atk config usage`で工程別の候補を確認してください"
            )
        )
    model = {"claude": "haiku", "codex": "luna"}.get(orchestrator)
    if model is None:
        raise ValueError(Check.MISTAKE.explain(f"軽量可用性プローブに対応しないengine: {orchestrator}"))
    return _config.resolve_catalog([(orchestrator, model, _PROBE_EFFORT)])[0][1]


def _probe_argv(orchestrator: str, model: str, prompt: str, *, codex_provider_arguments: tuple[str, ...] = ()) -> list[str]:
    """軽量工程のモデルとeffort `low`で軽量起動する、副作用のない可用性判定用argvを返す。

    Claudeはセッションを保存せず、ユーザーとプロジェクトの設定・ツール・MCP・スキルを読まず、最小のシステムプロンプトで起動する。
    `--bare`はOAuth認証を読まないため使わない。
    `--tools ""`が後続の位置引数を値として消費しないよう、プロンプトは`--`の後ろへ置く。
    Codexはユーザー設定とrulesを読まない。利用上限はClaudeは`stream-json`、Codexは`--json`から得るthread IDとrolloutで判定し、
    rolloutを残さない`--ephemeral`は利用上限の判定と両立を確かめていないため使わない。
    `codex_provider_arguments`は本起動と同じproviderを評価させる`-c`オプションで、Codexだけへ加える。
    """
    if orchestrator == "claude":
        return [
            "claude",
            "-p",
            "--model",
            model,
            "--effort",
            _PROBE_EFFORT,
            "--output-format",
            "stream-json",
            "--verbose",
            "--no-session-persistence",
            "--setting-sources",
            "",
            "--tools",
            "",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--system-prompt",
            _PROBE_SYSTEM_PROMPT,
            "--",
            prompt,
        ]
    if orchestrator == "agy":
        return [
            "agy",
            "-p",
            prompt,
            "--model",
            model,
            "--effort",
            _PROBE_EFFORT,
            "--mode",
            "plan",
            "--disable-slash-commands",
            "--output-format",
            "stream-json",
        ]
    return [
        "codex",
        "exec",
        "--skip-git-repo-check",
        "--model",
        model,
        "-c",
        f"model_reasoning_effort={_PROBE_EFFORT}",
        "--ignore-user-config",
        "--ignore-rules",
        *codex_provider_arguments,
        "--json",
        prompt,
    ]


def _probe_env(env: dict[str, str], orchestrator: str) -> dict[str, str]:
    probe_env = session_env(env, orchestrator)
    probe_env[_delegated_session.DELEGATED_SESSION_ENV] = "1"
    return probe_env


def _probe_usage_limit(
    orchestrator: str, result: subprocess.CompletedProcess[str], env: dict[str, str]
) -> UsageLimitState | None:
    """失敗した可用性判定が各engineの解除待ち対象の上限なら、その状態を返す。"""
    if orchestrator == "codex":
        thread_id = _codex_usage_limit.thread_id_from_stream_lines(split_lines(result.stdout or ""))
        return _codex_usage_limit.from_thread(thread_id, codex_home=_host_homes.codex_home(env))
    if orchestrator != "claude":
        return None
    usage_limit = _claude_usage_limit.from_stream_lines(split_lines(result.stdout or ""))
    return usage_limit if usage_limit is not None and usage_limit.is_wait_target else None


def _claude_limited(
    limit: _claude_usage_limit.UsageLimitState, candidate: str, context: ProbeContext
) -> tuple[UsageLimitState, None]:
    """上限の状態を呼び出し元へ返す。待たない方針では、次の候補へ進むことだけを知らせる。  pyfltr: allow-comment"""
    if not usage_limit_policy.should_wait("claude", limit.limit_type):
        _notify(
            context,
            f"Claude Codeの利用上限（{limit.limit_type}）。解除予定: {_display_time.format_display_time(limit.resets_at)}。"
            f"期間配分の方針に従い解除を待たず次の候補を評価する: {candidate}",
        )
    return limit, None


def _wait_for_usage_limit(candidate: str, usage_limit: UsageLimitState, context: ProbeContext) -> None:
    """利用上限の解除予定時刻まで待つ。待機の内容を端末と呼び出し側の記録先へ出力する。"""
    delay = usage_limit.delay_seconds(time.time())
    _notify(context, f"{usage_limit.describe()}。{int(delay)}秒後に同じ候補で可用性を確かめ直します: {candidate}")
    _notify(context, "解除後に自動で本作業へ進むため、手動での再送や再起動は不要です。")
    if context.record_wait is not None:
        context.record_wait(candidate, usage_limit, delay)
    time.sleep(delay)


def _probe_candidate(
    orchestrator: str,
    probe_models: dict[str, str],
    env: dict[str, str],
    cwd: pathlib.Path,
    candidate: str,
    context: ProbeContext,
    *,
    codex_provider: str | None = None,
) -> tuple[UsageLimitState | None, tuple[str, int, str] | None] | None:
    with contextlib.ExitStack() as settings_owner:
        return _probe_candidate_owned(
            orchestrator, probe_models, env, cwd, candidate, context, settings_owner, codex_provider=codex_provider
        )


def _probe_candidate_owned(
    orchestrator: str,
    probe_models: dict[str, str],
    env: dict[str, str],
    cwd: pathlib.Path,
    candidate: str,
    context: ProbeContext,
    settings_owner: contextlib.ExitStack,
    *,
    codex_provider: str | None = None,
) -> tuple[UsageLimitState | None, tuple[str, int, str] | None] | None:
    """1候補の可用性を判定する。可用なら`None`、失敗なら解除待ちの対象と失敗の内容の組を返す。

    解除待ちと候補切替の順序は呼び出し元がengine別に選ぶ。上限を返す場合は通常の失敗案内を省く。
    可用性判定のモデルは`probe_models`へengineごとに保持し、1回の候補選択でCodexのモデル一覧の取得を繰り返さない。
    """
    settings: str | None = None
    try:
        probe_env = _probe_env(env, orchestrator)
        if context.subscription_only and orchestrator == "codex":
            probe_env = _codex_connection.subscription_environment(probe_env)
        if orchestrator not in probe_models:
            probe_models[orchestrator] = _probe_model(orchestrator)
        provider_arguments = (
            (
                *_codex_connection.provider_arguments(codex_provider),
                *(() if context.subscription_only else _codex_connection.probe_definition_arguments(codex_provider, env)),
            )
            if codex_provider
            else ()
        )
        probe_argv = _probe_argv(
            orchestrator, probe_models[orchestrator], context.prompt, codex_provider_arguments=provider_arguments
        )
        if orchestrator == "claude":
            connection = context.claude_connection
            if connection is None:
                choices = _connection.candidates(context.role, env=env, cli=True)
                for diagnostic in choices.warnings:
                    _notify(context, diagnostic, "Claude接続設定を確認する")
                connection = choices.require_first()
            if context.role == "cli" and connection.kind == "payg":
                connection = _connection.configured_connection("payg", env=probe_env, interactive=True)
            elif not context.subscription_only:
                connection = _connection.apply_current_settings(connection, role=context.role, env=env, cli=True)
            probe_env = _connection.connection_environment(probe_env, connection)
            if context.validate_environment is not None:
                context.validate_environment(env, probe_env)
            settings = _claude_settings.merge_settings(
                None,
                {
                    **_connection.connection_overrides(connection),
                    **claude_code_mode.settings_env(connection_kind=connection.kind),
                },
                None,
                force_file=True,
                isolate_auth=connection.kind != "inherit",
                isolation_keys=_connection.isolation_keys(connection),
                cwd=cwd,
            )
            if isinstance(settings, _claude_settings.SettingsFile):
                settings_owner.enter_context(settings)
            separator = probe_argv.index("--")
            probe_argv[separator:separator] = ["--settings", settings]
        result = _launch(
            probe_argv,
            check=False,
            env=probe_env,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_PROBE_TIMEOUT_SECONDS,
            # 起動元が巡回の中断を受信し、判定CLIとその子をまとめて回収する。  # pyfltr: allow-comment
            start_new_session=context.role == "cli" and os.name != "nt",
            creationflags=windows_job.CREATE_NEW_PROCESS_GROUP if context.role == "cli" and os.name == "nt" else 0,
            **({"cancelled": context.cancelled} if context.cancelled is not None else {}),
        )
    except subprocess.TimeoutExpired as error:
        if context.title is not None:
            _console_title.set_console_title(context.title)
        if orchestrator == "claude":
            output = error.stdout or ""
            if isinstance(output, bytes):
                output = output.decode("utf-8", errors="replace")
            limit = _claude_usage_limit.from_stream_lines(split_lines(output))
            if limit is not None and limit.is_wait_target:
                return _claude_limited(limit, candidate, context)
        _notify(
            context,
            f"モデル候補の可用性判定が{_PROBE_TIMEOUT_SECONDS:.0f}秒で終わらなかったため打ち切りました: {candidate}",
            "次の候補を試す。全候補が失敗した場合は`atk config usage`で工程別の候補と利用許可を確認する",
        )
        return None, (orchestrator, 1, f"可用性判定が{_PROBE_TIMEOUT_SECONDS:.0f}秒で終わらなかった")
    except (OSError, ValueError) as error:
        if context.title is not None:
            _console_title.set_console_title(context.title)
        _notify(
            context,
            f"モデル候補の可用性判定に失敗しました（engineを起動できません: {error}）: {candidate}",
            "次の候補を試す。全候補が失敗した場合は`atk config usage`で工程別の候補と利用許可を確認する",
        )
        return None, (orchestrator, 1, f"engineを起動できません: {error}")
    if context.title is not None:
        _console_title.set_console_title(context.title)
    if result.returncode == 0:
        _notify(context, f"モデル候補の可用性判定に成功しました: {candidate}")
        _notify(context, f"本作業へ採用するモデル候補: {candidate}")
        return None
    usage_limit = _probe_usage_limit(orchestrator, result, env)
    if isinstance(usage_limit, _claude_usage_limit.UsageLimitState):
        return _claude_limited(usage_limit, candidate, context)
    if usage_limit is not None and usage_limit_policy.should_wait(orchestrator, usage_limit.limit_type):
        return usage_limit, None
    failure_code = result.returncode or 1
    diagnostic = (result.stderr or "").strip()
    if usage_limit is not None:
        diagnostic = (
            f"{orchestrator}の利用上限（{usage_limit.limit_type or '種類不明'}）。設定に従い解除を待たず次の候補を評価する"
        )
    reason = f"exit code {result.returncode}"
    reason = f"{reason}; engine診断: {diagnostic}" if diagnostic else f"{reason}; engineの診断出力はありません"
    _notify(
        context,
        f"モデル候補の可用性判定に失敗しました（{reason}）: {candidate}",
        "次の候補を試す。全候補が失敗した場合は`atk config usage`で工程別の候補と利用許可を確認する",
    )
    return None, (orchestrator, failure_code, reason)
