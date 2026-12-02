import re
from collections.abc import Callable, Iterator, Mapping
lazy import os
lazy import pathlib

lazy from agent_toolkit._common import runtime_environment, state_paths
lazy from agent_toolkit._common.atomic_file import atomic_write
lazy from agent_toolkit._common.delegated_session import is_delegated
lazy from agent_toolkit._common.session_state import read_state, update_state

_SESSION_ENV = "AGENT_TOOLKIT_PROCESS_LOOP_SESSION"
_SESSION_ID_ENV = "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID"
CLAIM_ENV = "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_CLAIM"
CONTROL_ROOT_ENV = "AGENT_TOOLKIT_PROCESS_LOOP_CONTROL_ROOT"
ONCE_ENV = "AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ONCE"
_CLAIM_STATE_PREFIX = "process-loop-claim-"
_CLAIMED_KEY = "claimed_session_id"
_PREDECESSOR_KEY = "rotation_predecessor"
_HANDOFF_KEY = "rotation_handoff"
REPORT_SAVED_AT_KEY = "process_loop_report_saved_at"
_TOKEN = re.compile(r"[A-Za-z0-9_-]+\Z")


def _configured_control_root(environment: Mapping[str, str]) -> pathlib.Path | None:
    if (
        (configured := environment.get(CONTROL_ROOT_ENV))
        and environment.get(_SESSION_ENV) == "1"
        and not is_delegated(environment)
    ):
        path = pathlib.Path(configured)
        if path.is_absolute() and "\0" not in configured:
            return path
    return None


def control_root(environ: Mapping[str, str] | None = None) -> pathlib.Path:
    environment = runtime_environment.environment() if environ is None else environ
    return _configured_control_root(environment) or state_paths.state_dir()


def _read_claim(key: str, environ: Mapping[str, str]) -> dict:
    root = _configured_control_root(environ)
    return read_state(key, state_root=root) if root is not None else read_state(key)


def _update_claim(key: str, mutator: Callable[[dict], dict | None], environ: Mapping[str, str]) -> bool:
    root = _configured_control_root(environ)
    return update_state(key, mutator, state_root=root) if root is not None else update_state(key, mutator)


def record_codex_report_save(session_id: str, started_at: float, environ: Mapping[str, str]) -> bool:
    if (
        session_id != environ.get("CODEX_THREAD_ID")
        or not _TOKEN.fullmatch(session_id)
        or is_delegated(environ)
        or not is_identified_process_loop_session(session_id, environ)
    ):
        return True

    def update(state: dict) -> dict:
        previous = state.get(REPORT_SAVED_AT_KEY)
        when = max(previous, started_at) if isinstance(previous, (int, float)) else started_at
        return {**state, REPORT_SAVED_AT_KEY: when}

    return update_state(session_id, update)


def _claim_key(environ: Mapping[str, str]) -> str | None:
    token = environ.get(CLAIM_ENV)
    return f"{_CLAIM_STATE_PREFIX}{token}" if token and _TOKEN.match(token) else None


def _expected_session_id(environ: Mapping[str, str]) -> str | None:
    if (expected_id := environ.get(_SESSION_ID_ENV)) is not None:
        return expected_id
    return claimed_process_loop_session_id(environ)


def claimed_process_loop_session_id(environ: Mapping[str, str]) -> str | None:
    key = _claim_key(environ)
    claimed = _read_claim(key, environ).get(_CLAIMED_KEY) if key else None
    return claimed if isinstance(claimed, str) else None


def is_process_loop_session(session_id: str | None, environ: Mapping[str, str]) -> bool:
    """`atk wi process-loop`が起動した会話のhookかを返す。  pyfltr: allow-comment

    入れ子の非対話CLIは親の環境印を継承しても、hook入力の会話IDは異なる。
    統括の会話IDを確定できる場合は両IDの一致で判定する。確定できない旧起動では、環境印だけを使う既存の判定を維持する。
    """
    if environ.get(_SESSION_ENV) != "1":
        return False
    expected_id = _expected_session_id(environ)
    if expected_id is None:
        return True
    return bool(expected_id) and session_id == expected_id


def is_identified_process_loop_session(session_id: str | None, environ: Mapping[str, str]) -> bool:
    """統括の会話IDを確定でき、hook入力の会話IDと一致する場合だけ真を返す。

    終了要求は祖先の対話CLIへ届くため、環境印だけで判定すると、
    統括が入れ子で起動した非対話CLIのhookから外側の統括を止めうる。
    """
    expected_id = identified_process_loop_session_id(environ)
    return expected_id is not None and session_id == expected_id


def identified_process_loop_session_id(environ: Mapping[str, str]) -> str | None:
    return (_expected_session_id(environ) or None) if environ.get(_SESSION_ENV) == "1" else None


def _rotation_directory(state_root: pathlib.Path | None = None) -> pathlib.Path:
    if state_root is None or state_root == state_paths.state_dir():
        state_root = control_root()
    return state_root / "process-loop-predecessors"


def rotation_predecessors(session_id: str, *, state_root: pathlib.Path | None = None) -> frozenset[str]:
    return frozenset(iter_rotation_predecessors(session_id, state_root=state_root))


def iter_rotation_predecessors(session_id: str, *, state_root: pathlib.Path | None = None) -> Iterator[str]:
    directory = _rotation_directory(state_root)
    seen = {session_id}
    current = session_id
    while _TOKEN.fullmatch(current):
        try:
            previous = (directory / current).read_text(encoding="utf-8")
        except FileNotFoundError, UnicodeError:
            break
        if not _TOKEN.fullmatch(previous) or previous in seen:
            break
        seen.add(previous)
        yield previous
        current = previous


def _record_predecessor(session_id: str, previous: str, environ: Mapping[str, str]) -> None:
    directory = _rotation_directory(control_root(environ))
    directory.mkdir(parents=True, exist_ok=True)
    atomic_write(directory / session_id, previous)


def prepare_rotation_launch(environ: Mapping[str, str], previous: str) -> None:
    if not _TOKEN.fullmatch(previous):
        raise ValueError("交代元の会話IDが不正です")
    if identifier := environ.get(_SESSION_ID_ENV):
        if not _TOKEN.fullmatch(identifier) or identifier == previous:
            raise ValueError("後任の会話IDが不正です")
        _record_predecessor(identifier, previous, environ)
        return
    key = _claim_key(environ)
    if key is None or not _update_claim(key, lambda state: {**state, _PREDECESSOR_KEY: previous}, environ):
        raise OSError("統括の起動に交代元を記録できません")


def rotation_handoff(session_id: str | None, environ: Mapping[str, str]) -> pathlib.Path | None:
    if environ.get(ONCE_ENV) == "1" or is_delegated(environ) or not is_identified_process_loop_session(session_id, environ):
        return None
    key = _claim_key(environ)
    request = _read_claim(key, environ).get(_HANDOFF_KEY) if key is not None else None
    if isinstance(request, dict) and request.get("session_id") == session_id and isinstance(path := request.get("path"), str):
        return pathlib.Path(path)
    return None


def reserve_rotation(session_id: str, path: pathlib.Path, environ: Mapping[str, str]) -> None:
    key = _claim_key(environ)
    handoff = {"session_id": session_id, "path": str(path)}
    if key is None or not _update_claim(key, lambda state: {**state, _HANDOFF_KEY: handoff}, environ):
        raise OSError("統括の交代予約を保存できません")


def claim_process_loop_session(session_id: str, environ: Mapping[str, str]) -> None:
    """会話IDを渡さずに起動した統括で、最初のSessionStartの会話IDを統括の会話IDとして確保する。

    統括のSessionStartは入れ子のCLIの起動より先に発火するため、後から始まった会話のSessionStartは確保済みの値を変えない。
    委譲先の会話は確保しない。確保が先に済むよう、各ホストのSessionStart処理の失敗しうる処理より前で呼ぶ。
    """
    if environ.get(_SESSION_ENV) != "1" or environ.get(_SESSION_ID_ENV) is not None or not _TOKEN.match(session_id):
        return
    if is_delegated(environ):
        return
    if (key := _claim_key(environ)) is None:
        return

    def claim(state: dict) -> dict | None:
        if state.get(_CLAIMED_KEY):
            return None
        previous = state.get(_PREDECESSOR_KEY)
        if isinstance(previous, str) and _TOKEN.fullmatch(previous) and previous != session_id:
            _record_predecessor(session_id, previous, environ)
        return {**state, _CLAIMED_KEY: session_id}

    _update_claim(key, claim, environ)


if __name__ == "__main__":
    print(identified_process_loop_session_id(os.environ) or "")
