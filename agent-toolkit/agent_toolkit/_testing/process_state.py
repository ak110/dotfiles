"""試験が止めたプロセスの終了を、実行環境のPID 1の働きに依らずに判定する。  pyfltr: allow-comment

親を失ったプロセスの回収はPID 1に任される。
PID 1が子を回収しないコンテナ（CIのcontainer jobの`tail -f /dev/null`など）では、止めたプロセスがゾンビで残り、
`psutil.pid_exists`は存在とみなし続ける。
"""

import psutil


def stopped(pid: int) -> bool:
    """`pid`のプロセスがないか、ゾンビ・終了の状態ならTrueを返す。  pyfltr: allow-comment"""
    try:
        return psutil.Process(pid).status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)
    except psutil.NoSuchProcess:
        return True
