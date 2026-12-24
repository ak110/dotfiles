from __future__ import annotations

import dataclasses
import datetime
import pathlib

from agent_toolkit._atk.loop import children
from agent_toolkit._atk.wi import lease
from agent_toolkit._common import private_notes as _private_notes

INTERVAL_SECONDS = 900.0


def reconcile(supervisor_id: str, now: datetime.datetime, notes: pathlib.Path | None = None) -> lease.Result | None:
    location = _private_notes.default_private_notes() if notes is None else notes
    if not (location / ".git").exists():
        return None
    base = lease.observer({children.SESSION_ENV: supervisor_id})
    observer = dataclasses.replace(base, supervisor=lambda: (supervisor_id, True))
    return lease.reconcile(location, now=now, observer=observer)
