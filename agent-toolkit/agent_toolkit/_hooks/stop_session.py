import json
lazy import collections.abc
lazy import time

lazy from agent_toolkit._common.file_lock import locked_rotate_and_append as _locked_rotate_and_append
lazy from agent_toolkit._common.session_record_paths import stop_log_path


def append_stop_log(session_id: str, decision: str, context: dict, *, max_bytes: int = 1_000_000) -> None:
    if not session_id:
        return
    timestamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
    fields = " ".join(f"{key}={value}" for key, value in context.items())
    line = f"{timestamp} decision={decision}" + (f" {fields}" if fields else "") + "\n"
    _locked_rotate_and_append(stop_log_path(session_id), line, max_bytes)


def parse_stop_session(raw_stdin: str, approve: collections.abc.Callable[[], None]) -> tuple[str, dict] | None:
    try:
        payload = json.loads(raw_stdin)
    except json.JSONDecodeError, ValueError:
        approve()
        return None
    if not isinstance(payload, dict):
        approve()
        return None

    session_id = payload.get("session_id", "")
    if not isinstance(session_id, str) or not session_id:
        approve()
        return None

    return session_id, payload
