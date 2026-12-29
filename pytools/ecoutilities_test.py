import datetime
import errno
import os
import sys
import typing
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx
import pytest

from pytools import ecoutilities
from pytools.ecoutilities import (
    Site,
    delete_empty_folders,
    dispose_tc_bookmarks,
    download_custom_sites,
    fix_gvb_by_file_name,
    load_sites,
    random_list,
    run_download_custom,
    year_month_folder_256,
)


def _make_file(path: Path, when: datetime.datetime) -> None:
    path.write_bytes(b"x")
    ts = when.timestamp()
    os.utime(path, (ts, ts))


class TestYearMonthFolder256:
    @pytest.mark.parametrize(("count", "expected_folders"), [(255, 1), (256, 1), (257, 2)])
    def test_block_split(self, tmp_path: Path, count: int, expected_folders: int):
        base = tmp_path / "src"
        base.mkdir()
        start = datetime.datetime(2020, 1, 1)
        for i in range(count):
            _make_file(base / f"f{i:04d}.bin", start + datetime.timedelta(seconds=i))

        year_month_folder_256([str(base)])

        year_dir = base / "2020"
        folders = sorted(p for p in year_dir.iterdir() if p.is_dir())
        assert len(folders) == expected_folders
        moved = [p for p in year_dir.rglob("*") if p.is_file()]
        assert len(moved) == count

    def test_month_reset(self, tmp_path: Path):
        base = tmp_path / "src"
        base.mkdir()
        jan = datetime.datetime(2020, 1, 1)
        feb = datetime.datetime(2020, 2, 1)
        for i in range(256):
            _make_file(base / f"a{i:04d}.bin", jan + datetime.timedelta(seconds=i))
        for i in range(256):
            _make_file(base / f"b{i:04d}.bin", feb + datetime.timedelta(seconds=i))

        year_month_folder_256([str(base)])

        names = sorted(p.name for p in (base / "2020").iterdir() if p.is_dir())
        assert names == ["2020-01-00", "2020-02-00"]

    def test_no_move_when_already_in_place(self, tmp_path: Path):
        base = tmp_path / "src"
        target = base / "2020" / "2020-01-00"
        target.mkdir(parents=True)
        existing = target / "x.bin"
        _make_file(existing, datetime.datetime(2020, 1, 1))

        year_month_folder_256([str(base)])

        assert existing.exists()


def test_year_month_folder_keeps_files_with_same_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, when in (("a", 1), ("b", 2)):
        (tmp_path / name).mkdir()
        _make_file(tmp_path / name / "001.bin", datetime.datetime(2020, 1, when))
    monkeypatch.setattr(sys, "argv", ["EcoUtilities", "YearMonthFolder256", str(tmp_path)])

    with pytest.raises(SystemExit) as exit_info:
        ecoutilities.main()

    assert exit_info.value.code == 1
    assert (tmp_path / "2020/2020-01-00/001.bin").is_file()
    assert (tmp_path / "b/001.bin").is_file()


def test_delete_empty_folders_ignores_links(tmp_path: Path) -> None:
    (tmp_path / "outside").mkdir()
    base = tmp_path / "base"
    base.mkdir()
    try:
        (base / "link").symlink_to(tmp_path / "outside", target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"実リンク作成権限なし: {exc}")
    assert delete_empty_folders([str(base)]) == 0
    assert (base / "link").is_symlink()


def test_delete_empty_folders(tmp_path: Path):
    base = tmp_path / "src"
    (base / "empty").mkdir(parents=True)
    (base / "keep").mkdir()
    (base / "keep" / "f.txt").write_bytes(b"x")
    (base / "nested" / "deep").mkdir(parents=True)

    delete_empty_folders([str(base)])

    assert not (base / "empty").exists()
    assert (base / "keep").exists()
    assert not (base / "nested").exists()


class TestFixGvb:
    @pytest.mark.parametrize(("stem_len", "replaced"), [(31, False), (32, True)])
    def test_replace_by_name_length(self, tmp_path: Path, stem_len: int, replaced: bool):
        gvb_dir = tmp_path / "gvb"
        gvb_dir.mkdir()
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        name = "a" * stem_len + ".jpg"
        data_file = data_dir / name
        data_file.write_bytes(b"x")
        old = "C:\\old\\" + name
        gvb = gvb_dir / "t.gvb"
        gvb.write_text(old, encoding="utf-16")

        fix_gvb_by_file_name(str(gvb_dir), str(data_dir))

        result = gvb.read_text(encoding="utf-16").splitlines()
        assert result[0] == (str(data_file) if replaced else old)

    def test_skips_zip_relative_existing(self, tmp_path: Path):
        gvb_dir = tmp_path / "gvb"
        gvb_dir.mkdir()
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        name = "a" * 32 + ".jpg"
        data_file = data_dir / name
        data_file.write_bytes(b"x")
        lines = [
            "C:\\old\\" + name,
            "relative\\" + name,
            "C:\\a.zip\\" + name,
            str(data_file),
        ]
        gvb = gvb_dir / "t.gvb"
        gvb.write_text("\r\n".join(lines), encoding="utf-16")

        fix_gvb_by_file_name(str(gvb_dir), str(data_dir))

        result = gvb.read_text(encoding="utf-16").splitlines()
        assert result[0] == str(data_file)
        assert result[1] == "relative\\" + name
        assert result[2] == "C:\\a.zip\\" + name
        assert result[3] == str(data_file)

    def test_usage_when_not_directory(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        fix_gvb_by_file_name(str(tmp_path / "nonexist"), str(tmp_path))

        assert "Usage" in capsys.readouterr().out


def test_fix_gvb_keeps_bookmarks_when_writing_or_reading_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gvb_dir, data_dir = tmp_path / "gvb", tmp_path / "data"
    gvb_dir.mkdir()
    data_dir.mkdir()
    name = "a" * 40 + ".jpg"
    (data_dir / name).touch()
    broken = gvb_dir / "a.gvb"
    broken.write_bytes(b"\xff\xfe\x00")
    good = gvb_dir / "b.gvb"
    good.write_text(f"C:\\lost\\{name}\n", encoding="utf-16", newline="")
    before = good.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_bytes", lambda *_args: (_ for _ in ()).throw(OSError("容量不足")))
        assert fix_gvb_by_file_name(str(gvb_dir), str(data_dir)) == 2
    assert good.read_bytes() == before
    assert sorted(gvb_dir.iterdir()) == [broken, good]

    assert fix_gvb_by_file_name(str(gvb_dir), str(data_dir)) == 1
    assert good.read_text(encoding="utf-16").strip() == str(data_dir / name)
    assert broken.read_bytes() == b"\xff\xfe\x00"


def test_dispose_tc_bookmarks(tmp_path: Path):
    base = tmp_path / "bm"
    base.mkdir()
    for name in ["abc-1.gvb", "abc-m.gvb", "xyz-m.gvb", "xyz-2.gvb"]:
        (base / name).write_bytes(b"x")

    dispose_tc_bookmarks(str(base))

    dest = base / "00" / "000"
    moved = sorted(p.name for p in dest.iterdir())
    assert moved == ["abc-1.gvb", "abc-m.gvb", "xyz-2.gvb", "xyz-m.gvb"]


def test_dispose_tc_bookmarks_keeps_both_on_collision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    placed = tmp_path / "00/000/abc-m.gvb"
    placed.parent.mkdir(parents=True)
    placed.write_bytes(b"old")
    (tmp_path / "abc-m.gvb").write_bytes(b"new")
    monkeypatch.setattr(sys, "argv", ["EcoUtilities", "DisposeTCBookmarks", str(tmp_path)])

    with pytest.raises(SystemExit) as exit_info:
        ecoutilities.main()

    assert exit_info.value.code == 1
    assert sorted(path.read_bytes() for path in tmp_path.rglob("*.gvb")) == [b"new", b"old"]


def test_dispose_tc_bookmarks_count_boundary(tmp_path: Path):
    base = tmp_path / "bm"
    base.mkdir()
    for i in range(11):
        (base / f"{i:02d}x-m.gvb").write_bytes(b"x")

    dispose_tc_bookmarks(str(base))

    assert (base / "00" / "000").is_dir()
    assert (base / "00" / "001").is_dir()


class TestRandomList:
    @pytest.mark.parametrize(("count", "expected"), [(0, 0), (63, 63), (64, 64), (100, 64)])
    def test_count(self, tmp_path: Path, count: int, expected: int):
        src = tmp_path / "src"
        src.mkdir()
        for i in range(count):
            (src / f"f{i:03d}.txt").write_bytes(b"x")
        out = tmp_path / "list.txt"

        random_list(str(src), str(out), "utf-8")

        text = out.read_text(encoding="utf-8")
        assert len([line for line in text.splitlines() if line]) == expected

    def test_bom_utf8_sig(self, tmp_path: Path):
        src = tmp_path / "src"
        src.mkdir()
        (src / "a.txt").write_bytes(b"x")
        out = tmp_path / "list.m3u8"

        random_list(str(src), str(out), "utf-8-sig")

        assert out.read_bytes().startswith(b"\xef\xbb\xbf")

    def test_cp932(self, tmp_path: Path):
        src = tmp_path / "src"
        src.mkdir()
        (src / "a.txt").write_bytes(b"x")
        out = tmp_path / "list.txt"

        random_list(str(src), str(out), "cp932")

        assert "a.txt" in out.read_text(encoding="cp932")


def test_sites_xml_roundtrip(tmp_path: Path):
    path = tmp_path / "Sites.xml"
    run_download_custom(str(path))

    sites = load_sites(path)

    assert len(sites) == 1
    site = sites[0]
    assert site.download_folder_path == r"C:\example\dummy"
    assert site.first_url == "http://dummy.example.com/dummy.jsp"
    assert site.base_url == "http://dummy.example.com/"
    assert site.link_patterns == [r"/dummy/content/.*\.jpg"]
    assert site.exclude_patterns == [r"\.avi$"]
    assert site.flat_directory is False


def test_run_download_custom_writes_sample(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    path = tmp_path / "Sites.xml"

    run_download_custom(str(path))

    assert path.exists()
    assert "Sites.xml" in capsys.readouterr().out


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_crawl_single_pattern(tmp_path: Path):
    dl = tmp_path / "dl"
    base = "http://example.com/"
    body = '<a href="http://example.com/img/a.jpg">x</a><a href="http://other.com/b.jpg">y</a>'

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/index.html":
            return httpx.Response(200, text=body)
        if request.url.path == "/img/a.jpg":
            return httpx.Response(200, content=b"JPEGDATA")
        return httpx.Response(404)

    site = Site(
        download_folder_path=str(dl),
        first_url=base + "index.html",
        base_url=base,
        link_patterns=[r"/img/.*\.jpg"],
    )
    with _client(handler) as client:
        download_custom_sites([site], client)

    assert (dl / "img" / "a.jpg").read_bytes() == b"JPEGDATA"
    assert not (dl / "b.jpg").exists()


def test_base_url_without_trailing_slash_saves_under_folder(tmp_path: Path) -> None:
    dl = tmp_path / "dl"
    site = Site(
        download_folder_path=str(dl),
        first_url="http://example.com/index.html",
        base_url="http://example.com",
        link_patterns=[r"\.jpg$"],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        is_page = request.url.path == "/index.html"
        return httpx.Response(200, text=f'<a href="{tmp_path.as_posix()}/img/a.jpg">x</a>' if is_page else "IMG")

    with _client(handler) as client:
        assert download_custom_sites([site], client) == 0

    assert [path.name for path in tmp_path.iterdir()] == ["dl"]
    assert [path.read_bytes() for path in dl.rglob("a.jpg")] == [b"IMG"]


def test_base_url_matches_whole_path_segment(tmp_path: Path) -> None:
    dl = tmp_path / "dl"
    links = ["/dir/a.jpg", "/dir2/b.jpg", "http://example.com/dir/../dir2/c.jpg", "http://example.com/dir/x/../d.jpg"]
    site = Site(
        download_folder_path=str(dl),
        first_url="http://example.com/dir/index.html",
        base_url="http://example.com/dir",
        link_patterns=[r"\.jpg$"],
    )
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        return httpx.Response(200, text="".join(f'<a href="{link}">x</a>' for link in links))

    with _client(handler) as client:
        assert download_custom_sites([site], client) == 0

    assert requested == ["/dir/index.html", "/dir/a.jpg", "/dir/d.jpg"]
    assert sorted(path.name for path in dl.iterdir()) == ["a.jpg", "d.jpg"]


@pytest.mark.windows
@pytest.mark.parametrize("link", [r"..\..\evil.jpg", "a.php?x=/../../../evil.jpg", r"img\..\..\..\evil.jpg"])
def test_links_outside_the_folder_are_not_saved(tmp_path: Path, capsys: pytest.CaptureFixture[str], link: str) -> None:
    dl = tmp_path / "parent" / "dl"
    site = Site(
        download_folder_path=str(dl),
        first_url="http://example.com/dir/index.html",
        base_url="http://example.com/dir",
        link_patterns=[r"\.jpg$"],
    )
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        return httpx.Response(200, text=f'<a href="{link}">x</a><a href="img\\ok.jpg">y</a>')

    with _client(handler) as client:
        assert download_custom_sites([site], client) == 1

    assert [path for path in tmp_path.rglob("*") if path.is_file()] == [dl / "img" / "ok.jpg"]
    assert len(requested) == 2
    assert "保存先フォルダーの外" in capsys.readouterr().out


def test_crawl_two_patterns(tmp_path: Path):
    dl = tmp_path / "dl"
    base = "http://example.com/"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/list.html":
            return httpx.Response(200, text='<a href="http://example.com/page/1.html">p</a>')
        if request.url.path == "/page/1.html":
            return httpx.Response(200, text='<a href="http://example.com/img/x.jpg">i</a>')
        if request.url.path == "/img/x.jpg":
            return httpx.Response(200, content=b"IMG")
        return httpx.Response(404)

    site = Site(
        download_folder_path=str(dl),
        first_url=base + "list.html",
        base_url=base,
        link_patterns=[r"/page/.*\.html", r"/img/.*\.jpg"],
    )
    with _client(handler) as client:
        download_custom_sites([site], client)

    assert (dl / "img" / "x.jpg").read_bytes() == b"IMG"


def test_crawl_exclude_pattern(tmp_path: Path):
    dl = tmp_path / "dl"
    base = "http://example.com/"
    body = '<a href="http://example.com/a.jpg">1</a><a href="http://example.com/skip.avi">2</a>'

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/index.html":
            return httpx.Response(200, text=body)
        return httpx.Response(200, content=b"DATA")

    site = Site(
        download_folder_path=str(dl),
        first_url=base + "index.html",
        base_url=base,
        link_patterns=[r"\.(jpg|avi)$"],
        exclude_patterns=[r"\.avi$"],
    )
    with _client(handler) as client:
        download_custom_sites([site], client)

    assert (dl / "a.jpg").exists()
    assert not (dl / "skip.avi").exists()


def test_crawl_flat_directory(tmp_path: Path):
    dl = tmp_path / "dl"
    base = "http://example.com/"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/index.html":
            return httpx.Response(200, text='<a href="http://example.com/sub/deep/a.jpg">x</a>')
        return httpx.Response(200, content=b"D")

    site = Site(
        download_folder_path=str(dl),
        first_url=base + "index.html",
        base_url=base,
        link_patterns=[r"\.jpg$"],
        flat_directory=True,
    )
    with _client(handler) as client:
        download_custom_sites([site], client)

    assert (dl / "sub_deep_a.jpg").exists()


def test_crawl_skips_existing_file(tmp_path: Path):
    dl = tmp_path / "dl"
    dl.mkdir()
    base = "http://example.com/"
    existing = dl / "a.jpg"
    existing.write_bytes(b"OLD")
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        if request.url.path == "/index.html":
            return httpx.Response(200, text='<a href="http://example.com/a.jpg">x</a>')
        return httpx.Response(200, content=b"NEW")

    site = Site(
        download_folder_path=str(dl),
        first_url=base + "index.html",
        base_url=base,
        link_patterns=[r"\.jpg$"],
    )
    with _client(handler) as client:
        download_custom_sites([site], client)

    assert existing.read_bytes() == b"OLD"
    assert "/a.jpg" not in requested


def test_interrupted_download_is_fetched_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = "http://example.com/"
    site = Site(download_folder_path=str(tmp_path), first_url=base, base_url=base, link_patterns=[r"\.jpg$"])
    write = Path.write_bytes

    def interrupted(self: Path, data: bytes) -> int:
        write(self, data[:1])
        raise KeyboardInterrupt

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text='<a href="a.jpg">x</a>' if request.url.path == "/" else "NEW")

    with _client(handler) as client:
        with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
            patch.setattr(Path, "write_bytes", interrupted)
            download_custom_sites([site], client)
        assert not list(tmp_path.iterdir())
        assert download_custom_sites([site], client) == 0

    assert (tmp_path / "a.jpg").read_bytes() == b"NEW"


class TestMainExitCode:
    @staticmethod
    def _run_main(monkeypatch: pytest.MonkeyPatch, *args: str) -> int | str | None:
        monkeypatch.setattr(sys, "argv", ["EcoUtilities", *args])
        with pytest.raises(SystemExit) as exc_info:
            ecoutilities.main()
        return exc_info.value.code

    def test_delete_empty_folders_exit_code_one_on_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        base = tmp_path / "src"
        (base / "locked").mkdir(parents=True)
        (base / "empty").mkdir()
        (base / "keep").mkdir()
        (base / "keep" / "f.txt").write_bytes(b"x")
        real_rmdir = Path.rmdir

        def flaky_rmdir(self: Path, *args: typing.Any, **kwargs: typing.Any) -> None:
            if self.name == "locked":
                raise PermissionError(errno.EACCES, "denied", str(self))
            real_rmdir(self, *args, **kwargs)

        monkeypatch.setattr(Path, "rmdir", flaky_rmdir)

        assert self._run_main(monkeypatch, "DeleteEmptyFolders", str(base)) == 1
        assert (base / "locked").exists()
        assert not (base / "empty").exists()
        assert "denied" in capsys.readouterr().err

    def test_delete_empty_folders_exit_code_zero_with_only_non_empty(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        base = tmp_path / "src"
        (base / "keep").mkdir(parents=True)
        (base / "keep" / "f.txt").write_bytes(b"x")
        (base / "empty").mkdir()

        assert self._run_main(monkeypatch, "DeleteEmptyFolders", str(base)) == 0
        assert (base / "keep").exists()
        assert not (base / "empty").exists()

    def test_fix_gvb_exit_code_one_when_not_directory(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._run_main(monkeypatch, "FixGVBByFileName", str(tmp_path / "missing"), str(tmp_path)) == 1

    @staticmethod
    def _use_mock_client(monkeypatch: pytest.MonkeyPatch, handler: typing.Callable[[httpx.Request], httpx.Response]) -> None:
        real_client = httpx.Client

        def mock_client(*args: typing.Any, **kwargs: typing.Any) -> httpx.Client:
            del args
            return real_client(transport=httpx.MockTransport(handler), **kwargs)

        monkeypatch.setattr(httpx, "Client", mock_client)

    @staticmethod
    def _write_sites(path: Path, dl: Path, link_patterns: list[str]) -> None:
        site = Site(
            download_folder_path=str(dl),
            first_url="http://example.com/index.html",
            base_url="http://example.com/",
            link_patterns=link_patterns,
        )
        root = ET.Element("ArrayOfSite")
        el = ET.SubElement(root, "Site")
        ET.SubElement(el, "DownloadFolderPath").text = site.download_folder_path
        ET.SubElement(el, "FirstURL").text = site.first_url
        ET.SubElement(el, "BaseURL").text = site.base_url
        links = ET.SubElement(el, "LinkPatterns")
        for pattern in site.link_patterns:
            ET.SubElement(links, "string").text = pattern
        ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)

    def test_download_custom_exit_code_one_when_data_download_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        dl = tmp_path / "dl"
        sites = tmp_path / "Sites.xml"
        self._write_sites(sites, dl, [r"/img/.*\.jpg"])
        body = '<a href="/img/ok.jpg">a</a><a href="/img/ng.jpg">b</a>'

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/index.html":
                return httpx.Response(200, text=body)
            if request.url.path == "/img/ok.jpg":
                return httpx.Response(200, content=b"OK")
            return httpx.Response(500)

        self._use_mock_client(monkeypatch, handler)

        assert self._run_main(monkeypatch, "DownloadCustom", str(sites)) == 1
        assert (dl / "img" / "ok.jpg").read_bytes() == b"OK"
        assert not (dl / "img" / "ng.jpg").exists()

    def test_download_custom_exit_code_one_when_page_download_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        dl = tmp_path / "dl"
        sites = tmp_path / "Sites.xml"
        self._write_sites(sites, dl, [r"/img/.*\.jpg"])

        def handler(request: httpx.Request) -> httpx.Response:
            del request
            return httpx.Response(503)

        self._use_mock_client(monkeypatch, handler)

        assert self._run_main(monkeypatch, "DownloadCustom", str(sites)) == 1

    def test_download_custom_exit_code_zero_without_failure(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        dl = tmp_path / "dl"
        sites = tmp_path / "Sites.xml"
        self._write_sites(sites, dl, [r"/img/.*\.jpg"])

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/index.html":
                return httpx.Response(200, text='<a href="/img/ok.jpg">a</a>')
            return httpx.Response(200, content=b"OK")

        self._use_mock_client(monkeypatch, handler)

        assert self._run_main(monkeypatch, "DownloadCustom", str(sites)) == 0
        assert (dl / "img" / "ok.jpg").read_bytes() == b"OK"

    def test_download_custom_follows_redirects(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        dl = tmp_path / "dl"
        sites = tmp_path / "Sites.xml"
        self._write_sites(sites, dl, [r"/img/.*\.jpg"])

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.scheme == "http":
                return httpx.Response(301, headers={"Location": str(request.url.copy_with(scheme="https"))})
            return httpx.Response(200, text='<a href="/img/ok.jpg">a</a>' if request.url.path == "/index.html" else "OK")

        self._use_mock_client(monkeypatch, handler)

        assert self._run_main(monkeypatch, "DownloadCustom", str(sites)) == 0
        assert (dl / "img" / "ok.jpg").read_bytes() == b"OK"

    def test_download_custom_reports_missing_link_patterns_without_access(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        sites = tmp_path / "Sites.xml"
        self._write_sites(sites, tmp_path / "dl", [])
        requested = []

        def handler(request: httpx.Request) -> httpx.Response:
            requested.append(request.url)
            return httpx.Response(200, text="")

        self._use_mock_client(monkeypatch, handler)

        assert self._run_main(monkeypatch, "DownloadCustom", str(sites)) == 1
        assert not requested
        assert "LinkPatterns" in capsys.readouterr().out
