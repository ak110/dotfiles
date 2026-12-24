"""親を失ったプロセスの回収はPID 1に任される。
PID 1が子を回収しないコンテナ（CIのcontainer jobの`tail -f /dev/null`など）では、止めたプロセスがゾンビで残り、
`psutil.pid_exists`は存在とみなし続ける。 pyfltr: allow-comment(外部制約)
"""

import psutil


def stopped(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)
    except psutil.NoSuchProcess:
        return True
