import asyncio
import os
import pathlib
import shutil
import subprocess
import time
from collections.abc import AsyncGenerator, Callable, Iterator
from typing import Any

import pytest
import pytest_asyncio
import watchdog.observers
import watchdog.observers.polling

from agent_toolkit._agents_server import api_credits, child_environment, claude, claude_stream, launch_requests, steward
from agent_toolkit._agents_server import manager as server_manager
from agent_toolkit._atk import orchestrator as _orchestrator
from agent_toolkit._atk.managed_temp import sweep
from agent_toolkit._common import codex_models, payg_budget
from agent_toolkit._git import command as _git_command
from agent_toolkit._hooks import notice
from agent_toolkit._hooks import transcript_scan as _transcript_scan
from agent_toolkit._plan import creation_times as plan_creation_times
from agent_toolkit._testing import agents_server_fixtures, browser_evidence, isolation
from agent_toolkit._testing import git_repository as _git_repository
from agent_toolkit._testing.logging_support import isolated_agents_server_logging
from agent_toolkit._testing.managed_temp_support import setattr_in_managed_temp_modules

_PACKAGE_ROOT = pathlib.Path(__file__).resolve().parents[1]
_ORIGINAL_WAIT_FOR_END_TURN = _transcript_scan.wait_for_end_turn

_FIXED_TERMINAL_WIDTH = 200


class _StubPluginReloader:
    updated = False
    pending = False
    wants_reload = staticmethod(lambda _session: False)

    def __init__(self, options: dict[str, Any], _loop: asyncio.AbstractEventLoop) -> None:
        plugins = options.setdefault("plugins", [{"type": "local", "path": str(claude.plugin_roots.SERVER_PLUGIN_ROOT)}])
        self.plugin_path = pathlib.Path(plugins[0]["path"]) if plugins else None
        self.unreclaimed: list[Any] = []

    async def prepare(self) -> None:
        pass

    async def wait_for_change(self) -> None:
        await asyncio.Event().wait()

    async def reload_if_idle(self, _client: Any, _session: Any) -> None:
        pass

    async def reload_pending(self, _client: Any, _session_id: str) -> None:
        pass

    def request_reload(self) -> None:
        pass

    async def close(self, *, retain_input: bool = False) -> None:
        del retain_input


@pytest.fixture(autouse=True)
def _isolate_claude_plugin_watch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(claude_stream, "ClaudePluginReloader", _StubPluginReloader)


class _TestPollingObserver(watchdog.observers.polling.PollingObserver):
    def __init__(self, timeout: float = 0.05, **kwargs: Any) -> None:
        super().__init__(timeout=timeout, **kwargs)


@pytest.fixture(autouse=True)
def _launch_follows_patched_subprocess_run(monkeypatch: pytest.MonkeyPatch) -> None:
    original_run = subprocess.run

    def follow(launch: Callable[..., Any]) -> Callable[..., Any]:
        def launch_or_patched_run(command: list[str], **kwargs: Any) -> Any:
            if subprocess.run is original_run:
                return launch(command, **kwargs)

            return subprocess.run(command, **kwargs)  # noqa: PLW1510

        return launch_or_patched_run

    for module in (_git_command, _orchestrator):
        monkeypatch.setattr(module, "_launch", follow(module._launch))


@pytest.fixture(autouse=True)
def _observer_without_inotify(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """試験が使う`watchdog.observers.Observer`を、inotifyなどOSの通知資源を使わないポーリング監視へ差し替える。
    ウォッチドッグが標準で選ぶObserver（Linuxでは`InotifyObserver`）は監視先ごとにinotifyのインスタンスを確保し、その上限は
    OSアカウント全体で並行レーンの検証や常駐の`atk serve`と共有される。
    ポーリング監視は更新時刻とサイズの差で変更を検知する。
    更新時刻が1秒単位のファイルシステム（ext3など）では、同じ秒の中で同じサイズのまま書き換えると検知しないため、変更
    を確かめる試験はサイズの異なる内容を書く。 pyfltr: allow-comment(外部制約)
    """
    if request.node.get_closest_marker("real_observer") is None:
        monkeypatch.setattr(watchdog.observers, "Observer", _TestPollingObserver)


_WAIT_SCHEDULE_ENVIRONMENT_NAMES = (
    "FORCE_PROMPT_CACHING_5M",
    "CLAUDE_CODE_PROMPT_CACHE_TTL",
    "CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL",
    "ENABLE_PROMPT_CACHING_1H",
    "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_MANTLE",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS",
)


@pytest.fixture(autouse=True)
def _reclaim_agents_server_logging(request: pytest.FixtureRequest) -> Iterator[None]:
    """`configure_logging`の標準エラー向けハンドラーは構築時の`sys.stderr`（試験中はpytestの取り込み用ストリーム）を保持する。
    回収しないと、ストリームが閉じた後も後続のテストの警告がそのハンドラーへ届き、書込に失敗する。
    pyfltr: allow-comment(外部制約)
    """
    if not request.path.is_relative_to(_PACKAGE_ROOT):
        yield
        return
    with isolated_agents_server_logging():
        yield


@pytest.fixture(autouse=True)
def _clear_wait_schedule_environment(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if not request.path.is_relative_to(_PACKAGE_ROOT):
        return
    for name in _WAIT_SCHEDULE_ENVIRONMENT_NAMES:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _single_execution_slot_in_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYFLTR_EXECUTION_SLOTS", "1")


@pytest.fixture(autouse=True)
def _databases_without_disk_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    agents_server_fixtures.skip_database_sync(monkeypatch)


@pytest.fixture(autouse=True)
def _reset_warning_context(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if not request.path.is_relative_to(_PACKAGE_ROOT):
        return
    monkeypatch.setattr(notice, "_warning_context", {"session_id": ""})


@pytest.fixture(autouse=True)
def _reset_api_credit_observations(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if not request.path.is_relative_to(_PACKAGE_ROOT):
        return
    monkeypatch.setattr(api_credits, "_observations", {})


@pytest.fixture(autouse=True)
def _reset_payg_spend_cache(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if not request.path.is_relative_to(_PACKAGE_ROOT):
        return
    monkeypatch.setattr(payg_budget, "_spend_cache", {})


@pytest.fixture(autouse=True)
def _fixed_codex_model_catalog(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """`codex`を導入していない継続的インテグレーションでは解決が失敗し、設定の解決を経由するprocess-loopなどのテストが対
    象外の理由で失敗する。 pyfltr: allow-comment(判断の理由)
    """
    if not request.path.is_relative_to(_PACKAGE_ROOT):
        return
    catalog = [
        {
            "model": f"gpt-6-{family}",
            "supportedReasoningEfforts": [{"reasoningEffort": effort} for effort in ("low", "medium", "high", "xhigh")],
        }
        for family in sorted(codex_models.FAMILIES)
    ]
    monkeypatch.setattr(codex_models, "list_models", lambda **_: catalog)


@pytest.fixture(autouse=True)
def _skip_end_turn_wait(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if not request.path.is_relative_to(_PACKAGE_ROOT):
        return
    monkeypatch.setattr(_transcript_scan, "wait_for_end_turn", lambda *_args, **_kwargs: None)


@pytest.fixture(autouse=True)
def _fixed_terminal_size(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if not request.path.is_relative_to(_PACKAGE_ROOT):
        return
    fixed = os.terminal_size((_FIXED_TERMINAL_WIDTH, 24))
    monkeypatch.setattr("shutil.get_terminal_size", lambda *_a, **_kw: fixed)


_TEST_WHOLE_CONTRACT_SESSION = "test-whole-contract-session"


@pytest.fixture(autouse=True)
def _resolvable_whole_contract(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    if not request.path.is_relative_to(_PACKAGE_ROOT):
        return
    original = launch_requests._conversation_temp
    created: list[pathlib.Path] = []

    def conversation_temp(session_id: str) -> pathlib.Path | None:
        if session_id != _TEST_WHOLE_CONTRACT_SESSION:
            return original(session_id)
        if not created:
            directory = tmp_path_factory.mktemp("whole-contract")
            (directory / "work-contract.md").write_text("目的: テスト用の全体要求\n", encoding="utf-8")
            created.append(directory)
        return created[0]

    monkeypatch.setattr(launch_requests, "_HANDOFF_SESSION", (_TEST_WHOLE_CONTRACT_SESSION,))
    monkeypatch.setattr(launch_requests, "_conversation_temp", conversation_temp)


@pytest.fixture(name="real_end_turn_wait")
def _real_end_turn_wait(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if request.path.is_relative_to(_PACKAGE_ROOT):
        monkeypatch.setattr(_transcript_scan, "wait_for_end_turn", _ORIGINAL_WAIT_FOR_END_TURN)


@pytest.fixture(autouse=True)
def _roomy_disk_for_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sweep, "_disk_usage", lambda _path: shutil._ntuple_diskusage(1000, 0, 1000))


@pytest.fixture(autouse=True)
def isolated_state_root(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    if not request.path.is_relative_to(_PACKAGE_ROOT / "_atk" / "managed_temp"):
        return
    cache_root = tmp_path / "managed-temp"
    cache_root.mkdir(mode=0o700)
    setattr_in_managed_temp_modules(monkeypatch, "_state_root_path", lambda: tmp_path / "external-state")
    setattr_in_managed_temp_modules(monkeypatch, "_temp_root_path", lambda: cache_root)


async def _skipped_plugin_preflight(_cwd: str) -> None:
    pass


async def _forbidden_backend_process(*args: Any, **_kwargs: Any) -> Any:
    raise _backend_process_forbidden(args)


def _backend_process_forbidden(args: tuple[Any, ...]) -> AssertionError:
    return AssertionError(f"テストが実バックエンドの子プロセスを起動しようとしました: {args}")


def _forbidden_claude_client(*args: Any, **_kwargs: Any) -> Any:
    raise _backend_process_forbidden(args)


@pytest.fixture
def _skip_plugin_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launch_requests, "check_plugin_commands", _skipped_plugin_preflight)


@pytest.fixture
def _forbid_backend_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """バックエンドを差し替えたエンジンが候補のエンジンと一致しないと、実バックエンドが`codex app-server`などを起動する。
    CLIを導入した開発機ではそれが成功して欠陥が隠れ、導入していないCIだけが失敗するため、起動そのものを失敗させて両環
    境の結果をそろえる。 pyfltr: allow-comment(判断の理由)
    """
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _forbidden_backend_process)
    monkeypatch.setattr(claude.ClaudeServerManager, "_default_client_factory", _forbidden_claude_client)


@pytest.fixture
def _short_start_availability_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server_manager, "START_AVAILABILITY_TIMEOUT", 0.05)


@pytest.fixture
def _owner_session_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*isolation.inherited_session_names(), *child_environment.THREAD_LIMITS):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def agents_server_isolation(
    monkeypatch: pytest.MonkeyPatch,
    _skip_plugin_preflight: None,
    _forbid_backend_process: None,
    _restore_session_listeners: None,
    _short_start_availability_timeout: None,
) -> None:
    agents_server_fixtures.supply_backend_credentials(monkeypatch)
    spawn = steward.spawn

    def isolated_spawn(module: str, *args: str, **kwargs: Any) -> Any:
        if module in {"steward", "runner"}:
            pytest.fail(f"試験から{module}を起動しようとした。stewardの起動を差し替えること")
        return spawn(module, *args, **kwargs)

    monkeypatch.setattr(steward, "spawn", isolated_spawn)


@pytest.fixture
def subscription_only_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_toolkit._atk import billing_connection
    from agent_toolkit._common import usage_settings
    from agent_toolkit._testing.config_support import zero_credit_cap

    def profile(engine: str) -> dict[str, object]:
        result = usage_settings.read_metadata(engine)
        account = result.get("account") or "fixture"
        return {
            **result,
            "account": account,
            "account_key": result.get("account_key") or account,
            "billing_account": account,
            "billing_observed_at": time.time(),
            "extra_usage_enabled": False,
            "individual_limit": zero_credit_cap(),
        }

    monkeypatch.setattr(billing_connection, "profile_for_launch", profile)


@pytest.fixture(name="index_path")
def _index_path(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    path = tmp_path / "cache" / "index.json"
    monkeypatch.setattr(plan_creation_times, "index_path", lambda: path)
    monkeypatch.setattr(plan_creation_times, "observed_creation_epoch", lambda st: float(st.st_mtime))
    return path


@pytest.fixture(name="make_clean_repo")
def _make_clean_repo() -> Callable[[pathlib.Path], pathlib.Path]:

    def _make(tmp_path: pathlib.Path, name: str = "clean") -> pathlib.Path:
        return _git_repository.init_repository(tmp_path / name, files={"file.txt": "clean"}, commit_message="init")

    return _make


session_environment = agents_server_fixtures.session_environment
browser_evidence_root = browser_evidence.browser_evidence_root
shared_serve_browser = browser_evidence.shared_serve_browser
shared_notification_browser = browser_evidence.shared_notification_browser
notification_browser = browser_evidence.notification_browser
diagnostic_log = agents_server_fixtures._diagnostic_log
codex_stable_plugin_roots = agents_server_fixtures._isolate_stable_plugin_roots
provider_environment = agents_server_fixtures._configure_provider_environment
_wait_environment = agents_server_fixtures._wait_environment
_restore_session_listeners = agents_server_fixtures._restore_session_listeners
recovered_previous_generations = agents_server_fixtures.recovered_previous_generations
leaf_git_commands = _git_repository.leaf_git_commands


@pytest_asyncio.fixture(loop_scope="session", name="browser")
async def _browser_fixture(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    tmp_path_factory: pytest.TempPathFactory,
    shared_serve_browser: Any,
    browser_evidence_root: pathlib.Path,
) -> AsyncGenerator[Any]:
    from agent_toolkit._testing import serve_browser_support

    async with serve_browser_support.open_browser(
        request, monkeypatch, tmp_path, tmp_path_factory, shared_serve_browser, browser_evidence_root
    ) as value:
        yield value


@pytest_asyncio.fixture(loop_scope="session", name="browser_harness")
async def _browser_harness_fixture(
    request: pytest.FixtureRequest, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, browser: Any
) -> AsyncGenerator[Any]:
    from agent_toolkit._testing import serve_browser_harness_support

    async with serve_browser_harness_support.open_browser_harness(request, tmp_path, monkeypatch, browser) as value:
        yield value


@pytest_asyncio.fixture(loop_scope="session", name="screen_harness")
async def _screen_harness_fixture(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, browser: Any, request: pytest.FixtureRequest
) -> AsyncGenerator[Any]:
    from agent_toolkit._testing import serve_browser_harness_support

    async with serve_browser_harness_support.open_screen_harness(tmp_path, monkeypatch, browser, request) as value:
        yield value


@pytest_asyncio.fixture(loop_scope="session", name="remote_sessions_harness")
async def _remote_sessions_harness_fixture(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, browser: Any
) -> AsyncGenerator[Any]:
    from agent_toolkit._testing import serve_browser_sessions_support

    async with serve_browser_sessions_support.open_remote_sessions_harness(tmp_path, monkeypatch, browser) as value:
        yield value


@pytest.fixture
def wi_creation_repositories(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from agent_toolkit._atk import config_settings

    monkeypatch.setenv(
        config_settings.config_env_name("repositories"),
        json.dumps(
            {
                "github.com/example/repo": {"edit": "awi"},
                "github.com/ignored/repo": {"edit": "awi"},
            }
        ),
    )


@pytest.fixture
def skip_initial_repository_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_toolkit._atk.serve import process_loop_remote

    collect = process_loop_remote._collect

    def without_counts(at: float | None, previous: Any) -> dict[str, Any]:
        return {"repositories": []} if at is None else collect(at, previous)

    monkeypatch.setattr(process_loop_remote, "_collect", without_counts)
