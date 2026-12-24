"""画面の試験と操作を、ホストのリンク・アドレスの変化が届かない`lo`だけのネットワーク名前空間で動かす。  pyfltr: allow-comment

Chromiumはホストのネットワークの変化を検知すると、読み込み中の要求を`net::ERR_NETWORK_CHANGED`で打ち切る。
同じホストで他の作業のコンテナーが起動・終了すると、画面のモジュールの取得が打ち切られて画面が初期化されない。
名前空間を作れない環境（Linux以外、非特権のユーザー名前空間が無効）では、切り離さずに動かす。

    python -m agent_toolkit._testing.network_isolation <コマンド> [<引数>...]
"""

import os
import shlex
import shutil
import subprocess
import sys

ISOLATED_ENV = "AGENT_TOOLKIT_NETWORK_ISOLATED"
"""ホストでのOSアカウントの番号を、切り離した中へ渡す。入れ子の実行は、値があれば切り離し直さない。  pyfltr: allow-comment"""
_PROBE_TIMEOUT_SECONDS = 60


def isolated() -> bool:
    return bool(os.environ.get(ISOLATED_ENV))


def host_uid() -> str:
    """ホストでのOSアカウントの番号を返す。切り離した中の`os.geteuid`は、どのOSアカウントでも0になる。  pyfltr: allow-comment"""
    return os.environ.get(ISOLATED_ENV) or str(os.geteuid())


def prefix() -> list[str]:
    """切り離して起動する前置きを返す。名前空間を作れなければ空を返す。  pyfltr: allow-comment"""
    if not sys.platform.startswith("linux"):
        return []
    unshare = shutil.which("unshare")
    ip = shutil.which("ip") or next((path for path in ("/usr/sbin/ip", "/sbin/ip") if os.access(path, os.X_OK)), None)
    if unshare is None or ip is None:
        return []
    try:
        probe = subprocess.run(
            [unshare, "-rn", ip, "link", "set", "lo", "up"], capture_output=True, timeout=_PROBE_TIMEOUT_SECONDS, check=False
        )
    except OSError, subprocess.SubprocessError:
        return []
    if probe.returncode != 0:
        return []
    script = f'{shlex.quote(ip)} link set lo up && export {ISOLATED_ENV}={os.geteuid()} && exec "$@"'
    return [unshare, "-rn", "sh", "-c", script, "sh"]


def main(argv: list[str]) -> int:
    if not argv:
        print("切り離して動かすコマンドを指定する", file=sys.stderr)
        return 2
    command = argv if isolated() else [*prefix(), *argv]
    os.execvp(command[0], command)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
