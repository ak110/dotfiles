import itertools
import ntpath
from pathlib import Path, PureWindowsPath

import pytest

from pytools._internal import cleanup_user_path, install_libarchive, setup_bin_path, setup_mise

from ._test_helpers import FakeEnvironmentRegistry

_REG_SZ = 1
_REG_EXPAND_SZ = 2


_USERPROFILE = r"C:\Users\test"
_LOCALAPPDATA = r"C:\Users\test\AppData\Local"
_APPDATA = r"C:\Users\test\AppData\Roaming"
_SYSTEM = r"C:\Windows\System32"


@pytest.fixture(autouse=True)
def _userprofile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("USERPROFILE", _USERPROFILE)
    monkeypatch.setenv("LOCALAPPDATA", _LOCALAPPDATA)
    monkeypatch.setenv("APPDATA", _APPDATA)


def test_missing_winget_paths_are_removed_for_any_package(monkeypatch: pytest.MonkeyPatch) -> None:
    packages = PureWindowsPath(_LOCALAPPDATA) / "Microsoft" / "WinGet" / "Packages"
    fd = "sharkdp.fd_Microsoft.Winget.Source_test"
    old = rf"%LOCALAPPDATA%\Microsoft\WinGet\Packages\{fd}\fd-v10.2.0"
    current = str(packages / fd / "fd-v10.5.2")
    unreadable = str(packages / "Example.Other_Microsoft.Winget.Source_test")
    outside = [str(packages), str(packages.parent / "Links"), rf"{packages}\..\gone", r"D:\gone"]

    def stat(path: Path, **_kwargs: object) -> object:
        if str(path) == current:
            return object()
        raise PermissionError if str(path) == unreadable else FileNotFoundError

    monkeypatch.setattr(Path, "stat", stat)
    result, removed = cleanup_user_path._filter_missing_winget_paths(";".join([old, current, unreadable, *outside]))
    assert removed == [old]
    assert result == ";".join([current, unreadable, *outside])


@pytest.mark.parametrize(
    ("user", "system", "expected"),
    [
        pytest.param(r"C:/Windows/System32;D:\mybin", _SYSTEM, r"D:\mybin", id="separator-direction"),
        pytest.param(r"C:\Windows\System32\;D:\app", _SYSTEM, r"D:\app", id="trailing-separator"),
        pytest.param(r"c:\windows\SYSTEM32;D:\app", _SYSTEM, r"D:\app", id="case"),
        pytest.param(r"%USERPROFILE%\foo;D:\other", r"C:\Users\test\foo", r"D:\other", id="placeholder-matches-expanded"),
        pytest.param(r"%USERPROFILE%\bar;C:\Windows\System32", _SYSTEM, r"%USERPROFILE%\bar", id="kept-placeholder"),
        pytest.param(r"D:\app;D:\mybin", _SYSTEM, None, id="no-duplicate"),
        pytest.param(r"%USERPROFILE%\bin", _SYSTEM, None, id="placeholder-only"),
        pytest.param(r"D:\Tools\bin", _SYSTEM, None, id="outside-profile"),
        pytest.param(r"D:\app;D:\mybin", "", None, id="empty-system"),
        pytest.param(r"D:\app;D:\tools;D:\app;D:\app", "", r"D:\app;D:\tools", id="user-duplicates"),
        pytest.param(r"D:\Apps\bin;d:/apps/bin/;D:\other", "", r"D:\Apps\bin;D:\other", id="normalized-user-duplicates"),
        pytest.param(
            rf"%USERPROFILE%\bin;{_USERPROFILE}\bin;D:\other", "", r"%USERPROFILE%\bin;D:\other", id="placeholder-duplicates"
        ),
        pytest.param(rf"{_USERPROFILE}\foo;C:\Windows\System32", _SYSTEM, r"%USERPROFILE%\foo", id="replace-and-dedup"),
        pytest.param(rf"{_USERPROFILE}\foo", _SYSTEM, r"%USERPROFILE%\foo", id="replace-only"),
        pytest.param(r"C:\Users\test\Documents", _SYSTEM, r"%USERPROFILE%\Documents", id="documents"),
        pytest.param(r"C:\Users\test\AppData\Local\Programs", _SYSTEM, r"%LOCALAPPDATA%\Programs", id="longest-local"),
        pytest.param(r"C:\Users\test\AppData\Roaming\Code", _SYSTEM, r"%APPDATA%\Code", id="longest-roaming"),
        pytest.param(r"%USERPROFILE%\AppData\Local\foo", _SYSTEM, r"%LOCALAPPDATA%\foo", id="longer-placeholder"),
        pytest.param(r"C:\Users\test", _SYSTEM, r"%USERPROFILE%", id="profile-itself"),
        pytest.param(r"c:\USERS\Test\Documents", _SYSTEM, r"%USERPROFILE%\Documents", id="replace-case"),
        pytest.param(r"C:/Users/test/Documents", _SYSTEM, r"%USERPROFILE%\Documents", id="replace-separator"),
    ],
)
def test_run_writes_only_the_cleaned_path(
    monkeypatch: pytest.MonkeyPatch, user: str, system: str, expected: str | None
) -> None:
    writes, broadcasts = _stub_winutils(monkeypatch, user_value=user, system_value=system)
    assert cleanup_user_path.run().changed is (expected is not None)
    assert writes == ([] if expected is None else [("Path", expected, _REG_EXPAND_SZ)])
    assert broadcasts == ([] if expected is None else [True])


@pytest.mark.parametrize(
    ("environment", "user", "expected"),
    [
        pytest.param(
            {"LOCALAPPDATA": None},
            r"C:\Users\test\AppData\Local\foo",
            r"%USERPROFILE%\AppData\Local\foo",
            id="undefined",
        ),
        pytest.param(
            {"LOCALAPPDATA": "", "APPDATA": None},
            r"C:\Users\test\AppData\Local\foo",
            r"%USERPROFILE%\AppData\Local\foo",
            id="empty",
        ),
        pytest.param(
            {"USERPROFILE": None, "LOCALAPPDATA": None, "APPDATA": None}, r"C:\Users\test\foo", None, id="none-defined"
        ),
    ],
)
def test_undefined_variables_are_not_used_as_placeholders(
    monkeypatch: pytest.MonkeyPatch, environment: dict[str, str | None], user: str, expected: str | None
) -> None:
    for name, value in environment.items():
        if value is None:
            monkeypatch.delenv(name)
        else:
            monkeypatch.setenv(name, value)
    writes, broadcasts = _stub_winutils(monkeypatch, user_value=user)
    assert cleanup_user_path.run().changed is (expected is not None)
    assert writes == ([] if expected is None else [("Path", expected, _REG_EXPAND_SZ)])
    assert broadcasts == ([] if expected is None else [True])


@pytest.mark.parametrize(
    ("user", "expected", "expected_type"),
    [
        pytest.param(rf"{_USERPROFILE}\foo", r"%USERPROFILE%\foo", _REG_EXPAND_SZ, id="promoted-by-replacement"),
        pytest.param(r"C:\app;C:\Windows\System32", r"C:\app", _REG_SZ, id="preserved-without-placeholder"),
        pytest.param(r"%USERPROFILE%\bin", r"%USERPROFILE%\bin", _REG_EXPAND_SZ, id="promotion-only"),
    ],
)
def test_reg_sz_is_promoted_only_when_value_has_placeholder(
    monkeypatch: pytest.MonkeyPatch, user: str, expected: str, expected_type: int
) -> None:
    writes, broadcasts = _stub_winutils(monkeypatch, user_value=user, user_reg_type=_REG_SZ)
    assert cleanup_user_path.run().changed is True
    assert writes == [("Path", expected, expected_type)]
    assert broadcasts == [True]


class TestOwnVariables:
    @pytest.mark.parametrize(
        ("entry", "variable", "before", "after", "user_rest", "system_path"),
        [
            pytest.param(
                r"%JAVA_HOME%\bin", "JAVA_HOME", rf"{_USERPROFILE}\jdk17", rf"{_USERPROFILE}\jdk21", "", "", id="home"
            ),
            pytest.param(r"%SDK_HOME%\bin", "SDK_HOME", r"D:\sdk", r"D:\sdk2", "", r"D:\sdk\bin", id="same-as-system"),
            pytest.param(r"%SDK_HOME%\bin", "SDK_HOME", r"D:\sdk", r"D:\sdk2", r"D:\sdk\bin", "", id="same-as-user"),
            pytest.param(
                r"%TOOL%\bin",
                "TOOL",
                rf"{_LOCALAPPDATA}\Microsoft\WinGet\Packages\gone",
                r"D:\tool",
                "",
                "",
                id="missing-winget",
            ),
        ],
    )
    def test_changing_variable_still_switches_search_path(
        self,
        monkeypatch: pytest.MonkeyPatch,
        entry: str,
        variable: str,
        before: str,
        after: str,
        user_rest: str,
        system_path: str,
    ) -> None:
        monkeypatch.setenv(variable, before)
        registry = FakeEnvironmentRegistry(
            user_path=";".join([user_rest, entry, rf"{_USERPROFILE}\tools", r"%USERPROFILE%/tools"]),
            system_path=system_path,
        )
        registry.install(monkeypatch)

        assert cleanup_user_path.run().changed is True

        monkeypatch.setenv(variable, after)
        saved = registry.user_path().split(";")
        assert ntpath.expandvars(entry).startswith(after)
        assert [ntpath.expandvars(item) for item in saved] == [
            *([user_rest] if user_rest else []),
            rf"{after}\bin",
            rf"{_USERPROFILE}\tools",
        ]
        assert saved[-1] == r"%USERPROFILE%\tools"

    def test_absolute_entry_remains_when_variable_currently_matches(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SDK_HOME", r"D:\sdk")
        registry = FakeEnvironmentRegistry(user_path=r"%SDK_HOME%\bin;D:\sdk\bin", system_path=r"%SDK_HOME%\bin")
        registry.install(monkeypatch)
        assert cleanup_user_path.run().changed is False
        assert not registry.writes

    def test_same_variable_entry_is_deduplicated(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SDK_HOME", r"D:\sdk")
        registry = FakeEnvironmentRegistry(user_path=r"%SDK_HOME%\bin;%sdk_home%/bin/")
        registry.install(monkeypatch)
        assert cleanup_user_path.run().changed is True
        assert registry.user_path() == r"%SDK_HOME%\bin"

    def test_windows_variable_is_deduplicated(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SystemRoot", r"C:\Windows")
        registry = FakeEnvironmentRegistry(user_path=r"%SystemRoot%\System32;D:\app", system_path=r"C:\Windows\System32")
        registry.install(monkeypatch)
        assert cleanup_user_path.run().changed is True
        assert registry.user_path() == r"D:\app"


class TestFindMissingPaths:
    def test_existing_entry_is_not_reported(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        existing = tmp_path / "bin"
        existing.mkdir()
        _stub_winutils(
            monkeypatch,
            user_value=str(existing),
            stub_find_missing=False,
        )

        assert cleanup_user_path.run().changed is False

    def test_missing_entry_emits_warning(self, monkeypatch: pytest.MonkeyPatch, tmp_path, caplog: pytest.LogCaptureFixture):
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        _stub_winutils(
            monkeypatch,
            user_value=r"%USERPROFILE%\missing",
            stub_find_missing=False,
        )

        with caplog.at_level("WARNING", logger=cleanup_user_path.logger.name):
            assert cleanup_user_path.run().changed is False
        assert any("ユーザー PATH に存在しないエントリーを検出" in record.getMessage() for record in caplog.records)

    def test_os_error_is_reported_and_remaining_entry_is_checked(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        failing = str(tmp_path / "failing")
        missing = str(tmp_path / "missing")
        real_exists = Path.exists

        def exists(path: Path) -> bool:
            if str(path) == failing:
                raise OSError("検査失敗")
            return real_exists(path)

        monkeypatch.setattr(Path, "exists", exists)

        absent, unresolved = cleanup_user_path._find_missing_paths((failing, missing))

        assert absent == [(missing, missing)]
        assert len(unresolved) == 1
        assert unresolved[0][:2] == (failing, failing)
        assert str(unresolved[0][2]) == "検査失敗"

    def test_unresolved_placeholder_is_skipped(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
        _stub_winutils(
            monkeypatch,
            user_value=r"%UNDEFINED_VAR%\foo",
            stub_find_missing=False,
        )

        with caplog.at_level("WARNING", logger=cleanup_user_path.logger.name):
            cleanup_user_path.run()

        assert not any("存在しないエントリーを検出" in record.getMessage() for record in caplog.records)


class TestRun:
    @pytest.mark.parametrize("case", ["missing", "existing", "inaccessible", "different-checkout"])
    def test_only_known_missing_toolkit_bin_is_removed(self, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
        root = Path(r"C:\Users\test\other" if case == "different-checkout" else r"C:\Users\test\dotfiles")
        old = root / "agent-toolkit" / "bin"
        monkeypatch.setattr(cleanup_user_path.common, "find_dotfiles_root", lambda: root)
        original_exists = Path.exists

        def exists(path: Path) -> bool:
            if path != old:
                return original_exists(path)
            if case == "inaccessible":
                raise PermissionError("検査できない")
            return case == "existing"

        monkeypatch.setattr(Path, "exists", exists)
        user_value = r"%USERPROFILE%\dotfiles\agent-toolkit\bin;%USERPROFILE%\missing"
        writes, broadcasts = _stub_winutils(monkeypatch, user_value=user_value, system_value="")
        assert cleanup_user_path.run().changed is (case == "missing")
        assert writes == ([("Path", r"%USERPROFILE%\missing", _REG_EXPAND_SZ)] if case == "missing" else [])
        assert broadcasts == ([True] if case == "missing" else [])

    def test_user_path_empty_returns_false(self, monkeypatch: pytest.MonkeyPatch):
        def _fail(name: str) -> tuple[str | None, int]:
            raise AssertionError("system 側読み込みは呼ばれてはならない")

        monkeypatch.setattr(
            cleanup_user_path.winutils,
            "read_user_env_var",
            lambda name: (None, _REG_SZ),
        )
        monkeypatch.setattr(cleanup_user_path.winutils, "read_system_env_var", _fail)
        assert cleanup_user_path.run().changed is False

    @pytest.mark.parametrize(("reader", "side"), [("read_system_env_var", "システム側"), ("read_user_env_var", "ユーザー側")])
    def test_read_failure_is_reported_as_failure(self, monkeypatch: pytest.MonkeyPatch, reader, side):
        write_calls: list[tuple[str, str, int]] = []

        def _raise(name: str) -> tuple[str | None, int]:
            raise OSError("access denied")

        monkeypatch.setattr(
            cleanup_user_path.winutils,
            "read_user_env_var",
            lambda name: (r"C:\Users\test\bin", _REG_EXPAND_SZ),
        )
        monkeypatch.setattr(cleanup_user_path.winutils, reader, _raise)
        monkeypatch.setattr(
            cleanup_user_path.winutils,
            "write_user_env_var",
            lambda name, value, reg_type: write_calls.append((name, value, reg_type)),
        )

        outcome = cleanup_user_path.run()
        assert outcome.changed is False
        assert outcome.failure is not None
        assert f"{side} PATH の読み込みに失敗" in outcome.failure
        assert not write_calls

    def test_missing_path_emits_warning_without_write(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
        write_calls, broadcast_calls = _stub_winutils(
            monkeypatch,
            user_value=r"%USERPROFILE%\missing",
        )
        monkeypatch.setattr(
            cleanup_user_path,
            "_find_missing_paths",
            lambda entries: ([(r"%USERPROFILE%\missing", rf"{_USERPROFILE}\missing")], []),
        )

        with caplog.at_level("WARNING", logger=cleanup_user_path.logger.name):
            assert cleanup_user_path.run().changed is False
        assert not write_calls
        assert not broadcast_calls
        assert any("ユーザー PATH に存在しないエントリーを検出" in record.getMessage() for record in caplog.records)

    def test_path_check_os_error_warns_and_does_not_prevent_writeback(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level("INFO")
        failing = str(tmp_path / "failing")
        write_calls, broadcast_calls = _stub_winutils(
            monkeypatch,
            user_value=failing + r";C:\Windows\System32",
            stub_find_missing=False,
        )
        real_exists = Path.exists

        def exists(path: Path) -> bool:
            if str(path) == failing:
                raise OSError("検査失敗")
            return real_exists(path)

        monkeypatch.setattr(Path, "exists", exists)

        with caplog.at_level("INFO", logger=cleanup_user_path.logger.name):
            assert cleanup_user_path.run().changed is True

        assert write_calls == [("Path", failing, _REG_EXPAND_SZ)]
        assert broadcast_calls == [True]
        assert failing in caplog.text
        assert "検査失敗" in caplog.text


def _stub_winutils(
    monkeypatch: pytest.MonkeyPatch,
    *,
    user_value: str,
    user_reg_type: int = _REG_EXPAND_SZ,
    system_value: str = _SYSTEM,
    stub_find_missing: bool = True,
) -> tuple[list[tuple[str, str, int]], list[bool]]:
    write_calls: list[tuple[str, str, int]] = []
    broadcast_calls: list[bool] = []
    monkeypatch.setattr(
        cleanup_user_path.winutils,
        "read_user_env_var",
        lambda name: (user_value, user_reg_type),
    )
    monkeypatch.setattr(
        cleanup_user_path.winutils,
        "read_system_env_var",
        lambda name: (system_value, _REG_EXPAND_SZ),
    )
    monkeypatch.setattr(
        cleanup_user_path.winutils,
        "write_user_env_var",
        lambda name, value, reg_type: write_calls.append((name, value, reg_type)),
    )
    monkeypatch.setattr(
        cleanup_user_path.winutils,
        "broadcast_environment_change",
        lambda: broadcast_calls.append(True),
    )
    if stub_find_missing:
        monkeypatch.setattr(cleanup_user_path, "_find_missing_paths", lambda entries: ([], []))
    return write_calls, broadcast_calls


def test_registration_then_cleanup_is_fixed_point(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    local_app_data = tmp_path / "AppData" / "Local"
    (local_app_data / "mise" / "shims").mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    registry = FakeEnvironmentRegistry(
        user_path=rf"C:\Windows;{_USERPROFILE}\dotfiles\bin",
        system_path=rf"C:\Windows\System32;{local_app_data}\mise\shims",
    )
    registry.install(monkeypatch)
    monkeypatch.setattr(install_libarchive, "_INSTALL_DIR", PureWindowsPath(_USERPROFILE) / ".local" / "lib" / "libarchive")

    loadable = itertools.cycle([False, True])
    monkeypatch.setattr(install_libarchive, "_is_loadable", lambda: next(loadable))
    monkeypatch.setattr(install_libarchive, "_download_dlls", lambda: True)
    monkeypatch.setattr(install_libarchive, "_persist_libarchive_env_var", lambda: False)

    def register_all() -> None:
        assert setup_bin_path.run().failure is None
        assert install_libarchive.run().failure is None

        setup_mise.ensure_windows_user_path_has_shims()  # noqa: SLF001

    register_all()
    cleanup_user_path.run()
    registry.writes.clear()

    register_all()
    assert cleanup_user_path.run().changed is False
    assert not registry.writes
