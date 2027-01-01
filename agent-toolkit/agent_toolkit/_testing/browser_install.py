"""依存の更新でPlaywrightが求めるChromiumのバージョンが変わっても、試験を始める担当が手で導入せずに済むよう、起動時に導入する。

`playwright install`は、登録済みのPlaywrightのどれも求めないバージョンを消す。導入済みかを自前で判定して省くと、この作業ツリー
のPlaywrightが登録されず、別の作業ツリーの導入で使用中のChromiumが消えるため、毎回実行する（導入済みなら通信せずに終わる）。
pyfltr: allow-comment(外部制約)
"""

import os
import subprocess
import sys

import pytest

from agent_toolkit._common import storage_locations

_FAILURE_ENV = "AGENT_TOOLKIT_BROWSER_INSTALL_FAILURE"
_COMMAND = ("-m", "playwright", "install", "chromium")


def ensure() -> None:
    # 試験の中から起動したpytestは、隔離した保存先へ導入し直さない。 pyfltr: allow-comment(判断の理由)
    if os.environ.get(storage_locations.TEST_ISOLATION_ENV):
        return
    command = [sys.executable, *_COMMAND]
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    if result.returncode != 0:
        raise pytest.UsageError(
            "ブラウザー試験のChromiumを導入できないため、試験を始めない。"
            f"理由: {result.stderr.strip() or result.stdout.strip()}。"
            f"ネットワークに接続できる状態で次のコマンドを実行してから再実行する: {' '.join(command)}"
        )


def ensure_or_remember() -> None:
    """ほかの試験も選ぶ起動は止めず、起動し直した後のプロセスとワーカーへ、理由を環境変数で渡す。
    pyfltr: allow-comment(判断の理由)
    """
    os.environ.pop(_FAILURE_ENV, None)
    try:
        ensure()
    except pytest.UsageError as error:
        os.environ[_FAILURE_ENV] = str(error)


def fail_browser_test(item: pytest.Item) -> None:
    if item.get_closest_marker("browser") is not None and (reason := os.environ.get(_FAILURE_ENV)):
        pytest.fail(reason, pytrace=False)
