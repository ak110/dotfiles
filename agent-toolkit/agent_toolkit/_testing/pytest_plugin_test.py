import asyncio
import contextlib
import json
import os
import pathlib
import socket
import stat
import subprocess
import sys
import textwrap
from types import SimpleNamespace
from typing import Any, cast

import claude_agent_sdk
import psutil
import pytest

from agent_toolkit._agents_server import antigravity, backends
from agent_toolkit._common import storage_locations
from agent_toolkit._testing import (
    browser_evidence,
    git_repository,
    late_descendant,
    network_isolation,
    pytest_plugin,
    screen_test_selection,
)
from agent_toolkit._testing.pytest_plugin_support import _config, _run_child_pytest


@pytest.mark.windows
def test_browser_evidence_refuses_a_redirected_root(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, pytestconfig: pytest.Config
) -> None:
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(browser_evidence.tempfile, "gettempdir", lambda: str(tmp_path))
    uid = os.geteuid() if os.name == "posix" else None
    target = tmp_path / (f"atk-browser-evidence-{uid}" if uid is not None else "atk-browser-evidence")
    original = pathlib.Path.lstat

    def lstat(path: pathlib.Path) -> os.stat_result:
        actual = original(path)
        if path != target:
            return actual
        return cast(
            "os.stat_result",
            SimpleNamespace(
                st_mode=actual.st_mode,
                st_uid=actual.st_uid,
                st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
            ),
        )

    monkeypatch.setattr(pathlib.Path, "lstat", lstat)
    with pytest.raises(pytest.UsageError, match="自分だけが使う通常のディレクトリ"):
        browser_evidence.root_for_session(pytestconfig)
    assert list(target.iterdir()) == []


@pytest.mark.parametrize("location", ["local-default", "local-explicit", "ci"])
def test_browser_summary_distinguishes_failure_phase_and_evidence(tmp_path: pathlib.Path, location: str) -> None:
    (tmp_path / "conftest.py").write_text(
        textwrap.dedent("""\
            import os
            from pathlib import Path

            import pytest
            import pytest_asyncio

            from agent_toolkit._common import storage_locations
            from agent_toolkit._testing.serve_browser_support import _browser_fixture as browser
            from agent_toolkit._testing import pytest_plugin

            class FakeContext:
                def __init__(self, browser, number):
                    self.browser = browser
                    self.number = number
                    self.tracing = self
                    self.pages = [self]

                async def start(self, **kwargs):
                    pass

                def save(self, path):
                    if self.number == 2 and self.browser.mode in ("call-save-error", "save-only"):
                        path.write_text("partial")
                        raise OSError("保存失敗")
                    path.write_text("complete")

                async def evaluate(self, _script):
                    return []

                async def screenshot(self, *, path):
                    self.save(path)

                async def stop(self, *, path=None):
                    if path is not None:
                        self.save(path)

                async def unroute_all(self, *, behavior):
                    if self.number == 1 and self.browser.mode == "save-only":
                        raise RuntimeError("解除失敗")

                async def close(self, **kwargs):
                    self.browser.contexts.remove(self)
                    if self.number == 2 and self.browser.mode in ("teardown", "both"):
                        raise RuntimeError("close context")

            class FakeBrowser:
                def __init__(self, mode):
                    self.mode = mode
                    self.contexts = []

                async def new_context(self):
                    context = FakeContext(self, len(self.contexts) + 1)
                    self.contexts.append(context)
                    return context

            @pytest.fixture
            def shared_serve_browser(mode):
                if mode == "no-directory":
                    raise RuntimeError("shared browser startup")
                return FakeBrowser(mode)

            @pytest.fixture
            def shared_notification_browser():
                return FakeBrowser("call")

            @pytest_asyncio.fixture(loop_scope="session")
            async def prepared(browser, mode):
                await browser.new_context()
                await browser.new_context()
                if mode in ("setup", "both"):
                    raise RuntimeError("create context")

            def pytest_configure():
                account_home = Path(os.environ["HOME"])
                storage_locations.account_home = lambda: account_home
                storage_locations.real_user_locations.cache_clear()
                original = Path.write_text
                checks = iter(range(24))

                def write(path, body, *args, **kwargs):
                    if path.name == "failure.txt" and "[call-save-error]" in body:
                        original(path, "partial", *args, **kwargs)
                        raise OSError("詳細の保存失敗")
                    return original(path, body, *args, **kwargs)

                Path.write_text = write
                pytest_plugin._tracker_state = lambda: (42, 1.0, next(checks) != 15)
            """),
        encoding="utf-8",
    )
    probe = tmp_path / "probe_test.py"
    probe.write_text(
        textwrap.dedent("""\
            import pytest

            @pytest.mark.asyncio(loop_scope="session")
            @pytest.mark.parametrize("mode", [
                "no-directory", "setup", "call", "teardown", "both", "call-save-error", "save-only", "tracker", "closed-early",
                "closed-by-failure",
            ])
            async def test_probe(browser, prepared, mode):
                if mode in ("closed-early", "save-only"):
                    await browser.contexts[1].close()
                if mode == "closed-early":
                    raise RuntimeError("after close")
                if mode == "closed-by-failure":
                    try:
                        raise RuntimeError("browser operation")
                    finally:
                        await browser.contexts[1].close()
                if mode in ("call", "call-save-error"):
                    raise RuntimeError("browser operation")

            @pytest.mark.asyncio(loop_scope="session")
            async def test_separate_browser(notification_browser):
                await notification_browser.new_context()
                raise RuntimeError("browser operation")

            @pytest.mark.browser
            def test_unrecorded_browser():
                raise RuntimeError("browser operation")
            """),
        encoding="utf-8",
    )
    summary = tmp_path / "job-summary.md"
    account = tmp_path / "account"
    basetemp = tmp_path / "pytest"
    runner_temp = tmp_path / "runner-temp"
    os_temp = tmp_path / "os-temp"
    os_temp.mkdir()
    retained = None
    if location == "local-default" and os.name == "posix":
        retained = os_temp / f"atk-browser-evidence-{os.geteuid()}"
        retained.mkdir(mode=0o700)
        for number in range(5):
            (retained / f"run-{number}").mkdir()
        (retained / "run-0" / ".lock").write_text(str(os.getpid()), encoding="ascii")
    environment = {
        **os.environ,
        "HOME": str(account),
        "XDG_CACHE_HOME": str(account / ".cache"),
        "TMPDIR": str(os_temp),
        "TEMP": str(os_temp),
        "TMP": str(os_temp),
        "GITHUB_STEP_SUMMARY": str(summary),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYFLTR_CACHE_DIR": str(tmp_path / "pyfltr"),
    }
    for name in (
        "CI",
        "RUNNER_TEMP",
        "PYTEST_ADDOPTS",
        "PYTEST_CURRENT_TEST",
        storage_locations.TEST_ISOLATION_ENV,
        storage_locations.STORAGE_ROOT_ENV,
        storage_locations.ALLOW_USER_STORAGE_ENV,
    ):
        environment.pop(name, None)
    if location == "ci":
        environment.update(CI="1", RUNNER_TEMP=str(runner_temp))
    basetemp_args = [] if location == "local-default" else ["--basetemp", str(basetemp)]
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-rA",
            "-o",
            "addopts=",
            "-p",
            pytest_plugin.__name__,
            "-p",
            "pytest_asyncio.plugin",
            *basetemp_args,
            str(probe),
        ],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "PASSED probe_test.py::test_probe[save-only]" in result.stdout
    rows = [line.removeprefix("- ") for line in summary.read_text(encoding="utf-8").splitlines() if line.startswith("- ")]
    assert len(rows) == 11
    separate = next(line for line in rows if "test_separate_browser" in line)
    assert "trace: 1/1, PNG: 1" in separate and (pathlib.Path(separate.split(" / ")[2]) / "failure.txt").is_file()
    assert "証拠なし" in next(line for line in rows if "test_unrecorded_browser" in line)
    assert all(row in result.stdout for row in rows)
    cases = {
        "no-directory": ("準備", "証拠なし（保存先の作成前に失敗したか、証拠を取らずにブラウザーを使った）"),
        "setup": ("準備", "trace: 2/2, PNG: 2"),
        "call": ("試験中", "trace: 2/2, PNG: 2"),
        "teardown": ("後始末", "failure.txt: あり, trace: 0/2, PNG: 0"),
        "both": ("準備・後始末", "trace: 2/2, PNG: 2"),
        "call-save-error": ("試験中", "failure.txt: なし, trace: 1/2, PNG: 1"),
        "tracker": ("後始末", "failure.txt: あり, trace: 0/2, PNG: 0"),
        "closed-early": ("試験中", "trace: 2/2, PNG: 1"),
        "closed-by-failure": ("試験中", "trace: 2/2, PNG: 2"),
    }
    for mode, (phases, evidence) in cases.items():
        row = next(line for line in rows if f"[{mode}]" in line)
        assert f"{phases}（最初: {phases.split('・', maxsplit=1)[0]}）" in row and evidence in row
        if mode == "no-directory":
            assert len(row.split(" / ")) == 2
            continue
        detail_path = pathlib.Path(row.split(" / ")[2]) / "failure.txt"
        if location == "ci":
            assert detail_path.parent.parent == runner_temp
        else:
            assert detail_path.is_relative_to(os_temp)
            assert not detail_path.is_relative_to(basetemp)
        details = detail_path.read_text(encoding="utf-8")
        if mode == "call-save-error":
            assert all(
                reason in row for reason in ("2-0.png: 保存失敗", "2-trace.zip: 保存失敗", "failure.txt: 詳細の保存失敗")
            )
            assert details == "partial"
            assert (detail_path.parent / "2-0.png").read_text(encoding="utf-8") == "partial"
            assert (detail_path.parent / "2-trace.zip").read_text(encoding="utf-8") == "partial"
        else:
            assert [line.removeprefix("## ") for line in details.splitlines() if line.startswith("## ")] == phases.split("・")
            if mode == "tracker":
                assert "resource_tracker生存検査" in details
    evidence_root = runner_temp if location == "ci" else os_temp
    assert len(list(evidence_root.rglob("browser-failure-*"))) == 9
    assert not list((account / ".cache" / "agent-toolkit" / "managed-temp").rglob("browser-failure-*"))
    if retained is not None:
        assert {entry.name for entry in retained.glob("run-[0-9]*")} == {"run-0", "run-3", "run-4", "run-5"}


@pytest.mark.skipif(sys.platform == "win32", reason="ブラウザーの試験はPOSIXだけで実行する")
def test_browser_evidence_does_not_require_access_to_the_users_managed_temp(tmp_path: pathlib.Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (tmp_path / "conftest.py").write_text(
        textwrap.dedent(f"""\
            import pathlib
            import pytest
            from agent_toolkit._common import storage_locations

            storage_locations.account_home = lambda: pathlib.Path({str(home)!r})

            @pytest.fixture
            def _isolate_development_state():
                pass
            """),
        encoding="utf-8",
    )
    probe = tmp_path / "probe_test.py"
    probe.write_text(
        textwrap.dedent("""\
            import pytest
            from agent_toolkit._common import storage_locations

            def test_probe(browser_evidence_root):
                assert browser_evidence_root.is_dir()
                print("evidence:", browser_evidence_root)
                with pytest.raises(storage_locations.UserStorageRefused):
                    storage_locations.managed_temp_dir()
            """),
        encoding="utf-8",
    )
    environment = {"PATH": os.environ["PATH"], "HOME": str(home)}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-rP", "-o", "addopts=", "-p", pytest_plugin.__name__, str(probe)],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    evidence = pathlib.Path(result.stdout.split("evidence: ", 1)[1].splitlines()[0])
    assert not evidence.is_relative_to(home)


@pytest.mark.parametrize("engine", sorted(backends.SUPPORTED_ENGINES))
@pytest.mark.asyncio
@pytest.mark.usefixtures("subscription_only_backend")
async def test_forbid_backend_process_rejects_every_supported_backend(
    tmp_path: pathlib.Path, _forbid_backend_process: None, engine: str, monkeypatch: pytest.MonkeyPatch
) -> None:

    def unexpected_client(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("遮断フィクスチャがSDKへ到達した")

    async def unexpected_process(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("遮断フィクスチャがイベントループの子プロセス生成へ到達した")

    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", unexpected_client)
    monkeypatch.setattr(asyncio.get_running_loop(), "subprocess_exec", unexpected_process)
    if engine == "agy":
        monkeypatch.setattr(antigravity, "_delegation_binary", lambda _environment: "agy")
    backend = backends.create_backend(
        engine,
        {},
        asyncio.Condition(),
        expire_session=lambda _session_id: None,
        root_session_id=None,
        log_directory=tmp_path,
    )
    try:
        with pytest.raises(AssertionError, match="実バックエンドの子プロセス"):
            await backend.start("遮断確認", str(tmp_path), model="test/model", effort="low" if engine == "codex" else None)
    finally:
        await backend.close()


def test_target_plugin_root_accepts_renamed_standalone_package(tmp_path: pathlib.Path) -> None:
    standalone = tmp_path / "cached-agent-toolkit-vnext"
    (standalone / "agent_toolkit").mkdir(parents=True)
    (standalone / "agent_toolkit" / "__init__.py").touch()
    assert pytest_plugin._target_plugin_root(_config(standalone)) == standalone


@pytest.mark.parametrize("target_kind", ["plugin", "dotfiles"])
def test_validate_import_root_accepts_public_target_root(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, target_kind: str
) -> None:
    plugin = tmp_path / "dotfiles" / "agent-toolkit"
    loaded = plugin / "agent_toolkit" / "__init__.py"
    loaded.parent.mkdir(parents=True)
    loaded.touch()
    monkeypatch.setattr(pytest_plugin.agent_toolkit, "__file__", str(loaded))
    pytest_plugin._validate_import_root(_config(plugin if target_kind == "plugin" else plugin.parent))


@pytest.mark.parametrize("target_kind", ["plugin", "dotfiles"])
def test_validate_import_root_rejects_other_plugin(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, target_kind: str
) -> None:
    target = tmp_path / "dotfiles" / "agent-toolkit"
    foreign = tmp_path / "foreign" / "agent_toolkit" / "__init__.py"
    (target / "agent_toolkit").mkdir(parents=True)
    (target / "agent_toolkit" / "__init__.py").touch()
    foreign.parent.mkdir(parents=True)
    foreign.touch()
    monkeypatch.setattr(pytest_plugin.agent_toolkit, "__file__", str(foreign))
    root = target if target_kind == "plugin" else target.parent
    with pytest.raises(pytest.UsageError) as error:
        pytest_plugin._validate_import_root(_config(root))
    message = str(error.value)
    assert "loaded=" in message and "target=" in message


def test_validate_import_root_skips_external_fixture_root(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    foreign = tmp_path / "foreign" / "agent_toolkit" / "__init__.py"
    foreign.parent.mkdir(parents=True)
    foreign.touch()
    monkeypatch.setattr(pytest_plugin.agent_toolkit, "__file__", str(foreign))
    pytest_plugin._validate_import_root(_config(tmp_path / "fixture"))


def test_validate_import_root_skips_name_only_external_fixture(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    external = tmp_path / "agent-toolkit"
    external.mkdir()
    foreign = tmp_path / "foreign" / "agent_toolkit" / "__init__.py"
    foreign.parent.mkdir(parents=True)
    foreign.touch()
    monkeypatch.setattr(pytest_plugin.agent_toolkit, "__file__", str(foreign))
    pytest_plugin._validate_import_root(_config(external))


@pytest.mark.parametrize("mode", ["pass", "fail", "interrupt", "xdist", "explicit"])
def test_pytest_owns_fixture_directory_and_reclaims_children(tmp_path: pathlib.Path, mode: str) -> None:
    evidence = tmp_path / "evidence.json"
    probe = tmp_path / "probe_test.py"
    probe.write_text(
        textwrap.dedent(f"""\
            import json, pathlib, subprocess, sys
            import pytest
            from pyfltr.command import execution_slot

            def test_probe(tmp_path, pytestconfig):
                owner = execution_slot.read_owner()
                assert owner is not None
                child = subprocess.Popen([sys.executable, '-c', {late_descendant.held_source(tmp_path / "probe.release")!r}])
                pathlib.Path({str(evidence)!r}).write_text(json.dumps({{
                    'basetemp': str(pytestconfig.option.basetemp),
                    'fixture': str(tmp_path), 'pid': child.pid,
                }}), encoding='utf-8')
                {"raise KeyboardInterrupt" if mode == "interrupt" else "assert False" if mode == "fail" else "assert True"}
        """),
        encoding="utf-8",
    )
    environment = dict(os.environ)
    environment.pop("PYTEST_ADDOPTS", None)
    environment["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    environment["PYFLTR_CACHE_DIR"] = str(tmp_path / "pyfltr")
    argv = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-o", "addopts=", "-p", pytest_plugin.__name__]
    if mode == "xdist":
        argv.extend(["-p", "xdist.plugin", "-n", "2"])
    explicit = tmp_path / "pytest-verification-outer" / "fixtures" / "caller-owned"
    if mode == "explicit":
        explicit.parent.mkdir(parents=True)
        argv.extend(["--basetemp", str(explicit)])
    result = subprocess.run(
        [*argv, "--junitxml", str(tmp_path / "junit.xml"), str(probe)],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert result.returncode == {"fail": 1, "interrupt": 2}.get(mode, 0), result.stdout + result.stderr
    observed = json.loads(evidence.read_text(encoding="utf-8"))
    assert evidence.exists() and (tmp_path / "junit.xml").exists()
    assert pathlib.Path(observed["basetemp"]).exists() == (mode == "explicit")
    if mode != "explicit":
        base = pathlib.Path(observed["basetemp"])
        directory = next(path for path in (base, *base.parents) if path.name == "fixtures")
        assert not directory.parent.exists()
    with contextlib.suppress(psutil.NoSuchProcess):
        assert psutil.Process(observed["pid"]).status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)


def test_concurrent_controllers_keep_other_fixtures_and_saved_outputs(tmp_path: pathlib.Path) -> None:
    probe = tmp_path / "concurrent_test.py"
    probe.write_text(
        textwrap.dedent("""\
            import json, os, socket

            def test_probe(tmp_path, pytestconfig):
                (tmp_path / 'payload').write_text('実行中', encoding='utf-8')
                if os.environ.get('PROBE_PORT'):
                    with socket.create_connection(('127.0.0.1', int(os.environ['PROBE_PORT'])), timeout=30) as peer:
                        peer.sendall((json.dumps({'base': str(pytestconfig.option.basetemp)}) + '\\n').encode())
                        assert peer.recv(1) == b'x'
                print('保存する標準出力')
                import sys
                print('保存する標準エラー', file=sys.stderr)
        """),
        encoding="utf-8",
    )
    environment = dict(os.environ)
    environment.pop("PYTEST_ADDOPTS", None)
    environment["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"

    environment["PYFLTR_CACHE_DIR"] = str(tmp_path / "second-slot")
    argv = [sys.executable, "-m", "pytest", "-q", "-s", "-o", "addopts=", "-p", pytest_plugin.__name__]
    argv.append(str(probe))
    saved_paths = [(tmp_path / f"controller-{number}.stdout", tmp_path / f"controller-{number}.stderr") for number in (0, 1)]
    with contextlib.ExitStack() as stack, socket.socket() as listener:
        streams = [
            (stack.enter_context(output.open("w", encoding="utf-8")), stack.enter_context(error.open("w", encoding="utf-8")))
            for output, error in saved_paths
        ]
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(30)
        first_environment = {
            **environment,
            "PROBE_PORT": str(listener.getsockname()[1]),
            "PYFLTR_CACHE_DIR": str(tmp_path / "first-slot"),
        }
        with subprocess.Popen(
            argv,
            cwd=tmp_path,
            env=first_environment,
            stdout=streams[0][0],
            stderr=streams[0][1],
            text=True,
            encoding="utf-8",
        ) as first:
            try:
                peer, _address = listener.accept()
                with peer:
                    peer.settimeout(30)
                    data = b""
                    while not data.endswith(b"\n"):
                        part = peer.recv(4096)
                        assert part, "最初のコントローラーが所有領域の通知前に終了した"
                        data += part
                    base = pathlib.Path(json.loads(data)["base"])
                    assert base.exists()
                    second = subprocess.run(
                        argv,
                        cwd=tmp_path,
                        env=environment,
                        stdout=streams[1][0],
                        stderr=streams[1][1],
                        text=True,
                        encoding="utf-8",
                        timeout=60,
                        check=False,
                    )
                    assert second.returncode == 0, [path.read_text(encoding="utf-8") for path in saved_paths[1]]
                    assert base.exists()
                    peer.sendall(b"x")
                first.wait(timeout=60)
                assert first.returncode == 0, [path.read_text(encoding="utf-8") for path in saved_paths[0]]
            finally:
                if first.poll() is None:
                    first.terminate()
                    first.wait(timeout=30)
    assert not base.exists()
    for output, error in saved_paths:
        assert "1 passed" in output.read_text(encoding="utf-8")
        assert "保存する標準エラー" in error.read_text(encoding="utf-8")


@pytest.mark.parametrize("parent_first", [False, True])
def test_collection_order_preserves_isolation_and_overrides(tmp_path: pathlib.Path, parent_first: bool) -> None:
    package = tmp_path / "sample"
    for suffix in ("", "_atk", "_atk/managed_temp", "_atk/wi", "_atk/wi/mutations"):
        directory = package / suffix
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "__init__.py").touch()

    (tmp_path / "conftest.py").write_text(
        textwrap.dedent("""\
            import os
            import pathlib
            from agent_toolkit._testing import pytest_plugin, shared_fixtures
            from agent_toolkit._hooks import notice

            def pytest_configure(config):
                shared_fixtures._PACKAGE_ROOT = pathlib.Path(__file__).parent / "sample"
                os.environ["FORCE_PROMPT_CACHING_5M"] = "outside"
                os.environ["AI_AGENT"] = "outside"
                os.environ["XDG_STATE_HOME"] = str(pathlib.Path(__file__).parent / "outside-state")
                notice._warning_context = {"session_id": "outside"}
        """),
        encoding="utf-8",
    )
    (tmp_path / "probe.py").write_text(
        textwrap.dedent("""\
            import os
            import pathlib
            import shutil
            import tempfile
            from agent_toolkit._common import codex_models
            from agent_toolkit._hooks import notice, transcript_scan
            from agent_toolkit._atk.managed_temp import paths as registry

            original_models = codex_models.list_models
            original_wait = transcript_scan.wait_for_end_turn
            original_terminal = shutil.get_terminal_size
            original_state = registry._state_root_path

            def common():
                assert "FORCE_PROMPT_CACHING_5M" not in os.environ
                assert notice._warning_context == {"session_id": ""}
                assert codex_models.list_models is not original_models
                assert codex_models.list_models()
                assert transcript_scan.wait_for_end_turn is not original_wait
                assert shutil.get_terminal_size().columns == 200

            def outside():
                assert os.environ["FORCE_PROMPT_CACHING_5M"] == "outside"
                assert notice._warning_context["session_id"] == "outside"
                assert codex_models.list_models is original_models
                assert transcript_scan.wait_for_end_turn is original_wait
                assert shutil.get_terminal_size is original_terminal
                unchanged_subdirectories()

            def unchanged_subdirectories():
                assert registry._state_root_path is original_state
                assert "AI_AGENT" not in os.environ
                assert pathlib.Path(os.environ["XDG_STATE_HOME"]).name != "outside-state"

            def managed(tmp_path):
                common()
                assert registry._state_root_path() == tmp_path / "external-state"
                assert registry._temp_root_path() == tmp_path / "managed-temp"

            def mutations(tmp_path):
                common()
                unchanged_subdirectories()
                assert pathlib.Path(tempfile.gettempdir()) != tmp_path / "temp"
        """),
        encoding="utf-8",
    )

    common = "import probe\n\ndef test_common():\n    probe.common()\n    probe.unchanged_subdirectories()\n"
    managed = "import probe\n\ndef test_managed(tmp_path):\n    probe.managed(tmp_path)\n"
    mutations = "import probe\n\ndef test_mutations(tmp_path):\n    probe.mutations(tmp_path)\n"
    files = {
        "sample/first_test.py": common,
        "sample/_atk/managed_temp/first_test.py": managed,
        "sample/_atk/wi/mutations/first_test.py": mutations,
        "outside_test.py": "import probe\n\ndef test_outside():\n    probe.outside()\n",
        "sample/last_test.py": common,
        "sample/_atk/managed_temp/last_test.py": managed,
        "sample/_atk/wi/mutations/last_test.py": mutations,
        "sample/override_test.py": textwrap.dedent("""\
            import os
            import shutil
            import probe
            from agent_toolkit._hooks import transcript_scan

            def test_overrides(monkeypatch, real_end_turn_wait):
                monkeypatch.setattr(shutil, "get_terminal_size", lambda **kwargs: os.terminal_size((73, 24)))
                assert shutil.get_terminal_size().columns == 73
                assert transcript_scan.wait_for_end_turn is probe.original_wait
        """),
    }
    for relative, content in files.items():
        (tmp_path / relative).write_text(content, encoding="utf-8")
    order = list(files)
    if parent_first:
        order.remove("outside_test.py")
        order.insert(0, "outside_test.py")
    environment = dict(os.environ)
    environment.pop("PYTEST_ADDOPTS", None)
    environment["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-v",
            "-p",
            "no:cacheprovider",
            "-o",
            "addopts=",
            "-p",
            "agent_toolkit._testing.pytest_plugin",
            *order,
        ],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=45,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "8 passed" in result.stdout


@pytest.mark.parametrize(
    "before,after,failed",
    [
        ((None, None, False), (None, None, False), False),
        ((None, None, False), (7, 1.0, True), False),
        ((7, 1.0, True), (7, 1.0, True), False),
        ((7, 1.0, True), (7, 1.0, False), True),
        ((7, 1.0, True), (7, 2.0, True), True),
        ((None, None, False), (7, None, False), True),
        ((7, None, False), (7, None, False), False),
    ],
)
def test_tracker_guard_classifies_generation_boundary(monkeypatch: pytest.MonkeyPatch, before, after, failed) -> None:
    snapshots = iter([before, after])
    monkeypatch.setattr(pytest_plugin, "_tracker_state", lambda: next(snapshots))
    reports = []
    item = SimpleNamespace(
        nodeid="probe",
        location=("probe.py", 1, "probe"),
        ihook=SimpleNamespace(pytest_runtest_logreport=lambda **kwargs: reports.append(kwargs["report"])),
    )
    protocol = pytest_plugin.pytest_runtest_protocol(cast(pytest.Item, item), None)
    next(protocol)
    with pytest.raises(StopIteration):
        protocol.send(None)
    assert bool(reports) is failed
    if failed:
        assert reports[0].nodeid == "probe" and reports[0].when == "teardown"


@pytest.mark.skipif(sys.platform == "win32", reason="pytest-timeoutのシグナル方式だけが主スレッドで時間切れを扱う")
@pytest.mark.timeout(60)
def test_timeout_report_names_what_async_test_awaits(tmp_path: pathlib.Path) -> None:
    probe = tmp_path / "probe_test.py"
    probe.write_text(
        textwrap.dedent("""\
            import asyncio
            import pytest

            async def child_ready(event):
                await event.wait()

            @pytest.mark.asyncio
            @pytest.mark.timeout(1)
            async def test_probe():
                await child_ready(asyncio.Event())
            """),
        encoding="utf-8",
    )
    environment = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYFLTR_CACHE_DIR": str(tmp_path / "pyfltr")}
    environment.pop("PYTEST_ADDOPTS", None)
    environment.pop("PYTEST_TIMEOUT", None)
    plugins = ["-p", pytest_plugin.__name__, "-p", "pytest_asyncio.plugin", "-p", "pytest_timeout"]
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-o", "addopts=", *plugins, str(probe)],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Timeout" in result.stdout
    assert "in async child_ready()" in result.stdout, result.stdout


@pytest.mark.parametrize(
    ("short", "markexpr", "maxprocesses", "expected_numprocesses", "expected_maxprocesses"),
    [(False, "", None, 4, 3), (False, "browser", None, 4, 1), (False, "", 2, 4, 2), (True, "", None, 0, 3)],
)
def test_cmdline_main_limits_workers_and_runs_short_runs_without_workers(
    monkeypatch: pytest.MonkeyPatch,
    short: bool,
    markexpr: str,
    maxprocesses: int | None,
    expected_numprocesses: int,
    expected_maxprocesses: int,
) -> None:
    monkeypatch.setattr(pytest_plugin, "_is_short_run", lambda config: short)
    monkeypatch.setattr(screen_test_selection, "select_named_screen_tests", lambda config: None)
    monkeypatch.setattr(pytest_plugin, "_isolate_browser_run", lambda config: None)
    monkeypatch.setattr(pytest_plugin.worker_budget, "host_worker_limit", lambda *, browser: 1 if browser else 3)
    monkeypatch.delenv(pytest_plugin.short_pytest.LAUNCH_ENV, raising=False)
    option = SimpleNamespace(numprocesses=4, maxprocesses=maxprocesses, collectonly=False, markexpr=markexpr)
    config = SimpleNamespace(option=option, stash={}, args_source=pytest.Config.ArgsSource.TESTPATHS)
    hook = pytest_plugin.pytest_cmdline_main(cast(Any, config))
    next(hook)
    assert (config.option.numprocesses, config.option.maxprocesses) == (expected_numprocesses, expected_maxprocesses)
    assert config.stash[pytest_plugin._SHORT_RUN] is short


@pytest.mark.parametrize(
    ("targets", "branch", "delegated", "ci", "reject"),
    [
        ([], "lane", True, False, True),
        (["agent-toolkit", "pytools", "scripts"], "lane", True, False, True),
        (["./pytools/"], "lane", True, False, True),
        (["sample_test.py", "scripts"], "lane", True, False, True),
        (["."], "lane", True, False, True),
        (["agent-toolkit/sub"], "lane", True, False, False),
        (["scripts/sample_test.py::test_sample"], "lane", True, False, False),
        ([], "lane", False, False, False),
        ([], "lane", True, True, False),
        *[([], branch, True, False, False) for branch in ("develop", "master", "main")],
    ],
)
def test_lane_targets(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    targets: list[str],
    branch: str,
    delegated: bool,
    ci: bool,
    reject: bool,
) -> None:
    monkeypatch.setenv("CI", "true" if ci else "")
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "owner" if delegated else "")
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.setattr(screen_test_selection._git_command, "optional_stdout", lambda args, cwd: branch + "\n")
    config = cast(
        pytest.Config,
        SimpleNamespace(
            rootpath=tmp_path,
            invocation_params=SimpleNamespace(dir=tmp_path),
            args=targets or ["tests"],
            args_source=pytest.Config.ArgsSource.ARGS if targets else pytest.Config.ArgsSource.TESTPATHS,
            option=SimpleNamespace(markexpr="not browser and not perf_controls", keyword="", collectonly=False),
        ),
    )
    with (
        pytest.raises(pytest.UsageError, match="変更した試験ファイル.*scripts/ci_candidate.py")
        if reject
        else contextlib.nullcontext()
    ):
        screen_test_selection.check_lane_targets(config)


_SCREEN = "agent-toolkit/agent_toolkit/_atk/serve/browser_x_test.py"


@pytest.mark.parametrize(
    ("targets", "marks", "changes", "reject"),
    [
        ([f"{_SCREEN}::test_{index}" for index in range(6)], "browser", {}, True),
        ([f"{_SCREEN}::test_a"], "browser", {}, False),
        ([_SCREEN], "browser", {"keyword": "test_a"}, False),
        ([_SCREEN], "browser", {"collectonly": True}, False),
        ([_SCREEN], "not browser and not perf_controls", {}, False),
        (["pytools/dirsize_browser_test.py"], "browser", {}, False),
        ([_SCREEN], "browser", {"branch": "develop"}, False),
        ([_SCREEN], "browser", {"delegated": False}, False),
        ([_SCREEN], "browser", {"ci": True}, False),
    ],
)
def test_lane_limits_the_number_of_browser_test_names(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    targets: list[str],
    marks: str,
    changes: dict[str, Any],
    reject: bool,
) -> None:
    monkeypatch.setenv("CI", "true" if changes.get("ci") else "")
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "owner" if changes.get("delegated", True) else "")
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.setattr(
        screen_test_selection._git_command, "optional_stdout", lambda args, cwd: changes.get("branch", "lane") + "\n"
    )
    option = SimpleNamespace(markexpr=marks, keyword=changes.get("keyword", ""), collectonly=changes.get("collectonly", False))
    config = cast(
        pytest.Config,
        SimpleNamespace(
            rootpath=tmp_path,
            invocation_params=SimpleNamespace(dir=tmp_path),
            args=targets,
            args_source=pytest.Config.ArgsSource.ARGS,
            option=option,
        ),
    )
    expected = pytest.raises(pytest.UsageError, match="画面の試験.*scripts/ci_candidate.py")
    with expected if reject else contextlib.nullcontext():
        screen_test_selection.check_lane_targets(config)


@pytest.mark.parametrize(
    ("targets", "selected"),
    [
        (["five"], None),
        (["six"], 6),
        (["five", "one"], 6),
        (["."], 12),
    ],
    ids=["five", "six", "total-six", "directory"],
)
def test_lane_decides_browser_files_by_the_number_of_tests(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, targets: list[str], selected: int | None
) -> None:
    serve = tmp_path / "agent-toolkit" / "agent_toolkit" / "_atk" / "serve"
    serve.mkdir(parents=True)
    for name, count in {"one": 1, "five": 5, "six": 6}.items():
        tests = "".join(f"\n\ndef test_{index}():\n    pass\n" for index in range(count))
        (serve / f"browser_{name}_test.py").write_text(
            f"import pytest\n\npytestmark = [pytest.mark.browser]\n{tests}", encoding="utf-8"
        )
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
    git_repository.init_repository(tmp_path, initial_branch="lane")
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("AGENT_TOOLKIT_OWNER_SESSION", "owner")
    monkeypatch.setenv(network_isolation.ISOLATED_ENV, "1000")
    monkeypatch.delenv("_PYFLTR_PYTEST_MARK_REPORT", raising=False)
    paths = [str(serve if target == "." else serve / f"browser_{target}_test.py") for target in targets]

    result = _run_child_pytest(
        tmp_path,
        "-o",
        "addopts=-m 'not browser' -n 1 --dist=worksteal",
        "-p",
        "xdist.plugin",
        "-q",
        "-m",
        "browser",
        *paths,
    )

    output = result.stdout + result.stderr
    if selected is None:
        assert result.returncode == pytest.ExitCode.OK, output
        assert "5 passed" in result.stdout, output
    else:
        assert result.returncode == pytest.ExitCode.USAGE_ERROR, output
        assert f"選ばれた試験は{selected}件" in output and "scripts/ci_candidate.py" in output
        assert "passed" not in result.stdout, output


@pytest.mark.parametrize(
    ("workers", "arguments", "outcome", "command"),
    [
        (True, ["screen_test.py::test_first"], "1 passed", None),
        (True, ["plain_test.py", "screen_test.py"], "1 passed", "pytest -m browser screen_test.py"),
        (False, ["screen_test.py"], "2 passed", None),
        (False, ["mixed_test.py"], "1 passed", "pytest -m browser mixed_test.py"),
        (False, ["slow_test.py"], "1 deselected", "pytest -m perf_controls slow_test.py"),
        (False, ["-k", "first or plain", "plain_test.py", "screen_test.py"], "1 passed", "-k 'first or plain' screen_test.py"),
        (False, ["."], "2 passed", None),
    ],
    ids=["one-xdist", "mixed-xdist", "file", "marked", "perf", "keyword", "directory"],
)
def test_named_tests_excluded_by_default_run_or_are_announced(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    workers: bool,
    arguments: list[str],
    outcome: str,
    command: str | None,
) -> None:
    screens = "def test_first():\n    pass\n\n\ndef test_second():\n    pass\n"
    contents = {
        "screen_test.py": f"import pytest\n\npytestmark = [pytest.mark.browser]\n\n\n{screens}",
        "plain_test.py": "def test_plain():\n    pass\n",
        "mixed_test.py": "import pytest\n\n\n@pytest.mark.browser\ndef test_marked():\n    pass\n\n\n"
        "def test_other():\n    pass\n",
        "slow_test.py": "import pytest\n\n\n@pytest.mark.perf_controls\ndef test_slow():\n    pass\n",
    }
    for name, content in contents.items():
        (tmp_path / name).write_text(content, encoding="utf-8")
    monkeypatch.setenv(network_isolation.ISOLATED_ENV, "1000")
    monkeypatch.delenv("_PYFLTR_PYTEST_MARK_REPORT", raising=False)
    result = _run_child_pytest(
        tmp_path,
        "-o",
        "addopts=-m 'not browser and not perf_controls' -n 1 --dist=worksteal",
        *(["-p", "xdist.plugin"] if workers else []),
        *["-q", *arguments],
    )
    *_, before, last = result.stdout.splitlines()
    assert outcome in (before if command else last), result.stdout + result.stderr
    assert command is None or command in last
    assert "動いていません" not in (before if command else result.stdout)


def test_named_file_with_syntax_error_is_reported_by_collection(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "broken_test.py").write_text("import os\n\ndef test_a(:\n    pass\n", encoding="utf-8")
    (tmp_path / "plain_test.py").write_text("def test_plain():\n    pass\n", encoding="utf-8")
    monkeypatch.setenv(network_isolation.ISOLATED_ENV, "1000")
    monkeypatch.delenv("_PYFLTR_PYTEST_MARK_REPORT", raising=False)
    result = _run_child_pytest(tmp_path, "-o", "addopts=-m 'not browser'", "broken_test.py", "plain_test.py")
    assert result.returncode == pytest.ExitCode.INTERRUPTED, result.stdout + result.stderr
    assert "ERROR collecting broken_test.py" in result.stdout and 'broken_test.py", line 3' in result.stdout
