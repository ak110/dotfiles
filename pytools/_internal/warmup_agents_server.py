"""agent-toolkit pluginのuvプロジェクト環境を事前構築する。

Claude Code・Codexのhookと`agents_server_mcp.py`のMCPサーバーは、scripts/launch.pyが解決する
書き込み可能なデータ領域のuvプロジェクト環境で起動する。プロジェクト環境が未構築の初回実行では、
Python本体の解決・依存パッケージの取得・venv構築がhookの制限時間やMCPの起動上限に収まらず、
hook出力が破棄されるかMCPサーバーを利用できない状態でセッションが始まる。
`chezmoi apply`後処理で実際の参照先の配布ディレクトリごとに1回、`agents_server_mcp.py`を依存検査付きで起動する。
scripts/launch.pyは起動時に提供されたデータ領域か、ユーザーの既定データ領域へ環境を構築する。
hookとMCPに同じデータ領域が提供される場合は同じ配布物の環境を共用する。
"""

import asyncio
import contextlib
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from agent_toolkit._agents_server import service_forward, service_forward_link, service_rpc, service_transport
from agent_toolkit._agents_server.service_generations import GenerationRegistry
from agent_toolkit._atk import config_settings
from agent_toolkit._common import (
    agents_generation_index,
    delegated_session,
    dotfiles_mode,
    process_tree,
    runtime_environment,
    service_distribution,
    windows_security,
)
from agent_toolkit._git import command as git

from pytools._internal import (
    antigravity_plugin,
    claude_common,
    common,
    install_codex_plugins,
    log_format,
    plugin_warmup,
    post_apply_cache,
    post_apply_outcome,
)

_TAG = "agent-toolkit warmup"
_SCRIPT_RELATIVE = Path("agent_toolkit") / "agents_server_mcp.py"
_INSTALLED_PLUGINS_PATH = claude_common.INSTALLED_PLUGINS_PATH
_STARTUP_TIMEOUT = 30.0
_UNCHANGED = "コード・起動条件が同じためMCP起動確認を省略"
_REPO_ID = "github.com/ak110/dotfiles"
_ELEVATED = (
    "管理者権限（昇格）で実行中のため、非昇格の会話と共有する管理サービスの起動と公開を省略"
    "（非昇格の会話の転送側は昇格したプロセスの管理サービスとの接続を認証できない）"
)
_ELEVATED_NOTICE = post_apply_outcome.PostApplyNotice(
    message="管理者権限（昇格）で実行したため、agents_serverの管理サービスを起動・公開していません。"
    "非昇格の端末で`update-dotfiles`を再実行してください（新しい会話の開始時にも起動します）。",
    command="update-dotfiles",
)
_HANDOVER_NOTICE = post_apply_outcome.PostApplyNotice(
    "agents_serverの受付先は今の版のままです。新しい版への切替は、次の接続か次回のupdate-dotfilesで再試行します。"
    "操作は不要です。",
    warning=False,
)
logger = logging.getLogger(__name__)


def run() -> post_apply_outcome.PostApplyOutcome:
    if dotfiles_mode.is_minimal():
        return post_apply_outcome.PostApplyOutcome()
    checkout = common.find_dotfiles_root()
    try:
        registered = _registered_checkout()
    except (OSError, ValueError) as error:
        return post_apply_outcome.PostApplyOutcome(
            failure=f"{_REPO_ID} の永続リポジトリ登録を解決できません ({config_settings.config_file_path()}): {error}",
            next_action=post_apply_outcome.CHECK_UPDATE_LOG,
        )
    checkout_skip = _checkout_skip(checkout, registered)
    if checkout_skip is not None:
        _warn_skip(checkout_skip, registered, checkout)
        return post_apply_outcome.PostApplyOutcome()
    approved: set[Path] = set()

    def targets() -> list[Path]:
        candidates = _targets()
        approved.update(_approved_scripts(registered, candidates))
        paths = []
        for candidate in candidates:
            try:
                physical = candidate.resolve(strict=True)
            except OSError:
                continue
            if physical in approved:
                paths.append(physical)
            elif registered is not None:
                logger.warning("共有管理サービスの起動と公開を省略: %s: 通常のプラグイン配布先と一致しません", candidate)
        return paths

    prepared = plugin_warmup.prepare_targets(targets, tag=_TAG)
    failures = list(prepared.failures)
    commands = []
    for command in prepared.commands:
        try:
            script = Path(command[-1]).resolve(strict=True)
            project = Path(command[command.index("--project") + 1]).resolve(strict=True)
            if script not in approved or script != project / _SCRIPT_RELATIVE:
                raise ValueError("起動対象が登録済みの主checkoutまたは通常のプラグイン配布先と一致しません")
        except (OSError, ValueError, IndexError) as error:
            failures.append(f"{command[-1]}: 準備済みの起動対象を検証できません: {error}")
            continue
        commands.append(command)
    if not commands:
        return post_apply_outcome.PostApplyOutcome(
            failure="; ".join(failures) if failures else None,
            next_action=post_apply_outcome.CHECK_UPDATE_LOG if failures else None,
        )
    paths: list[Path] = []
    for command in commands:
        paths.extend((Path(command[0]), Path(command[1])))
        paths.append(Path(command[command.index("--project") + 1]) if "--project" in command else Path(command[-1]))

    key = post_apply_cache.fingerprint(paths, values=[repr(commands), repr(sorted(_host_environment().items()))])
    # 昇格したプロセスが起動した管理サービスが受付先になると、同じユーザーの非昇格の会話は接続を認証できない。
    # 起動確認を省略した回は起動条件を記録せず、次の非昇格の実行で起動確認と公開を済ませる。
    elevated = windows_security.is_elevated_above_user_processes()
    if elevated:
        checks = _check_targets(commands, skip_startup=_ELEVATED)
    elif post_apply_cache.matches("agents-server-startup", key) and _published_targets(commands):
        checks = _check_targets(commands, skip_startup=_UNCHANGED)
    else:
        checks = _check_targets(commands)
    started = time.monotonic()
    outcomes = asyncio.run(checks)
    logger.info("依存の確認・共有受付の起動と公開: %.3f秒", time.monotonic() - started, extra=log_format.LOG_ONLY)
    inherited_job_targets: list[str] = []
    handover_deferred = False
    reclaim_errors = [outcome for outcome in outcomes if isinstance(outcome, process_tree.ReclaimError)]
    for command, outcome in zip(commands, outcomes, strict=True):
        if isinstance(outcome, BaseException):
            logger.error("%s の確認に失敗", command[-1], exc_info=outcome, extra=log_format.LOG_ONLY)
            failures.append(f"{command[-1]}: 依存・起動確認に失敗: {_exception_summary(outcome)}")
            continue
        dependency, startup = outcome
        dependency.report(target=log_format.home_short(Path(command[-1])), tag=_TAG)
        if not dependency.ok:
            failures.append(f"{command[-1]}: 依存確認（--check-dependencies）に失敗: {dependency.failure_reason()}")
        if startup is not None:
            if startup.inherited_job:
                inherited_job_targets.append(command[-1])
            handover_deferred |= startup.handover_deferred
            if startup.ok:
                logger.info(log_format.format_status(_TAG, startup.message), extra=log_format.LOG_ONLY)
            else:
                failures.append(startup.message)
    notices = (
        (post_apply_outcome.PostApplyNotice(f"{', '.join(inherited_job_targets)}: {service_forward.INHERITED_JOB_WARNING}"),)
        if inherited_job_targets
        else ()
    )
    if reclaim_errors:
        # 回収不能は他の確認失敗と分け、post-applyが後続工程を開始しないよう例外で伝える。
        raise reclaim_errors[0]
    if failures:
        return post_apply_outcome.PostApplyOutcome(
            failure="; ".join(failures),
            next_action=post_apply_outcome.CHECK_UPDATE_LOG,
            notices=notices,
        )
    if handover_deferred:
        return post_apply_outcome.PostApplyOutcome(deferred=True, notices=(*notices, _HANDOVER_NOTICE))
    if not elevated:
        post_apply_cache.save("agents-server-startup", key)
    plugin_warmup.cleanup_prepared(prepared, approved_commands=commands)
    if elevated:
        return post_apply_outcome.PostApplyOutcome(deferred=True, notices=(*notices, _ELEVATED_NOTICE))
    return post_apply_outcome.PostApplyOutcome(notices=notices)


@dataclass(frozen=True)
class _StartupOutcome:
    ok: bool
    message: str
    inherited_job: bool = False
    shared_deferred: bool = False
    handover_deferred: bool = False


type _Outcome = tuple[plugin_warmup.CommandOutcome, _StartupOutcome | None] | BaseException


def _exception_summary(error: BaseException) -> str:
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    reason = str(error).partition("\n")[0][:240]
    return f"{type(error).__name__}: {reason}" if reason else type(error).__name__


async def _check_targets(
    commands: Sequence[Sequence[str]],
    *,
    skip_startup: str | None = None,
) -> list[_Outcome]:
    """独立rootの依存確認を並列に進め、1rootの失敗でも全対象を回収する。  pyfltr: allow-comment

    通常受付へ公開するのは、対象のうち最も新しい版（同じ版では最初の配布先）だけ。
    通常受付を使う起動確認を先に1件ずつ済ませ、ほかの配布先は配布先ごとの隔離領域で同時に起動を確かめる。
    隔離領域の管理サービスは配布先ごとに別で、確認用の接続より先にMCP SDKのJobの外で起動するため、
    先に終わった確認の接続の終了が、他の確認の管理サービスを止めない。
    同じ更新の途中で通常受付を別系統へ切り替えない。
    `skip_startup`を指定すると起動確認を省き、その理由を確認結果として返す。
    """
    dependencies = await asyncio.gather(
        *(plugin_warmup.check_command([*command, "--check-dependencies"]) for command in commands), return_exceptions=True
    )
    try:
        shared_root = _shared_target(commands) if skip_startup is None else None
    except (OSError, ValueError, TypeError, KeyError) as error:
        return [error] * len(commands)

    async def check(index: int, *, permit_alias: bool = False) -> _Outcome:
        command, dependency = commands[index], dependencies[index]
        if isinstance(dependency, BaseException):
            return dependency
        if not dependency.ok:
            return (dependency, None)
        if skip_startup is not None:
            return (dependency, _StartupOutcome(True, skip_startup))
        root = _service_root(command)
        try:
            startup = (
                await _check_startup(command)
                if root is None or root == shared_root
                else await _check_startup(command, publish_shared=False, permit_alias=permit_alias)
            )
        except process_tree.ReclaimError as error:
            return error
        return (dependency, startup)

    roots = [_service_root(command) for command in commands]
    isolated = [index for index, root in enumerate(roots) if root is not None and root != shared_root]
    outcomes: dict[int, _Outcome] = {}
    shared_ok = False
    for index in range(len(commands)):
        if index in isolated:
            continue
        outcomes[index] = outcome = await check(index)
        if shared_root is not None and roots[index] == shared_root:
            shared_ok = (
                isinstance(outcome, tuple)
                and outcome[1] is not None
                and outcome[1].ok
                and not outcome[1].shared_deferred
                and not outcome[1].handover_deferred
            )
    async with asyncio.TaskGroup() as group:
        tasks = {index: group.create_task(check(index, permit_alias=shared_ok)) for index in isolated}
    outcomes.update((index, task.result()) for index, task in tasks.items())
    return [outcomes[index] for index in range(len(commands))]


async def _check_startup(command: Sequence[str], *, publish_shared: bool = True, permit_alias: bool = False) -> _StartupOutcome:
    """準備済みの公開stdioへ接続してホストの起動上限内にツール一覧を得てから、管理サービスの世代を公開する。

    常駐する管理サービスは、確認用の接続より先に、MCP SDKが所有しない子プロセスから公開を保留して起動する。
    WindowsのMCP SDKは起動したサーバーを離脱不可のKILL_ON_JOB_CLOSEのJobへ入れ、接続を閉じるとJobの全プロセスを止める。
    確認用の転送側が管理サービスを起動すると、サービスも同じJobに属して確認の終了とともに止まる
    （2026-11-18、受付先が終了した世代を指し、稼働中の会話の状態保存と送達が失敗した）。
    世代は、確認用の接続と子プロセスの終了後も生存することを確かめてから受付先として公開する。
    """
    # minimal導入と単なる対象解決ではMCP SDKを読み込まない。
    import anyio  # noqa: PLC0415
    from mcp import ClientSession  # noqa: PLC0415
    from mcp.client.stdio import StdioServerParameters, stdio_client  # noqa: PLC0415

    started = time.monotonic()
    phase = "service-start"
    root = _service_root(command)
    environment = {**_host_environment(), "PYTHONIOENCODING": "utf-8"}
    approved = None
    deferred_registry = None
    if root is not None:
        environment[service_forward.DEFER_PUBLISH_ENV] = "1"
        environment[service_distribution.UPDATE_ENV] = "1"
    inherited_job = False
    service_output = ""
    with contextlib.ExitStack() as capture:
        errors = None
        try:
            if root is not None:
                if scope := environment.get(service_distribution.SCOPE_ENV):
                    raise ValueError(f"明示した隔離（{scope}）の環境から通常側の管理サービスへ公開できません")
                if publish_shared:
                    caller = runtime_environment.CallerContext(environment, Path.cwd())
                    registry = GenerationRegistry(service_distribution.normal_namespace(caller))
                    if not await asyncio.to_thread(service_forward.update_can_use_shared_acceptance, registry):
                        publish_shared = False
                        deferred_registry = registry
                if publish_shared or permit_alias or deferred_registry is not None:
                    approved = service_distribution.identity(root)
                if not publish_shared:
                    environment[service_distribution.SCOPE_ENV] = (
                        service_distribution.DISTRIBUTION_SCOPE_PREFIX + os.path.normcase(str(root))
                    )
            parameters = StdioServerParameters(command=command[0], args=list(command[1:]), env=environment)
            remaining = _STARTUP_TIMEOUT
            if root is not None:
                service = await plugin_warmup.check_command(command, environment=environment, timeout=remaining)
                service_output = (service.result.stderr if service.result is not None else service.error).replace("\r\n", "\n")
                if service.result is None:
                    raise RuntimeError(service_output.partition("\n")[0])
                if not service.ok:
                    if service.result.stdout:
                        service_output += f"\nstdout: {service.result.stdout}"
                    raise RuntimeError(f"管理サービスを起動できません (exit {service.result.returncode})")
                inherited_job = service_forward.INHERITED_JOB_WARNING in service_output
                remaining -= time.monotonic() - started
                if remaining <= 0:
                    raise TimeoutError("管理サービスの起動だけで起動上限に達しました")
            phase = "process-start"
            errors = capture.enter_context(tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace"))
            with anyio.fail_after(remaining):
                async with stdio_client(parameters, errlog=errors) as streams:
                    read, write = streams
                    async with ClientSession(read, write) as client:
                        phase = "initialize"
                        await client.initialize()
                        phase = "tools/list"
                        tools = await client.list_tools()
                        if not tools.tools:
                            raise RuntimeError("MCPの公開ツールが0件")
                        phase = "close"
            if root is not None and publish_shared:
                phase = "publish"
                caller = runtime_environment.CallerContext(environment, Path.cwd())
                if await asyncio.to_thread(_publish_or_defer, caller, root, approved):
                    return _StartupOutcome(
                        True,
                        f"MCPのinitialize・tools/list・終了を確認。管理サービスの公開は延期: {command[-1]}",
                        inherited_job,
                        handover_deferred=True,
                    )
            elif deferred_registry is not None and root is not None and approved is not None:
                phase = "distribution-approval"
                if service_distribution.identity(root) != approved:
                    raise ValueError("隔離領域で確認した配布物と通常起動の許可対象が一致しません")
                # pyfltr: allow-comment 配布物の照合だけ保存し、通常受付・通常readyは通常起動が書く。
                await asyncio.to_thread(service_distribution.publish, deferred_registry.directory, approved)
            elif root is not None and approved is not None:
                phase = "distribution-alias"
                await asyncio.to_thread(_publish_distribution_alias, root, approved)
        except Exception as exc:  # noqa: BLE001  # 公開transportの例外群とstderrをpost-applyへ伝える。
            output = service_output
            if errors is not None:
                errors.seek(0)
                output += "\n" + errors.read()
            message = f"MCP起動確認に失敗 (段階={phase}、対象={command[-1]}): {_exception_summary(exc)}"
            if phase != "publish" and (
                reason := plugin_warmup.output_summary(output.replace(service_forward.INHERITED_JOB_WARNING, ""))
            ):
                message += f" / 子の出力: {reason}"
            logger.error(
                "%s (%.1f秒)\n子の出力:\n%s",
                message,
                time.monotonic() - started,
                output,
                exc_info=True,
                extra=log_format.LOG_ONLY,
            )
            if isinstance(exc, process_tree.ReclaimError):
                raise
            return _StartupOutcome(False, message, inherited_job)
    published = "・管理サービスの公開" if root is not None and publish_shared else ""
    shared_deferred = deferred_registry is not None
    note = (
        "（隔離側で確認。通常受付と通信できる名前空間を確認できないため、通常側の起動・公開は延期）" if shared_deferred else ""
    )
    return _StartupOutcome(
        True,
        f"MCPのinitialize・tools/list・終了{published}を確認 ({time.monotonic() - started:.1f}秒): {command[-1]}{note}",
        inherited_job,
        shared_deferred,
    )


def _publish_or_defer(caller: runtime_environment.CallerContext, root: Path, approved: tuple[str, str] | None) -> bool:
    directory = service_transport.namespace(service_transport.plugin_caller(caller, root))
    registry = GenerationRegistry(directory)
    previous = registry.current()
    deadline = time.monotonic() + _STARTUP_TIMEOUT
    try:
        service_forward.publish_service(caller, root, timeout=_STARTUP_TIMEOUT, approved=approved)
    except service_rpc.HandoverDeferred as deferred:
        if (
            previous is None
            or deferred.abort_acknowledged_for != (previous["generation"], previous["process"])
            or not _same_acceptance(previous, registry.current())
        ):
            raise
        if (
            not _probe_current_acceptance(previous, deadline)
            or not _same_acceptance(previous, registry.current())
            or time.monotonic() >= deadline
        ):
            raise
        logger.info("管理サービスの公開を延期: %s", deferred, extra=log_format.LOG_ONLY)
        return True
    return False


def _probe_current_acceptance(target: Mapping[str, object], deadline: float) -> bool:
    now = time.monotonic()
    cutoff = min(deadline, now + service_forward_link.PROBE_SECONDS)
    wait_until = cutoff - process_tree.RECLAIM_TIMEOUT_SECONDS
    if wait_until <= now:
        return False
    payload = json.dumps({key: target[key] for key in ("generation", "process", "endpoint")})
    try:
        with process_tree.process_scope(
            [
                sys.executable,
                "-I",
                "-c",
                "from pytools._internal.warmup_agents_server import _probe_worker; _probe_worker()",
            ],
            stdin=subprocess.PIPE,
            encoding="utf-8",
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as child:
            remaining = wait_until - time.monotonic()
            if remaining <= 0:
                return False
            child.communicate(payload, timeout=remaining)
    except (OSError, subprocess.TimeoutExpired) as error:
        logger.info("現行の受付先への応答確認に失敗: %s", type(error).__name__, extra=log_format.LOG_ONLY)
        return False
    return child.returncode == 0 and time.monotonic() < cutoff


def _probe_worker() -> None:
    target = json.load(sys.stdin)
    reply = service_rpc.request_sync(target, "ping", {}, timeout=service_forward_link.PROBE_SECONDS)
    raise SystemExit(0 if reply == {"generation": target["generation"]} else 1)


def _same_acceptance(previous: Mapping[str, object], current: Mapping[str, object] | None) -> bool:
    return current is not None and all(
        current.get(key) == previous.get(key) for key in ("generation", "process", "endpoint", "epoch", "server_instance")
    )


_UPDATE_ONLY_PREFIXES = ("CHEZMOI", "UPDATE_DOTFILES_", "DOTFILES_PRUNE_", "DOTFILES_PYTOOLS_INSTALL_")
_USER_UPDATE_SETTINGS = {"UPDATE_DOTFILES_GIT_TIMEOUT_SEC"}


def _is_update_only(name: str) -> bool:
    """update-dotfilesとchezmoiが、実行中の更新の子だけへ向けて設定した変数かを返す。  pyfltr: allow-comment"""
    return name == "MISE_AUTO_INSTALL" or (name.startswith(_UPDATE_ONLY_PREFIXES) and name not in _USER_UPDATE_SETTINGS)


def _host_environment() -> dict[str, str]:
    """ホスト全体の更新として通常側の管理サービスを準備する環境を返す。  pyfltr: allow-comment

    転送側は、呼出元の配布物が通常側へ未公開なら`distribution:`の隔離と配布物の指定を環境へ付け、委譲先へも引き継ぐ。
    この隔離は未公開の配布物を通常側から分ける判定で、本更新が配布物を公開すると解消するため、起動元の会話の判定を使わない。
    通常の管理領域を明示する値（process-loopの子が持つ`normal`）は隔離でないため、値がない場合と同じく外す。
    ユーザーや観測の起動が明示した他の隔離は残し、通常側への公開を拒否する。
    管理サービスは更新の終了後も動き、環境を全ての担当へ引き継ぐため、更新の間だけの変数を渡さない。
    """
    environment = {name: value for name, value in os.environ.items() if not _is_update_only(name)}
    environment.pop(delegated_session.CALLER_PLUGIN_ROOT_ENV, None)
    scope = environment.get(service_distribution.SCOPE_ENV)
    if scope is not None and (
        service_distribution.targets_normal_namespace(scope) or scope.startswith(service_distribution.DISTRIBUTION_SCOPE_PREFIX)
    ):
        del environment[service_distribution.SCOPE_ENV]
    return environment


def _service_root(command: Sequence[str]) -> Path | None:
    if "--project" not in command:
        return None
    root = Path(command[command.index("--project") + 1])
    return root if (root / "agent_toolkit" / "_agents_server" / "service.py").is_file() else None


def _shared_target(commands: Sequence[Sequence[str]]) -> Path | None:
    roots = [
        root
        for command in commands
        if (root := _service_root(command)) is not None and service_distribution.native_root(root) == root
    ]
    return max(
        roots, key=lambda root: agents_generation_index.version_tuple(service_forward.plugin_version(root)), default=None
    )


def _publish_distribution_alias(root: Path, approved: tuple[str, str]) -> None:
    caller = runtime_environment.CallerContext(_host_environment(), Path.cwd())
    directory = service_distribution.normal_namespace(caller)
    generation, version = service_forward.code_identity(root, directory)
    current = GenerationRegistry(directory).current()
    if (
        current is None
        or current["generation"] != generation
        or current["version"] != version
        or not service_transport.process_alive(current["process"])
    ):
        return
    if service_distribution.identity(root) != approved:
        raise ValueError("起動確認中に配布物が変化したため、共有受付を使う配布先として登録できません")
    service_distribution.publish(directory, approved)


def _published_targets(commands: Sequence[Sequence[str]]) -> bool:
    caller = runtime_environment.CallerContext(_host_environment(), Path.cwd())
    directory = service_transport.namespace(caller)
    try:
        expected = _shared_target(commands)
        if expected is None:
            return True
        if service_distribution.isolated_scope(directory, expected) is not None:
            return False
        generation, version = service_forward.code_identity(expected, directory)
        current = GenerationRegistry(directory).current()
        if not (
            current is not None
            and current["generation"] == generation
            and current["version"] == version
            and service_transport.process_alive(current["process"])
            and service_rpc.request_sync(current, "ping", {}, timeout=1.0) == {"generation": generation}
        ):
            return False
        return all(
            root is None
            or root == expected
            or service_forward.plugin_version(root) != version
            or service_forward.code_identity(root, directory)[0] != generation
            or service_distribution.isolated_scope(directory, root) is None
            for command in commands
            for root in [_service_root(command)]
        )
    except OSError, EOFError, ValueError, RuntimeError, TypeError, KeyError:
        return False


def _registered_checkout() -> Path | None:
    path = config_settings.persistent_repository_registration(_REPO_ID).get("path")
    return Path(path).resolve(strict=True) if isinstance(path, str) and path else None


def _is_primary_checkout(checkout: Path) -> bool:
    result = git.run(
        ["-C", str(checkout), "rev-parse", "--show-toplevel", "--path-format=absolute", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        return False
    worktree, common_dir = (Path(value).resolve() for value in result.stdout.splitlines())
    return checkout == worktree == common_dir.parent


def _checkout_skip(checkout: Path | None, registered: Path | None) -> str | None:
    if checkout is None:
        return "起動元のcheckoutを確認できません"
    if registered is not None:
        return None if checkout == registered else "更新元が登録先と一致しません"
    try:
        primary = _is_primary_checkout(checkout)
    except (OSError, ValueError) as error:
        return f"起動元 {checkout} のGit作業ツリーを確認できません: {error}"
    if primary:
        return None
    return "未登録の更新元をGitの主checkoutとも確認できません"


def _warn_skip(reason: str, registered: Path | None, checkout: Path | None) -> None:
    logger.warning(
        "共有管理サービスの起動と公開を省略: %s。登録先: %s、更新元: %s。"
        "atk config repos add または atk config repos set の --path で登録を主checkoutに合わせ、通常どおり更新してください。"
        "linked worktreeを登録したまま通常の更新で復旧することには対応していません",
        reason,
        registered if registered is not None else "なし・未確認",
        checkout if checkout is not None else "未確認",
    )


def _approved_scripts(registered: Path | None, installed: Sequence[Path]) -> set[Path]:
    marketplace = Path("plugins", "cache", claude_common.MARKETPLACE_NAME, "agent-toolkit")
    homes = (claude_common.CLAUDE_HOME, install_codex_plugins.CODEX_HOME)
    caches = {(home / marketplace).resolve() for home in homes}
    approved = set(_checkout_targets(registered))
    for script in installed:
        try:
            project = script.parents[1].resolve(strict=True)
            physical = script.resolve(strict=True)
            if project.parent in caches and physical == project / _SCRIPT_RELATIVE:
                approved.add(physical)
        except OSError:
            continue
    return approved


def _checkout_targets(checkout: Path | None) -> tuple[Path, ...]:
    if checkout is None:
        return ()
    return tuple(checkout / name / _SCRIPT_RELATIVE for name in (antigravity_plugin.PLUGIN_DIRECTORY, "agent-toolkit"))


def _targets() -> list[Path]:
    installed = plugin_warmup.agent_toolkit_targets(
        _INSTALLED_PLUGINS_PATH,
        claude_relative=_SCRIPT_RELATIVE,
        codex_relative=_SCRIPT_RELATIVE,
        tag=_TAG,
    )
    return plugin_warmup.existing_targets([*installed, *_checkout_targets(common.find_dotfiles_root())], tag=_TAG)
