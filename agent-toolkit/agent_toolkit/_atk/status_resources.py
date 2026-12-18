import os

WI_QUEUE_LOCK_TIMEOUT = "repo_lock_timeout"


def queue_pressure(now: float) -> tuple[int, int, float] | None:
    from itertools import islice

    try:
        from pyfltr import file_lock
        from pyfltr.command import execution_slot

        root = execution_slot.default_lock_dir()
        pending = list(islice(root.glob("execution.wait-*"), 257))
        if len(pending) > 256:
            return None
        ages = []
        for path in pending:
            if path.is_symlink() or (held := file_lock.probe_lock(path)) is None:
                return None
            if held:
                try:
                    ages.append(max(0.0, now - path.stat().st_mtime))
                except FileNotFoundError:
                    continue
        return execution_slot.slot_count(), len(ages), max(ages, default=0.0)
    except AttributeError, ImportError, OSError, ValueError:
        return None


def load_pressure() -> tuple[float, int] | None:
    try:
        return os.getloadavg()[0], len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    except AttributeError, OSError:
        return None


def occupied_slots() -> int | None:
    try:
        from pyfltr.command import execution_slot

        return sum(owner.is_alive() for owner in execution_slot.read_owners())
    except AttributeError, ImportError, OSError, ValueError:
        return None


WI_QUEUE_LOCAL_LOCK_DEFERRED = "local_lock_deferred"
