from __future__ import annotations

import logging
import pathlib
import re

from agent_toolkit._common import state_paths as _state_paths

_SESSION_ID_PATTERN = re.compile(r"^[0-9A-Za-z_-]+$")


CODEX_AUTO_RESET_DIRECTORY_NAME = "codex-auto-reset"
"""今の実装は使わないが、旧版が残した領域を会話のディレクトリと取り違えないよう予約名に残す。  pyfltr: allow-comment"""
SETTINGS_DIRECTORY_PREFIX = "settings-"
RESERVED_DIRECTORY_NAMES = frozenset({"aliases", "sessions", "compaction", "admission", CODEX_AUTO_RESET_DIRECTORY_NAME})
"""状態ディレクトリ直下でrootに属さない管理用ディレクトリの名前（索引・session登録簿・計測記録・起動待ち）。"""


def status_directory(root_session_id: str, state_root: pathlib.Path | None = None) -> pathlib.Path:
    root = _state_paths.state_dir() if state_root is None else state_root
    return root / "agents-server" / root_session_id


def session_log_path(
    root_session_id: str, session_id: str, state_root: pathlib.Path | None = None, *, engine: str = "agy"
) -> pathlib.Path:
    if not valid_session_id(root_session_id) or not valid_session_id(session_id):
        raise ValueError("invalid session identifier")
    directory = status_directory(root_session_id, state_root) / "logs"
    if engine == "opencode":
        directory /= "opencode"
    elif engine != "agy":
        raise ValueError(f"unsupported CLI log engine: {engine}")
    return directory / f"{session_id}.jsonl"


def session_log_paths(
    session_id: str, state_root: pathlib.Path | None = None, *, engine: str = "agy"
) -> tuple[pathlib.Path, ...]:
    """`session_log_path`の置き場所を全てのrootから探し、実在するものをrootの順で返す。  pyfltr: allow-comment"""
    sample = session_log_path("root", session_id, state_root, engine=engine)
    base = status_directory("root", state_root).parent
    pattern = pathlib.PurePath("*", *sample.relative_to(base).parts[1:])
    found = base.glob(str(pattern))
    return tuple(sorted(path for path in found if _is_root_name(path.relative_to(base).parts[0]) and path.is_file()))


def _is_root_name(name: str) -> bool:
    return name not in RESERVED_DIRECTORY_NAMES and not name.startswith(SETTINGS_DIRECTORY_PREFIX) and valid_session_id(name)


def list_status_files(
    root_session_id: str, state_root: pathlib.Path | None = None, *, strict: bool = False
) -> list[pathlib.Path]:
    """書込主体ごとの状態ファイルを絶対パスの安定順で返す。

    書込主体ごとに`root.json`と`<host_session_id>.json`へ分かれるため、
    読取主体は単一のファイル名を組み立てない。ファイル名の規則を定めるのは
    `resolve_status_file_identity`である。
    """
    directory = status_directory(root_session_id, state_root)
    try:
        paths = [path.absolute() for path in directory.iterdir() if path.suffix == ".json" and path.is_file()]
    except FileNotFoundError:
        return []
    except OSError:
        if strict:
            raise
        return []
    return sorted(paths)


def list_root_session_ids(state_root: pathlib.Path | None = None, *, strict: bool = False) -> list[str]:
    root = _state_paths.state_dir() if state_root is None else state_root
    base = root / "agents-server"
    try:
        identifiers = [path.name for path in base.iterdir() if path.is_dir() and _is_root_name(path.name)]
    except FileNotFoundError:
        return []
    except OSError:
        if strict:
            raise
        return []
    return sorted(identifiers)


def aliases_directory(state_root: pathlib.Path | None = None) -> pathlib.Path:
    root = _state_paths.state_dir() if state_root is None else state_root
    return root / "agents-server" / "aliases"


def valid_session_id(session_id: str) -> bool:
    return bool(session_id and _SESSION_ID_PATTERN.fullmatch(session_id))


def results_directory(root_session_id: str, state_root: pathlib.Path | None = None) -> pathlib.Path:
    return status_directory(root_session_id, state_root) / "results"


AUTO_RESUME_COLLECTOR = "auto-resume"
"""自動再開が引き取った結果の印に書く本文。委譲元が回収した結果の印は空のままにする。  pyfltr: allow-comment"""


def published_markers_directory(results: pathlib.Path, session_id: str) -> pathlib.Path:
    """結果を公開した終了ごとの印（`<turn番号>-<終了時刻のSHA-256>`）を置く、sessionごとのディレクトリを返す。

    原本を回収した後も印は残るため、印があり原本がない終了は回収済みを表す。
    """
    return results / ".published" / session_id


def wait_targets_directory(
    root_session_id: str,
    owner_status_file: str,
    state_root: pathlib.Path | None = None,
) -> pathlib.Path:
    """書込主体ごとの待機対象登録簿のディレクトリを返す。"""
    return status_directory(root_session_id, state_root) / "wait-targets" / owner_status_file


def notices_directory(root_session_id: str, state_root: pathlib.Path | None = None) -> pathlib.Path:
    return status_directory(root_session_id, state_root) / "notices"


def hosts_directory(root_session_id: str, state_root: pathlib.Path | None = None) -> pathlib.Path:
    return status_directory(root_session_id, state_root) / "hosts"


_LOG = logging.getLogger("agent-toolkit.agents-server.status-file")


def result_session_id(path: pathlib.Path) -> str | None:
    if path.suffix != ".json":
        return None
    identifier, separator, end = path.stem.partition(".")
    if valid_session_id(identifier) and (not separator or re.fullmatch(r"[0-9]+-[a-f0-9]{64}", end)):
        return identifier
    return None
