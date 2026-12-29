# PYTHON_ARGCOMPLETE_OK

import argparse
import datetime
import errno
import html
import ntpath
import os
import random
import re
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path

import pydantic
lazy import httpx

from pytools._internal import common, ecoutilities_args, file_ops

_RANDOM_TAKE = 64
_BLOCK_SIZE = 256
_GVB_ENCODING = "utf-16"
_RE_QUOTED = re.compile(r"""(href|src)\s*=\s*["']([^"']+)["']""")
_HTTP_TIMEOUT = 30.0


def main(args: argparse.Namespace | None = None) -> None:
    if args is None:
        args = ecoutilities_args.parse_args()

    if args.mode is None:
        print("Usage: EcoUtilities mode ...。EcoUtilities --helpで有効なmodeと引数を確認してください。")
        sys.exit(1)

    failures = 0
    if args.mode == "YearMonthFolder256":
        failures = year_month_folder_256(args.dirs)
    elif args.mode == "DeleteEmptyFolders":
        failures = delete_empty_folders(args.dirs)
    elif args.mode == "FixGVBByFileName":
        failures = fix_gvb_by_file_name(args.gvb_dir, args.data_dir)
    elif args.mode == "DisposeTCBookmarks":
        failures = dispose_tc_bookmarks(args.path)
    elif args.mode in ("RandomList", "RandomM3U8"):
        failures = random_list(args.dir, args.list_path, args.encoding)
    elif args.mode == "DownloadCustom":
        failures = run_download_custom(args.sites_file)
    sys.exit(1 if failures else 0)


def year_month_folder_256(dirs: list[str]) -> int:
    failures = file_ops.Failures()
    for dir_str in dirs:
        base = Path(dir_str)
        times: dict[Path, float] = {}
        for path in file_ops.scan(base, failures):
            with failures.keep_going(path):
                if file_ops.is_file(path):
                    times[path] = path.stat().st_mtime
        files = sorted(times, key=times.__getitem__)
        block_count = (len(files) + _BLOCK_SIZE - 1) // _BLOCK_SIZE
        last_year = 0
        last_month = 0
        same_date_count = 0
        for i in range(block_count):
            first = datetime.datetime.fromtimestamp(times[files[i * _BLOCK_SIZE]])
            if last_year == first.year and last_month == first.month:
                same_date_count += 1
            else:
                same_date_count = 0
                last_year = first.year
                last_month = first.month
            folder = base / str(first.year) / f"{first.year}-{first.month:02d}-{same_date_count:02d}"
            folder.mkdir(parents=True, exist_ok=True)
            block = files[i * _BLOCK_SIZE : (i + 1) * _BLOCK_SIZE]
            for src in block:
                dst = folder / src.name
                with failures.keep_going(src):
                    if str(src).casefold() != str(dst).casefold():
                        file_ops.move(src, dst)
                    print(dst)
    return failures.count


def delete_empty_folders(dirs: list[str]) -> int:
    failures = file_ops.Failures()
    for dir_str in dirs:
        base = Path(dir_str)
        entries = file_ops.scan(base, failures)
        unreadable = {path for path, _ in failures.details}
        subdirs = [p for p in entries if p not in unreadable and p.is_dir() and not common.is_link_like(p)]
        subdirs.sort(key=str, reverse=True)
        for d in subdirs:
            try:
                d.rmdir()
                print(d)
            except OSError as e:
                if e.errno != errno.ENOTEMPTY:
                    failures.count += 1
                    print(e, file=sys.stderr)
    return failures.count


def fix_gvb_by_file_name(gvb_dir: str, data_dir: str) -> int:
    gvb_base = Path(gvb_dir)
    data_base = Path(data_dir)
    if not (gvb_base.is_dir() and data_base.is_dir()):
        print(
            f"Usage: EcoUtilities FixGVBByFileName gvbファイルフォルダ "
            f"データフォルダ。"
            f"ディレクトリ指定が不正です: gvb={gvb_dir}, data={data_dir}。"
            f"存在するディレクトリを指定して再実行してください。"
        )
        return 1

    failures = file_ops.Failures()
    name_to_path: dict[str, str] = {}
    for path in file_ops.scan(data_base, failures):
        with failures.keep_going(path):
            if file_ops.is_file(path) and len(path.name) >= 32 + 4:
                name_to_path[path.name] = str(path)

    for gvb_file in file_ops.scan(gvb_base, failures):
        if gvb_file.match("*.gvb"):
            with failures.keep_going(gvb_file):
                _fix_gvb(gvb_file, name_to_path)
    return failures.count


def _fix_gvb(gvb_file: Path, name_to_path: dict[str, str]) -> None:
    updated = False
    out_lines: list[str] = []
    for line in gvb_file.read_text(encoding=_GVB_ENCODING).splitlines():
        new_path = name_to_path.get(ntpath.basename(line))
        if ntpath.isabs(line) and ".zip\\" not in line and not Path(line).exists() and new_path is not None:
            print(new_path)
            out_lines.append(new_path)
            updated = True
        else:
            out_lines.append(line)
    if updated:
        content = "".join(line + os.linesep for line in out_lines)
        file_ops.write_bytes(gvb_file, content.encode(_GVB_ENCODING))
        print("更新：    " + str(gvb_file))
    else:
        print("スキップ：" + str(gvb_file))


def dispose_tc_bookmarks(path_str: str) -> int:
    base = Path(path_str)
    failures = file_ops.Failures()
    keys: dict[Path, str] = {}
    for path in file_ops.scan(base, failures):
        if path.match("*.gvb"):
            with failures.keep_going(path):
                keys[path] = _prefix(path) + _mtime(path).strftime("%Y%m%d%H%M%S")
    files = sorted(keys, key=keys.__getitem__)
    count = 0
    for marker in files:
        if not marker.stem.casefold().endswith("-m"):
            continue
        prefix = _prefix(marker)
        dest_dir = base / f"{count // 100:02d}" / f"{count // 10:03d}"
        dest_dir.mkdir(parents=True, exist_ok=True)
        for file in files:
            if file.stem.casefold().startswith(prefix.casefold()):
                dst = dest_dir / file.name
                with failures.keep_going(file):
                    if file != dst and not file_ops.is_missing(file):
                        file_ops.move(file, dst)
        count += 1
    return failures.count


def random_list(dir_str: str, list_path: str, encoding: str) -> int:
    failures = file_ops.Failures()
    files = file_ops.scan_files(Path(dir_str), failures, "*", recursive=True)
    if failures.count:
        return failures.count
    selected = random.sample(files, min(_RANDOM_TAKE, len(files)))
    output = Path(list_path)
    with failures.keep_going(output):
        file_ops.write_bytes(output, os.linesep.join(map(str, selected)).encode(encoding))
    return failures.count


class Site(pydantic.BaseModel):
    download_folder_path: str
    first_url: str
    base_url: str
    link_patterns: list[str] = pydantic.Field(default_factory=list)
    exclude_patterns: list[str] = pydantic.Field(default_factory=list)
    flat_directory: bool = False


def run_download_custom(sites_file: str) -> int:
    path = Path(sites_file)
    if not path.exists():
        _write_sample_sites(path)
        print(
            f"Sites.xmlを出力しました: {path}。"
            f"保存先とURL・リンクパターンを編集し、同じ設定ファイルを指定してEcoUtilities "
            f"DownloadCustomを再実行してください。"
        )
        return 0
    sites = load_sites(path)
    with httpx.Client(timeout=_HTTP_TIMEOUT, follow_redirects=True) as client:
        return download_custom_sites(sites, client)


def download_custom_sites(sites: list[Site], client: httpx.Client) -> int:
    visited: set[str] = set()
    failures = 0
    for site in sites:
        print(f"処理開始: {site.first_url} => {site.download_folder_path}")
        if not site.link_patterns:
            failures += 1
            print("リンクパターンが未設定のため、取得せずに次へ進みます。設定ファイルのLinkPatternsを追加してください。")
            continue
        link_patterns = [re.compile(p) for p in site.link_patterns]
        exclude_patterns = [re.compile(p) for p in site.exclude_patterns]
        failures += _download_by_pattern(site, client, site.first_url, link_patterns, exclude_patterns, visited)
    return failures


def _download_by_pattern(
    site: Site,
    client: httpx.Client,
    url: str,
    patterns: list[re.Pattern[str]],
    exclude_patterns: list[re.Pattern[str]],
    visited: set[str],
) -> int:
    if url in visited:
        return 0
    failures = 0
    visited.add(url)
    try:
        print("ダウンロード中: " + url)
        response = client.get(url)
        response.raise_for_status()
        data = response.text
        first_pattern = patterns[0]
        second_pattern = patterns[1] if len(patterns) >= 2 else None
        for m in _RE_QUOTED.finditer(data):
            child_url = html.unescape(m.group(2))
            if child_url == "#":
                continue
            download_uri = _resolve_dots(urllib.parse.urljoin(url, child_url))
            if not _is_in_site(download_uri, site.base_url):
                continue
            if first_pattern.search(download_uri):
                if len(patterns) == 1:
                    failures += _download_data(site, client, download_uri, exclude_patterns, visited)
                else:
                    failures += _download_by_pattern(site, client, download_uri, patterns, exclude_patterns, visited)
            elif second_pattern is not None and second_pattern.search(download_uri):
                if len(patterns) == 2:
                    failures += _download_data(site, client, download_uri, exclude_patterns, visited)
                else:
                    failures += _download_by_pattern(site, client, download_uri, patterns[1:], exclude_patterns, visited)
    except Exception as e:  # noqa: BLE001  # クロール継続のため個別URLの失敗を捕捉する（C#のcatch相当）。
        failures += 1
        print(
            "ダウンロードに失敗: "
            + url
            + (
                "。"
                "他のURLの処理は続行します。"
                "URLと接続状態を確認し、同じ設定ファイルでEcoUtilities DownloadCustomを再実行してください。"
            )
        )
        print(e)
    return failures


def _resolve_dots(uri: str) -> str:
    # `urljoin`は、ホストを含むリンクのパスにある`..`を解決しない。 pyfltr: allow-comment(外部制約)
    if ".." not in uri:
        return uri
    return urllib.parse.urljoin(uri, urllib.parse.urlunsplit(("", "", *urllib.parse.urlsplit(uri)[2:])))


def _is_in_site(uri: str, base_url: str) -> bool:
    if not uri.startswith(base_url):
        return False
    return not base_url or base_url.endswith("/") or "?" in base_url or uri[len(base_url) :][:1] in ("", "/", "?", "#")


def _download_data(
    site: Site,
    client: httpx.Client,
    download_uri: str,
    exclude_patterns: list[re.Pattern[str]],
    visited: set[str],
) -> int:
    try:
        if download_uri in visited:
            return 0
        visited.add(download_uri)
        if any(p.search(download_uri) for p in exclude_patterns):
            return 0
        rel = download_uri[len(site.base_url) :]
        if site.flat_directory:
            for c in '\\/?:*"><|':
                rel = rel.replace(c, "_")
        else:
            for c in '?:*"><|':
                rel = rel.replace(c, "_")
            rel = rel.replace("\\", "/").lstrip("/")
        folder = Path(os.path.abspath(site.download_folder_path))
        download_path = Path(os.path.abspath(folder / rel))
        if not download_path.is_relative_to(folder):
            raise ValueError(f"保存先フォルダーの外を指すリンクのため保存しません: {download_path}")
        if not download_path.exists():
            download_path.parent.mkdir(parents=True, exist_ok=True)
            print("データのダウンロード中: " + download_uri)
            response = client.get(download_uri)
            response.raise_for_status()
            file_ops.write_bytes(download_path, response.content)
    except Exception as e:  # noqa: BLE001  # クロール継続のため個別URLの失敗を捕捉する（C#のcatch相当）。
        print(
            "データのダウンロードに失敗: "
            + download_uri
            + (
                "。"
                "他のURLの処理は続行します。"
                "URL・接続状態・保存先の書き込み権限を確認し、同じ設定ファイルでEcoUtilities "
                "DownloadCustomを再実行してください。"
            )
        )
        print(e)
        return 1
    return 0


def load_sites(path: Path) -> list[Site]:
    root = ET.parse(path).getroot()
    sites: list[Site] = []
    for el in root.findall("Site"):
        sites.append(
            Site(
                download_folder_path=el.findtext("DownloadFolderPath", default=""),
                first_url=el.findtext("FirstURL", default=""),
                base_url=el.findtext("BaseURL", default=""),
                link_patterns=_strings(el, "LinkPatterns"),
                exclude_patterns=_strings(el, "ExcludePatterns"),
                flat_directory=el.findtext("FlatDirectory", default="false").strip().lower() == "true",
            )
        )
    return sites


def _write_sample_sites(path: Path) -> None:
    root = ET.Element("ArrayOfSite")
    site = ET.SubElement(root, "Site")
    ET.SubElement(site, "DownloadFolderPath").text = r"C:\example\dummy"
    ET.SubElement(site, "FirstURL").text = "http://dummy.example.com/dummy.jsp"
    ET.SubElement(site, "BaseURL").text = "http://dummy.example.com/"
    link = ET.SubElement(site, "LinkPatterns")
    ET.SubElement(link, "string").text = r"/dummy/content/.*\.jpg"
    exclude = ET.SubElement(site, "ExcludePatterns")
    ET.SubElement(exclude, "string").text = r"\.avi$"
    ET.SubElement(site, "FlatDirectory").text = "false"
    tree = ET.ElementTree(root)
    ET.indent(tree)
    tree.write(path, encoding="utf-8", xml_declaration=True)


def _strings(parent: ET.Element, container: str) -> list[str]:
    node = parent.find(container)
    if node is None:
        return []
    return [child.text or "" for child in node.findall("string")]


def _mtime(path: Path) -> datetime.datetime:
    return datetime.datetime.fromtimestamp(path.stat().st_mtime)


def _prefix(path: Path) -> str:
    return path.name[:3]


if __name__ == "__main__":
    main()
