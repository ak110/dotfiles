"""GitHub Releaseから取得する実行ファイルの、内容の検査と導入の記録。  pyfltr: allow-comment"""

import hashlib
import sys

lazy import httpx

from pytools._internal import http_retry


def marker(release: str, content: bytes) -> str:
    return f"{release} {hashlib.sha256(content).hexdigest()}\n"


def is_installed(record: str, release: str, content: bytes) -> bool:
    return record == marker(release, content) and _is_executable(content)


def download(client: httpx.Client, url: str) -> bytes:
    """実行ファイルを取得する。プロキシの案内など、別の内容が届いたら`RuntimeError`にする。  pyfltr: allow-comment"""
    content = http_retry.get(client, url).content
    if not _is_executable(content):
        raise RuntimeError(f"取得した内容が実行ファイルではない: {url}")
    return content


def _is_executable(content: bytes) -> bool:
    return content.startswith(b"MZ" if sys.platform == "win32" else b"\x7fELF")
