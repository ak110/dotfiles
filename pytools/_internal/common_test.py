import io
import json
import os
import re
import subprocess
import sys
import time
import types
import typing
from pathlib import Path

import psutil
import pytest
from agent_toolkit._testing import late_descendant

from pytools._internal import common


def _holds_resources(process: psutil.Process) -> bool:
    try:
        return process.is_running() and process.status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)
    except psutil.NoSuchProcess:
        return False


def test_process_scope_reports_residual_identifier_and_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    process = types.SimpleNamespace(stdin=None, stdout=io.BytesIO(), stderr=io.BytesIO(), poll=lambda: None)
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: process)
    monkeypatch.setattr(common, "stop_owned_process", lambda _process: (["12345: fixture-command --child"], []))
    with pytest.raises(common.ProcessReclaimError) as raised, common.process_scope(["fixture-command"]):
        pass
    assert process.stdout.closed and process.stderr.closed
    message = str(raised.value)
    assert "12345: fixture-command --child" in message
    assert "表示されたPIDと起動コマンドを確認" in message
    assert "終了してから呼出元を再実行" in message
    assert "dotfilesの管理者へ報告" in message


class TestResolveUvPath:
    """``resolve_uv_path``の公式導入先優先とPATHフォールバックを検証する。"""

    def test_prefers_local_bin(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        uv = tmp_path / ".local" / "bin" / "uv"
        monkeypatch.setattr(common.Path, "home", lambda: tmp_path)
        monkeypatch.setattr(common, "resolve_executable", lambda *_args, **_kwargs: uv)

        assert common.resolve_uv_path() == uv

    def test_falls_back_to_path_lookup(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setattr(common.Path, "home", lambda: tmp_path)
        monkeypatch.setattr(
            common,
            "resolve_executable",
            lambda *_args, **_kwargs: Path("/opt/uv/bin/uv"),
        )

        assert common.resolve_uv_path() == Path("/opt/uv/bin/uv")

    def test_returns_none_when_uv_is_missing(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setattr(common.Path, "home", lambda: tmp_path)
        monkeypatch.setattr(common, "resolve_executable", lambda *_args, **_kwargs: None)

        assert common.resolve_uv_path() is None


class TestResolveExecutable:
    @staticmethod
    def _fake_which(name: str, *, path: str | None = None) -> str | None:
        assert path is not None
        candidate = Path(path) / name
        return str(candidate) if candidate.is_file() else None

    def test_prefers_explicit_directory_before_path(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        preferred = tmp_path / "preferred"
        path_directory = tmp_path / "path"
        preferred.mkdir()
        path_directory.mkdir()
        (preferred / "claude").touch()
        (path_directory / "claude").touch()
        monkeypatch.setenv("PATH", str(path_directory))
        monkeypatch.setattr(common.shutil, "which", self._fake_which)

        assert common.resolve_executable("claude", preferred_directories=(preferred,)) == preferred / "claude"

    def test_missing_preferred_directory_falls_back_to_path(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        path_directory = tmp_path / "path"
        path_directory.mkdir()
        (path_directory / "codex").touch()
        monkeypatch.setenv("PATH", str(path_directory))
        monkeypatch.setattr(common.shutil, "which", self._fake_which)

        assert common.resolve_executable("codex", preferred_directories=(tmp_path / "missing",)) == path_directory / "codex"

    def test_custom_mise_data_dir_excludes_only_custom_shims(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        default_shims = tmp_path / ".local" / "share" / "mise" / "shims"
        custom_shims = tmp_path / "custom-mise" / "shims"
        real_bin = tmp_path / "real"
        for directory in (default_shims, custom_shims, real_bin):
            directory.mkdir(parents=True)
            (directory / "claude").touch()
        monkeypatch.setattr(common.Path, "home", lambda: tmp_path)
        monkeypatch.setenv("MISE_DATA_DIR", str(tmp_path / "custom-mise"))
        monkeypatch.setenv("PATH", os.pathsep.join((str(custom_shims), str(default_shims), str(real_bin))))
        monkeypatch.setattr(common.shutil, "which", self._fake_which)

        assert common.resolve_executable("claude") == default_shims / "claude"

    def test_returns_none_when_only_mise_shim_exists(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        shims = tmp_path / "mise" / "shims"
        shims.mkdir(parents=True)
        (shims / "uv").touch()
        monkeypatch.setenv("MISE_DATA_DIR", str(tmp_path / "mise"))
        monkeypatch.setenv("PATH", str(shims))
        monkeypatch.setattr(common.shutil, "which", self._fake_which)

        assert common.resolve_executable("uv") is None

    def test_windows_local_app_data_shims_are_excluded(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        shims = tmp_path / "local-app-data" / "mise" / "shims"
        real_bin = tmp_path / "real"
        shims.mkdir(parents=True)
        real_bin.mkdir()
        (shims / "codex").touch()
        (real_bin / "codex").touch()
        monkeypatch.delenv("MISE_DATA_DIR", raising=False)
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-app-data"))
        monkeypatch.setenv("PATH", os.pathsep.join((str(shims), str(real_bin))))
        monkeypatch.setattr(common.sys, "platform", "win32")
        monkeypatch.setattr(common.shutil, "which", self._fake_which)

        assert common.resolve_executable("codex") == real_bin / "codex"


class TestRunSubprocess:
    def test_explicit_code_page_preserves_powershell_diagnostic(self) -> None:
        """PowerShell 5.1相当のCP932診断を文字化けさせずに受け取る。"""
        message = "失効の関数は証明書の失効を確認できませんでした。"
        script = f"import sys; sys.stderr.buffer.write({message!r}.encode('cp932'))"
        result = common.run_subprocess([sys.executable, "-c", script], encoding="cp932")
        assert result is not None and result.returncode == 0
        assert result.stderr == message

    def test_stdin_is_devnull_and_env_inherits_when_no_overrides(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setenv("COMMON_TEST_VALUE", "inherited")
        result = common.run_subprocess(
            [sys.executable, "-c", "import os,sys; print(repr(sys.stdin.read())); print(os.environ['COMMON_TEST_VALUE'])"]
        )
        assert result is not None and result.returncode == 0
        assert result.stdout == "''\ninherited\n"

    @pytest.mark.parametrize(
        ("overrides", "preset_env", "expected_subset"),
        [
            ({}, {"PRESET": "keep"}, {"PRESET": "keep"}),
            ({"NEW_KEY": "1"}, {"PRESET": "keep"}, {"PRESET": "keep", "NEW_KEY": "1"}),
            ({"EXISTING": "after"}, {"EXISTING": "before"}, {"EXISTING": "after"}),
        ],
    )
    def test_env_overrides_merge_with_os_environ(
        self,
        monkeypatch: pytest.MonkeyPatch,
        overrides: dict[str, str],
        preset_env: dict[str, str],
        expected_subset: dict[str, str],
    ):
        for key, value in preset_env.items():
            monkeypatch.setenv(key, value)
        result = common.run_subprocess(
            [sys.executable, "-c", "import json,os; print(json.dumps(dict(os.environ)))"], env_overrides=overrides
        )
        assert result is not None and result.returncode == 0
        env = json.loads(result.stdout)
        for key, value in expected_subset.items():
            assert env[key] == value

        for key, value in os.environ.items():
            if key in overrides:
                continue
            assert env.get(key) == value


def test_run_subprocess_timeout_stops_grandchildren(monkeypatch, tmp_path):
    """時間上限の失敗を返す時点で、準備済みの子孫が解放されている。"""
    ready = tmp_path / "child.ready"
    started: list[psutil.Process] = []

    class ReadyPopen(subprocess.Popen):
        def communicate(self, input=None, timeout=None):
            if timeout is not None:
                deadline = time.monotonic() + 30
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert ready.exists(), "孫の準備が時間内に完了しなかった"
                parent = psutil.Process(self.pid)
                started.extend([parent, *parent.children(recursive=True)])
            return super().communicate(input, timeout=timeout)

    child = late_descendant.held_source(ready.with_suffix(".release"))
    parent = f"import subprocess,sys; subprocess.Popen([sys.executable,'-c',{child!r}]).wait(timeout=120)"
    monkeypatch.setattr(subprocess, "Popen", ReadyPopen)
    try:
        assert common.run_subprocess([sys.executable, "-c", parent], timeout=0.05) is None
        assert started
        assert not [p for p in started if _holds_resources(p)]
    finally:
        for process in started:
            if process.is_running():
                process.kill()


def _ready_timeout_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    release = tmp_path / "timed.release"
    argv = [sys.executable, "-c", late_descendant.held_source(release)]
    communicate = subprocess.Popen.communicate

    def ready_communicate(self, input_data=None, timeout=None):
        if self.args == argv and timeout is not None:
            deadline = time.monotonic() + 30
            while not release.with_suffix(".ready").exists():
                assert self.poll() is None and time.monotonic() < deadline
                time.sleep(0.01)
        return communicate(self, input_data, timeout=timeout)

    monkeypatch.setattr(subprocess.Popen, "communicate", ready_communicate)
    return argv


def test_run_subprocess_timeout_reports_limit_and_network_check(
    caplog: pytest.LogCaptureFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """時間上限の診断は上限秒数とネットワーク到達などの確認を示し、起動失敗向けのアクセス権の確認を案内しない。"""
    argv = _ready_timeout_argv(tmp_path, monkeypatch)
    with caplog.at_level("INFO"):
        assert common.run_subprocess(argv, timeout=0.05, tag="fixture") is None
    assert "0.05秒以内に終わらず中断した" in caplog.text
    assert "ネットワーク到達" in caplog.text
    assert "アクセス権" not in caplog.text


_LEADER_EXITED_CHILD = """
import ctypes, pathlib, signal, sys, threading, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
def hold():
    deadline = time.monotonic() + 120
    while not pathlib.Path(sys.argv[1] + '.release').exists():
        assert time.monotonic() < deadline
        time.sleep(0.01)
threading.Thread(target=hold).start()
pathlib.Path(sys.argv[1]).touch()
ctypes.CDLL(None).pthread_exit(None)
"""


@pytest.mark.skipif(sys.platform != "linux", reason="pthread_exitで主スレッドだけを終了させる再現はLinux限定")
@pytest.mark.timeout(20)
def test_stop_process_tree_reaps_child_whose_leader_is_zombie(tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    with subprocess.Popen([sys.executable, "-c", _LEADER_EXITED_CHILD, str(ready)]) as process:
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and not (
                ready.exists() and psutil.Process(process.pid).status() == psutil.STATUS_ZOMBIE
            ):
                time.sleep(0.01)
            assert psutil.Process(process.pid).status() == psutil.STATUS_ZOMBIE, "リーダーがzombie表示にならなかった"
            assert process.poll() is None

            assert common.stop_owned_process(process)[0] == []
            assert process.poll() is not None
        finally:
            if process.poll() is None:
                process.kill()


class TestCollectValueOnlyUpdates:
    def test_identical_returns_empty(self):
        assert common._collect_value_only_updates({"a": 1}, {"a": 1}) == {}  # noqa: SLF001

    def test_scalar_change_returns_path_mapping(self):
        result = common._collect_value_only_updates({"a": 1}, {"a": 2})  # noqa: SLF001
        assert result == {("a",): 2}

    def test_nested_scalar_change(self):
        result = common._collect_value_only_updates(  # noqa: SLF001
            {"outer": {"inner": 1}},
            {"outer": {"inner": 2}},
        )
        assert result == {("outer", "inner"): 2}

    def test_key_addition_returns_none(self):
        assert common._collect_value_only_updates({"a": 1}, {"a": 1, "b": 2}) is None  # noqa: SLF001

    def test_key_deletion_returns_none(self):
        assert common._collect_value_only_updates({"a": 1, "b": 2}, {"a": 1}) is None  # noqa: SLF001

    def test_list_change_returns_none(self):
        assert common._collect_value_only_updates({"a": [1, 2]}, {"a": [1, 3, 2]}) is None  # noqa: SLF001

    def test_list_same_returns_empty(self):
        assert common._collect_value_only_updates({"a": [1, 2]}, {"a": [1, 2]}) == {}  # noqa: SLF001

    def test_type_change_returns_none(self):
        assert common._collect_value_only_updates({"a": {"b": 1}}, {"a": "string"}) is None  # noqa: SLF001

    def test_multiple_scalar_changes(self):
        """複数のスカラー変更が同時に検出される。"""
        result = common._collect_value_only_updates(  # noqa: SLF001
            {"a": 1, "b": 2, "c": {"d": 3}},
            {"a": 10, "b": 2, "c": {"d": 30}},
        )
        assert result == {("a",): 10, ("c", "d"): 30}


class TestAtomicWriteBytes:
    """`atomic_write_bytes()`の原子的置換・パーミッション設定・失敗時温存を検証する。"""

    def test_writes_content_and_sets_executable_mode(self, tmp_path: Path):
        target = tmp_path / "bin" / "tool"
        assert common.atomic_write_bytes(target, b"BINARY", mode=0o755) is True
        assert target.read_bytes() == b"BINARY"
        if sys.platform != "win32":
            assert target.stat().st_mode & 0o777 == 0o755

    def test_existing_file_preserved_on_replace_failure(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        target = tmp_path / "tool"
        target.write_bytes(b"OLD")

        def _boom(self, *_args, **_kwargs):
            raise OSError("boom")

        monkeypatch.setattr(Path, "replace", _boom)
        assert common.atomic_write_bytes(target, b"NEW") is False
        assert target.read_bytes() == b"OLD"


class TestEditJsoncValues:
    def test_preserves_mixed_line_endings_and_comments(self):
        source = '\ufeff{\r  // コメント\r\n  "a": 1\n}\r'
        assert common._edit_jsonc_values(source, {("a",): 2}) == source.replace("1", "2")  # noqa: SLF001


class TestWriteSettingsHybrid:
    """`write_settings_hybrid` の分岐と失敗経路のテスト。"""

    def test_insert_key_preserves_equivalent_values(self, tmp_path: Path):
        path = tmp_path / "settings.json"
        path.write_bytes(b'{ /* keep */ "n": 2.0 }')
        prepared = '{ "days": 180, /* keep */ "n": 2.0 }'
        assert common.write_settings_hybrid(path, {"n": 2.0}, {"days": 180, "n": 2}, source='{ /* keep */ "n": 2.0 }')
        assert path.read_bytes() == prepared.encode()

    def test_scalar_change_uses_jsonc_edit(self, tmp_path: Path):
        path = tmp_path / "settings.json"
        path.write_text('{\n  // コメント\n  "a": 1\n}\n', encoding="utf-8")
        assert common.write_settings_hybrid(path, {"a": 1}, {"a": 2}) is True
        text = path.read_text(encoding="utf-8")
        assert "// コメント" in text
        assert '"a": 2' in text

    def test_key_addition_falls_back_to_full_rewrite(self, tmp_path: Path):
        path = tmp_path / "settings.json"
        path.write_text('{\n  // コメント\n  "a": 1\n}\n', encoding="utf-8")
        assert common.write_settings_hybrid(path, {"a": 1}, {"a": 1, "b": 2}) is True
        text = path.read_text(encoding="utf-8")
        assert "// コメント" not in text
        assert json.loads(text) == {"a": 1, "b": 2}

    def test_new_file_uses_full_write(self, tmp_path: Path):
        path = tmp_path / "settings.json"
        assert common.write_settings_hybrid(path, {}, {"a": 1}) is True
        assert json.loads(path.read_text(encoding="utf-8")) == {"a": 1}

    def test_falls_back_when_jsonc_edit_raises(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        path = tmp_path / "settings.json"
        path.write_text('{\n  // コメント\n  "a": 1\n}\n', encoding="utf-8")

        def _raise(*_args: typing.Any, **_kwargs: typing.Any) -> str:
            raise KeyError("path missing")

        monkeypatch.setattr(common.pytilpack.jsonc, "edit", _raise)
        assert common.write_settings_hybrid(path, {"a": 1}, {"a": 2}) is True
        text = path.read_text(encoding="utf-8")

        assert "// コメント" not in text
        assert json.loads(text) == {"a": 2}


def test_process_scope_reclaim_failure_is_not_absorbed_by_run_subprocess(monkeypatch, tmp_path):
    """子を回収できない結果は、run_subprocessの任意失敗（None）へ変換されず呼出元へ届く。"""
    argv = _ready_timeout_argv(tmp_path, monkeypatch)
    with late_descendant.held_process(tmp_path) as survivor:
        try:
            owned = psutil.Process(survivor.pid)

            def stop_root_only(process: subprocess.Popen[str], **_kwargs: object) -> tuple[list[str], list[object]]:

                process.kill()
                process.wait()
                return [f"{owned.pid}: survivor"], [owned]

            monkeypatch.setattr(common, "stop_owned_process", stop_root_only)
            with pytest.raises(common.ProcessReclaimError) as raised:
                common.run_subprocess(argv, timeout=0.05)
            assert raised.value.retry() == []
            assert survivor.wait(timeout=10) is not None
        finally:
            if survivor.poll() is None:
                survivor.kill()


def test_reclaim_retry_keeps_unreaped_direct_child(monkeypatch: pytest.MonkeyPatch) -> None:
    """zombie表示で生存判定から外れた直接の子は、回収を待てるまで再試行の残存に残る。"""

    class _StuckChild:
        """回収の待機が時間切れになり続ける直接の子。``reaped``を立てると回収できる。"""

        pid = 4321
        args = ["fixture-child"]

        def __init__(self) -> None:
            self.reaped = False

        def wait(self, timeout: float | None = None) -> int:
            if not self.reaped:
                raise subprocess.TimeoutExpired(self.args, timeout or 0)
            return 0

        def kill(self) -> None:
            pass

        def poll(self) -> int | None:
            return 0 if self.reaped else None

    child = _StuckChild()
    monkeypatch.setattr(common, "_REAP_TIMEOUT_SECONDS", 0)
    error = common.ProcessReclaimError(["4321: fixture-child"], [], child=typing.cast(subprocess.Popen[typing.Any], child))
    assert error.retry() == ["4321: fixture-child"]
    child.reaped = True
    assert error.retry() == []
    assert error.child is None


def test_run_subprocess_env_replaces_the_whole_environment(monkeypatch):
    monkeypatch.setenv("PYTOOLS_PARENT_ONLY", "parent")
    environment = {name: value for name, value in os.environ.items() if name != "PYTOOLS_PARENT_ONLY"}
    environment["PYTOOLS_CHILD"] = "child"
    script = "import os; print(os.environ.get('PYTOOLS_PARENT_ONLY'), os.environ.get('PYTOOLS_CHILD'))"
    result = common.run_subprocess([sys.executable, "-c", script], env=environment)
    assert result is not None and result.stdout.split() == ["None", "child"]
    with pytest.raises(ValueError, match="同時に指定できない"):
        common.run_subprocess([sys.executable, "-c", ""], env=environment, env_overrides={})


@pytest.mark.parametrize("source", ["", " \r\n", "\ufeff", "\ufeff{}", "{\r\n // メモ\r\n}"])
def test_read_settings_accepts_forms_that_applications_accept(tmp_path: Path, source: str) -> None:
    path = tmp_path / "settings.json"
    path.write_bytes(source.encode())
    assert common.read_settings(path) == (source, {})
    assert common.write_settings_hybrid(path, {}, {"a": 1}, source=source)
    assert common.read_settings(path)[1] == {"a": 1}


@pytest.mark.parametrize("content", ["{", "[]"])
def test_read_settings_names_the_file_to_fix(tmp_path: Path, content: str) -> None:
    path = tmp_path / "settings.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match=re.escape(str(path))):
        common.read_settings(path)


@pytest.mark.parametrize("encoding", ["utf-16", "cp932"])
def test_settings_in_other_encoding_name_the_file_and_utf8(
    tmp_path: Path, encoding: str, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "settings.json"
    path.write_text('{"名前": "値"}', encoding=encoding)
    with pytest.raises(ValueError, match=re.escape(str(path)) + ".*UTF-8で保存し直"):
        common.read_settings(path)

    caplog.set_level("INFO")
    assert common.load_json_dict(path, tag="設定") is None
    assert str(path) in caplog.text and "UTF-8で保存し直" in caplog.text


@pytest.mark.parametrize("updated", [{"a": 2}, {"a": 1, "b": 2}], ids=["value", "key"])
def test_write_settings_keeps_link_and_permissions(tmp_path: Path, updated: dict[str, int]) -> None:
    target = tmp_path / "shared/settings.json"
    target.parent.mkdir()
    target.write_text('{"a": 1}\n', encoding="utf-8")
    target.chmod(0o644)
    link = tmp_path / "settings.json"
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"実リンク作成権限なし: {exc}")
    assert common.write_settings_hybrid(link, {"a": 1}, updated)
    assert link.is_symlink()
    assert json.loads(target.read_text(encoding="utf-8")) == updated
    assert sys.platform == "win32" or target.stat().st_mode & 0o777 == 0o644
