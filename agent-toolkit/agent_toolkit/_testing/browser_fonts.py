"""文字幅に依存する判定（選択欄の切れなど）が、環境に入っているフォントの違いで手元とCIで食い違わないよう、CIの描画に使
われるDebianのパッケージをバージョンとハッシュで固定して取得・展開し、Chromiumにそのフォントだけを読ませる。
pyfltr: allow-comment(判断の理由)
"""

import hashlib
import http.client
import io
import os
import pathlib
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request

from agent_toolkit._common import network_failures, network_retry

_PACKAGES = (
    (
        "fonts-wqy-zenhei_0.9.45-8_all.deb",
        "cfed2c29164ff2f133e40ed2046610b172b8618d174840936ac4ec9b6fd668e7",
        "https://deb.debian.org/debian/pool/main/f/fonts-wqy-zenhei/fonts-wqy-zenhei_0.9.45-8_all.deb",
    ),
    (
        "fonts-liberation_2.1.5-3_all.deb",
        "3d5c47480067b9615f6bf9b0eda6eefcab9d837af609827015445e8e759b5b8c",
        "https://deb.debian.org/debian/pool/main/f/fonts-liberation/fonts-liberation_2.1.5-3_all.deb",
    ),
)
_FONT_SUFFIXES = (".ttf", ".ttc", ".otf")
_COMPLETE = "complete"
FONT_DIRECTORY_NAME = "agent-toolkit-test-fonts"
CONFIG_FILE = pathlib.Path(__file__).with_name("browser_fonts.conf")


class FontFetchError(RuntimeError):
    pass


def cache_root(cache_home: pathlib.Path) -> pathlib.Path:
    key = hashlib.sha256("\n".join(digest for _, digest, _ in _PACKAGES).encode()).hexdigest()[:16]
    return cache_home / FONT_DIRECTORY_NAME / key


def fetch_command(root: pathlib.Path) -> list[str]:
    return [sys.executable, "-m", "agent_toolkit._testing.browser_fonts", str(root)]


def ensure(root: pathlib.Path) -> None:
    if (root / _COMPLETE).is_file():
        return
    command = fetch_command(root)
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    if result.returncode != 0 or not (root / _COMPLETE).is_file():
        raise FontFetchError(
            "ブラウザー試験のフォントを取得できない。別のフォントで描くと手元とCIで文字幅が変わるため、試験を始めない。"
            f"理由: {result.stderr.strip() or result.stdout.strip()}。"
            f"ネットワークに接続できる状態で次のコマンドを実行してから再実行する: {' '.join(command)}"
        )


def chromium_environment(root: pathlib.Path) -> dict[str, str]:
    """設定ファイルは`prefix="xdg"`でフォントを`XDG_DATA_HOME`、キャッシュを`XDG_CACHE_HOME`の下から探す。
    pyfltr: allow-comment(外部制約)
    """
    return {
        **os.environ,
        "FONTCONFIG_FILE": str(CONFIG_FILE),
        "XDG_DATA_HOME": str(root / "data"),
        "XDG_CACHE_HOME": str(root / "cache"),
    }


def _retryable_download(error: Exception) -> bool:
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    return (
        isinstance(reason, ssl.SSLEOFError)
        or network_failures.is_incomplete_response(error)
        or network_failures.is_transient_exception(error)
    )


def _download(name: str, digest: str, url: str) -> bytes:
    def read(remaining: float) -> bytes:
        try:
            with urllib.request.urlopen(url, timeout=remaining) as response:  # noqa: S310
                return response.read()
        except urllib.error.HTTPError as error:
            error.close()
            raise

    try:
        content = network_retry.retry_call(read, deadline=time.monotonic() + 60, max_retries=2, retry_if=_retryable_download)
    except (OSError, http.client.HTTPException) as error:
        # trixieの更新でバージョンが消えたときはCIのバージョンも変わるため、_PACKAGESをCIのバージョンへ更新する。
        # pyfltr: allow-comment(外部制約)
        raise FontFetchError(f"{name}を取得できない（{url}: {error}）") from error
    if hashlib.sha256(content).hexdigest() != digest:
        raise FontFetchError(f"{name}のSHA-256が一致しない（{url}）")
    return content


def _ar_member(archive: bytes, prefix: str) -> bytes:
    if not archive.startswith(b"!<arch>\n"):
        raise FontFetchError("debの形式ではない")
    offset = 8
    while offset + 60 <= len(archive):
        header = archive[offset : offset + 60]
        name = header[:16].decode("ascii").strip().rstrip("/")
        size = int(header[48:58].decode("ascii").strip())
        start = offset + 60
        if name.startswith(prefix):
            return archive[start : start + size]
        offset = start + size + (size % 2)
    raise FontFetchError(f"debに{prefix}が無い")


def _extract(archive: bytes, destination: pathlib.Path) -> None:
    data = _ar_member(archive, "data.tar.xz")
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:xz") as tar:
        for member in tar.getmembers():
            if member.isfile() and member.name.endswith(_FONT_SUFFIXES):
                source = tar.extractfile(member)
                assert source is not None
                (destination / pathlib.PurePosixPath(member.name).name).write_bytes(source.read())


def fetch(root: pathlib.Path) -> None:
    root.parent.mkdir(parents=True, exist_ok=True)
    staging = pathlib.Path(tempfile.mkdtemp(prefix=".fetch-", dir=root.parent))
    try:
        fonts = staging / "data" / FONT_DIRECTORY_NAME
        fonts.mkdir(parents=True)
        (staging / "cache").mkdir()
        for name, digest, url in _PACKAGES:
            _extract(_download(name, digest, url), fonts)
        (staging / _COMPLETE).touch()
        if root.exists() and not (root / _COMPLETE).is_file():
            shutil.rmtree(root)
        try:
            staging.rename(root)
        except OSError:
            if not (root / _COMPLETE).is_file():
                raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("使い方: python -m agent_toolkit._testing.browser_fonts <展開先のディレクトリ>", file=sys.stderr)
        return 2
    try:
        fetch(pathlib.Path(argv[0]))
    except (FontFetchError, OSError, tarfile.TarError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
