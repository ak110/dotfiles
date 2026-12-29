import compression.zstd
import hashlib
import io
import logging
import pathlib
import sys
import tarfile
import typing

import httpx
import pytest

from pytools import repack_archive
from pytools._internal import http_retry, install_libarchive, libarchive_resolver


def _compress(data: bytes) -> bytes:
    return compression.zstd.compress(data)


def _package(members: dict[str, bytes | str]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:") as tar:
        for name, content in members.items():
            info = tarfile.TarInfo(name)
            if isinstance(content, str):
                info.type = tarfile.LNKTYPE
                info.linkname = content
                tar.addfile(info)
            else:
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
    return _compress(buffer.getvalue())


def _database(packages: dict[str, tuple[str, bytes, tuple[str, ...]]]) -> bytes:
    members: dict[str, bytes | str] = {}
    for name, (filename, data, dependencies) in packages.items():
        fields = {
            "NAME": [name],
            "FILENAME": [filename],
            "SHA256SUM": [hashlib.sha256(data).hexdigest()],
            "DEPENDS": list(dependencies),
        }
        members[f"{name}-1/desc"] = (
            "\n\n".join(f"%{key}%\n" + "\n".join(values) for key, values in fields.items()) + "\n\n"
        ).encode()
    return _package(members)


def test_extract_dlls_places_only_bin_dlls(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(install_libarchive, "_INSTALL_DIR", tmp_path)
    package = _package(
        {
            "mingw64/bin/libarchive-13.dll": b"dll-body",
            "mingw64/lib/libarchive.dll.a": b"import-library",
            "mingw64/share/doc/readme.dll": b"not-in-bin",
        }
    )

    install_libarchive._extract_dlls(package)

    assert sorted(path.name for path in tmp_path.iterdir()) == ["libarchive-13.dll"]
    assert (tmp_path / "libarchive-13.dll").read_bytes() == b"dll-body"


def test_decompress_zst_rejects_output_over_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(install_libarchive, "_MAX_DECOMPRESSED_SIZE", 16)

    with pytest.raises(ValueError, match="上限"):
        install_libarchive._decompress_zst(_compress(b"x" * 64))


_REQUIRED = {"pkg-archive": "libarchive-13.dll", "pkg-zlib": "zlib1.dll"}


class _Repository:
    def __init__(self) -> None:
        self.requests: list[str] = []
        self.catalog: dict[str, tuple[str, bytes, tuple[str, ...]]] | None = None
        self.missing: set[str] = set()
        self.broken: set[str] = set()
        self.tampered: set[str] = set()
        self.omitted_dlls: set[str] = set()
        self.unreachable: set[str] = set()
        self.statuses: dict[str, list[int]] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request.url.path)
        name = request.url.path.rsplit("/", 1)[-1]
        if pending := self.statuses.get(name):
            return httpx.Response(pending.pop(0))
        packages = {
            prefix: _package({} if dll in self.omitted_dlls else {f"mingw64/bin/{dll}": dll.encode()})
            for prefix, dll in _REQUIRED.items()
        }
        if name == "mingw64.db":
            entries: dict[str, tuple[str, bytes, tuple[str, ...]]] = {
                prefix: (f"{prefix}-1.0-1-any.pkg.tar.zst", data, ("pkg-zlib",) if prefix == "pkg-archive" else ())
                for prefix, data in packages.items()
                if prefix not in self.missing
            }
            return httpx.Response(200, content=_database(entries if self.catalog is None else self.catalog))
        if self.catalog is not None:
            data = next(data for filename, data, _depends in self.catalog.values() if filename == name)
            return httpx.Response(200, content=data)
        prefix = name.removesuffix("-1.0-1-any.pkg.tar.zst")
        if prefix in self.unreachable:
            raise httpx.ConnectError("接続できない", request=request)
        if prefix in self.broken:
            return httpx.Response(200, content=b"not-a-zstd-frame")
        if prefix in self.tampered:
            return httpx.Response(200, content=_package({f"mingw64/bin/{_REQUIRED[prefix]}": b"tampered"}))
        return httpx.Response(200, content=packages[prefix])


@pytest.fixture(name="windows_env")
def windows_env_fixture(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> tuple[pathlib.Path, _Repository, list[str]]:
    install_dir = tmp_path / "libarchive"
    repository = _Repository()
    path_writes: list[str] = []
    monkeypatch.setattr(install_libarchive, "_INSTALL_DIR", install_dir)
    monkeypatch.setattr(install_libarchive.winutils, "broadcast_environment_change", lambda: None)
    monkeypatch.setattr(install_libarchive, "_ROOT_PACKAGE", "pkg-archive")
    monkeypatch.setattr(install_libarchive, "_persist_libarchive_env_var", lambda: False)
    monkeypatch.setattr(install_libarchive.winutils, "append_user_path", path_writes.append)
    monkeypatch.setattr(libarchive_resolver.sys, "platform", "win32")
    monkeypatch.setattr(libarchive_resolver.os, "add_dll_directory", lambda _path: None, raising=False)
    monkeypatch.setattr(libarchive_resolver.ctypes.util, "find_library", lambda _name: None)
    monkeypatch.setenv("LIBARCHIVE", "")
    monkeypatch.delenv("LIBARCHIVE")

    def load(path: str) -> None:
        directory = pathlib.Path(path).parent
        if not all((directory / dll).is_file() for dll in _REQUIRED.values()):
            raise OSError("依存DLLが見つからない")

    monkeypatch.setattr(libarchive_resolver, "_load_library", load)
    real_client = httpx.Client

    def client(**kwargs: typing.Any) -> httpx.Client:
        return real_client(transport=httpx.MockTransport(repository.handler), **kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    monkeypatch.setattr(http_retry.time, "sleep", lambda _seconds: None)
    return install_dir, repository, path_writes


class _Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def _run(monkeypatch: pytest.MonkeyPatch) -> tuple[bool, str]:
    monkeypatch.delenv("LIBARCHIVE", raising=False)
    handler = _Records()
    install_libarchive.logger.addHandler(handler)
    try:
        outcome = install_libarchive.run()
    finally:
        install_libarchive.logger.removeHandler(handler)
    assert outcome.failure is None
    return outcome.changed, "\n".join(handler.messages)


def test_partial_placement_is_reinstalled(windows_env, monkeypatch: pytest.MonkeyPatch) -> None:
    install_dir, repository, path_writes = windows_env
    install_dir.mkdir()
    (install_dir / "libarchive-13.dll").write_bytes(b"old")

    changed, log = _run(monkeypatch)

    assert repository.requests, "取得へ進まなかった"
    assert changed
    assert "インストール完了" in log
    assert "既に利用可能" not in log
    assert (install_dir / "zlib1.dll").is_file()
    assert path_writes == [str(install_dir)]


@pytest.mark.windows
def test_lost_path_registration_is_restored(windows_env, monkeypatch: pytest.MonkeyPatch) -> None:
    install_dir, repository, _path_writes = windows_env
    assert _run(monkeypatch)[0]
    repository.requests.clear()
    user_path: list[str] = []

    def append(entry: str) -> bool:
        if entry in user_path:
            return False
        user_path.append(entry)
        return True

    monkeypatch.setattr(install_libarchive.winutils, "append_user_path", append)

    assert [_run(monkeypatch)[0] for _ in range(2)] == [True, False]
    assert user_path == [str(install_dir)]
    assert not repository.requests


def test_library_outside_install_directory_is_not_registered(windows_env, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_dir, _repository, path_writes = windows_env
    monkeypatch.setattr(install_libarchive, "_is_loadable", lambda: True)

    assert not _run(monkeypatch)[0]
    assert not path_writes


@pytest.mark.parametrize("failure", ["unreachable", "broken", "missing"])
def test_rerun_after_interrupted_download_completes(windows_env, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    install_dir, repository, path_writes = windows_env
    getattr(repository, failure).add("pkg-zlib")

    first_changed, first_log = _run(monkeypatch)

    assert not first_changed
    assert (install_dir / "libarchive-13.dll").is_file() is (failure != "missing")
    assert "インストール完了" not in first_log
    assert path_writes == []
    getattr(repository, failure).clear()
    repository.requests.clear()

    changed, log = _run(monkeypatch)

    assert repository.requests
    assert changed
    assert "インストール完了" in log


def test_transient_failures_are_retried_until_install_completes(windows_env, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_dir, repository, _path_writes = windows_env
    repository.statuses = {"mingw64.db": [503, 503], "pkg-zlib-1.0-1-any.pkg.tar.zst": [429]}

    changed, log = _run(monkeypatch)

    assert changed
    assert "インストール完了" in log
    assert repository.requests.count("/mingw/mingw64/mingw64.db") == 3
    assert repository.requests.count("/mingw/mingw64/pkg-zlib-1.0-1-any.pkg.tar.zst") == 2


def test_not_found_package_is_not_retried(windows_env, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_dir, repository, _path_writes = windows_env
    repository.statuses = {"pkg-zlib-1.0-1-any.pkg.tar.zst": [404]}

    changed, log = _run(monkeypatch)

    assert not changed
    assert "自動インストールに失敗" in log
    assert repository.requests.count("/mingw/mingw64/pkg-zlib-1.0-1-any.pkg.tar.zst") == 1


def test_unloadable_after_download_is_not_reported_installed(windows_env, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_dir, repository, path_writes = windows_env
    repository.omitted_dlls.add("zlib1.dll")

    changed, log = _run(monkeypatch)

    assert not changed
    assert "インストール完了" not in log
    assert "取得後もlibarchiveをロードできない" in log
    assert path_writes == []


def test_healthy_install_skips_download(windows_env, monkeypatch: pytest.MonkeyPatch) -> None:
    install_dir, repository, _path_writes = windows_env
    install_dir.mkdir()
    for dll in _REQUIRED.values():
        (install_dir / dll).write_bytes(b"ok")

    changed, log = _run(monkeypatch)

    assert not changed
    assert repository.requests == []
    assert "既に利用可能" in log


def test_external_install_and_existing_libarchive_are_kept(
    windows_env, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_dir, repository, _path_writes = windows_env
    external = tmp_path / "external"
    external.mkdir()
    for dll in _REQUIRED.values():
        (external / dll).write_bytes(b"ok")
    handler = _Records()
    install_libarchive.logger.addHandler(handler)
    monkeypatch.setenv("LIBARCHIVE", str(external / "libarchive-13.dll"))
    try:
        outcome = install_libarchive.run()
    finally:
        install_libarchive.logger.removeHandler(handler)

    assert outcome.failure is None
    assert repository.requests == []
    assert "既に利用可能" in "\n".join(handler.messages)
    assert libarchive_resolver.library_path() == str(external / "libarchive-13.dll")


def test_missing_dependency_after_install_is_detected_and_recovered(windows_env, monkeypatch: pytest.MonkeyPatch) -> None:
    install_dir, repository, _path_writes = windows_env
    assert _run(monkeypatch)[0]
    (install_dir / "zlib1.dll").unlink()
    assert not libarchive_resolver.is_loadable(install_dir)
    repository.requests.clear()
    repository.broken.add("pkg-zlib")

    changed, log = _run(monkeypatch)

    assert repository.requests
    assert not changed
    assert "既に利用可能" not in log
    repository.broken.clear()
    changed, log = _run(monkeypatch)
    assert changed
    assert libarchive_resolver.is_loadable(install_dir)


def _repack(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, name: str) -> tuple[int, pathlib.Path, bytes]:
    archive = tmp_path / f"{name}.tar"
    with tarfile.open(archive, "w") as tar:
        info = tarfile.TarInfo("page.txt")
        info.size = 4
        tar.addfile(info, io.BytesIO(b"page"))
    original = archive.read_bytes()

    repack_archive._load_libarchive.cache_clear()
    monkeypatch.setattr(sys, "argv", ["repack-archive", "--no-trash", str(archive)])
    with pytest.raises(SystemExit) as exc_info:
        repack_archive.main()
    code = exc_info.value.code
    assert isinstance(code, int)
    return code, archive, original


@pytest.fixture(scope="module")
def _loaded_libarchive() -> None:
    # windows_envがDLL探索を模擬する前に、アーカイブを変換する試験だけ実ライブラリを読み込む。 pyfltr: allow-comment(判断の理由)
    import libarchive  # noqa: F401, PLC0415


@pytest.mark.usefixtures("_loaded_libarchive")
def test_consumer_detects_missing_dependency_and_recovers_after_reinstall(
    windows_env, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    install_dir, repository, _path_writes = windows_env
    assert _run(monkeypatch)[0]
    (tmp_path / "work").mkdir()
    code, _archive, _original = _repack(tmp_path / "work", monkeypatch, "before")
    assert code == 0
    assert (tmp_path / "work" / "before.zip").is_file()

    (install_dir / "zlib1.dll").unlink()
    caplog.set_level(logging.ERROR, logger=repack_archive.logger.name)
    code, archive, original = _repack(tmp_path / "work", monkeypatch, "broken")
    assert code == 1
    assert archive.read_bytes() == original
    assert not (tmp_path / "work" / "broken.zip").exists()
    assert "libarchive の DLL を読み込めませんでした" in caplog.text

    repository.requests.clear()
    changed, log = _run(monkeypatch)
    assert repository.requests
    assert changed
    assert "インストール完了" in log
    code, _archive, _original = _repack(tmp_path / "work", monkeypatch, "after")
    assert code == 0
    assert (tmp_path / "work" / "after.zip").is_file()


def test_database_uses_exact_name_and_current_filename_with_transitive_dependencies(windows_env, monkeypatch):
    _install_dir, repository, _path_writes = windows_env
    empty = _package({})
    repository.catalog = {
        "pkg-archive": (
            "pkg-archive-3.8.11-1-any.pkg.tar.zst",
            _package({"mingw64/bin/libarchive-13.dll": b"dll"}),
            ("cc-libs>=16", "pkg-zlib"),
        ),
        "pkg-archive-tools": ("pkg-archive-tools-99.0-1-any.pkg.tar.zst", empty, ()),
        "pkg-archive-old": ("pkg-archive-3.8.9-6-any.pkg.tar.zst", empty, ()),
        "cc-libs": ("cc-libs-16-1-any.pkg.tar.zst", empty, ("libgcc=16",)),
        "libgcc": ("libgcc-16-1-any.pkg.tar.zst", empty, ("pkg-zlib", "pkg-archive")),
        "pkg-zlib": ("pkg-zlib-1-1-any.pkg.tar.zst", _package({"mingw64/bin/zlib1.dll": b"dll"}), ()),
    }

    changed, _log = _run(monkeypatch)

    assert changed
    assert [path.rsplit("/", 1)[-1] for path in repository.requests] == [
        "mingw64.db",
        "pkg-archive-3.8.11-1-any.pkg.tar.zst",
        "cc-libs-16-1-any.pkg.tar.zst",
        "libgcc-16-1-any.pkg.tar.zst",
        "pkg-zlib-1-1-any.pkg.tar.zst",
    ]


@pytest.mark.parametrize("filename", ["../escape.pkg.tar.zst", "x%2fy.pkg.tar.zst", "https://other/x.pkg.tar.zst"])
def test_database_rejects_unsafe_download_filename(windows_env, monkeypatch, filename):
    install_dir, repository, path_writes = windows_env
    repository.catalog = {"pkg-archive": (filename, b"body", ())}

    changed, _log = _run(monkeypatch)

    assert not changed
    assert len(repository.requests) == 1
    assert not list(install_dir.iterdir())
    assert not path_writes


def test_hardlink_dll_uses_archive_member_without_extracting_target_path(windows_env, monkeypatch):
    install_dir, repository, _path_writes = windows_env
    package = _package(
        {
            "mingw64/bin/libarchive-13.dll": b"archive",
            "payload/libz-1.dll": b"dll",
            "mingw64/bin/zlib1.dll": "payload/libz-1.dll",
            "mingw64/bin/other.dll": "mingw64/bin/zlib1.dll",
        }
    )
    repository.catalog = {"pkg-archive": ("pkg-archive-1.pkg.tar.zst", package, ())}

    changed, _log = _run(monkeypatch)

    assert changed
    assert {p.name: p.read_bytes() for p in install_dir.iterdir()} == {
        "libarchive-13.dll": b"archive",
        "zlib1.dll": b"dll",
        "other.dll": b"dll",
    }


@pytest.mark.parametrize(
    "members",
    [
        {"mingw64/bin/zlib1.dll": "missing"},
        {"mingw64/bin/a.dll": "mingw64/bin/b.dll", "mingw64/bin/b.dll": "mingw64/bin/a.dll"},
    ],
)
def test_hardlink_dll_rejects_missing_or_cyclic_target(windows_env, monkeypatch, members):
    install_dir, repository, path_writes = windows_env
    repository.catalog = {"pkg-archive": ("pkg-archive-1.pkg.tar.zst", _package(members), ())}

    changed, log = _run(monkeypatch)

    assert not changed
    assert not list(install_dir.iterdir())
    assert not path_writes
    assert "ハードリンク" in log


@pytest.mark.parametrize("name", ["mingw64/bin/CON.dll", "mingw64/bin/other:stream.dll", "mingw64/bin/C:escape.dll"])
def test_dll_rejects_windows_reserved_filename(windows_env, monkeypatch, name):
    install_dir, repository, path_writes = windows_env
    repository.catalog = {"pkg-archive": ("pkg-archive-1.pkg.tar.zst", _package({name: b"dll"}), ())}

    changed, _log = _run(monkeypatch)

    assert not changed
    assert not list(install_dir.iterdir())
    assert not path_writes


def test_valid_archive_with_wrong_checksum_is_not_installed(windows_env, monkeypatch):
    install_dir, repository, path_writes = windows_env
    repository.tampered.add("pkg-archive")

    changed, log = _run(monkeypatch)

    assert not changed
    assert not list(install_dir.iterdir())
    assert not path_writes
    assert "SHA256" in log


@pytest.mark.parametrize("change", ["unchanged", "truncated", "new-version"])
def test_resume_only_verified_packages(windows_env: tuple[pathlib.Path, _Repository, list[str]], change: str) -> None:
    directory, repository, _ = windows_env
    repository.statuses["pkg-zlib-1.0-1-any.pkg.tar.zst"] = [404]
    with pytest.raises(httpx.HTTPStatusError):
        install_libarchive._download_dlls()
    (cached,) = directory.glob(".download-*")
    if change == "truncated":
        cached.write_bytes(cached.read_bytes()[:8])
    if change == "new-version":
        repository.catalog = {
            "pkg-archive": ("next.pkg.tar.zst", _package({"mingw64/bin/libarchive-13.dll": b"next"}), ("pkg-zlib",)),
            "pkg-zlib": ("dep.pkg.tar.zst", _package({"mingw64/bin/zlib1.dll": b"dependency"}), ()),
        }
    repository.requests.clear()
    assert install_libarchive._download_dlls()
    assert len(repository.requests) == (2 if change == "unchanged" else 3)
    expected = b"next" if change == "new-version" else b"libarchive-13.dll"
    assert (directory / "libarchive-13.dll").read_bytes() == expected
    assert not list(directory.glob(".download-*"))


@pytest.mark.windows
@pytest.mark.parametrize(("path_changed", "dll_changed"), [(True, False), (False, True), (True, True), (False, False)])
def test_broadcast_after_environment_changes(
    windows_env, monkeypatch: pytest.MonkeyPatch, path_changed: bool, dll_changed: bool
) -> None:
    events = []
    monkeypatch.setattr(install_libarchive.winutils, "append_user_path", lambda path: events.append("path") or path_changed)
    monkeypatch.setattr(install_libarchive, "_persist_libarchive_env_var", lambda: events.append("dll") or dll_changed)
    monkeypatch.setattr(install_libarchive.winutils, "broadcast_environment_change", lambda: events.append("broadcast"))
    assert install_libarchive.run().changed
    assert events == ["path", "dll"] + (["broadcast"] if path_changed or dll_changed else [])
