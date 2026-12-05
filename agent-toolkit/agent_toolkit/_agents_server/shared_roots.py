"""共有状態のルートsessionと書込主体の識別、および現行のsession識別子とホストsessionからルートへの索引（alias）。

Claude backendの委譲先は所有sessionと自身のClaude Code sessionを持つ。
この対応はClaude Code 2.1.261およびclaude-agent-sdk 0.2系で確認した。
Codex backendの委譲先自身のシェルは、所有sessionと自身のCodex threadを持つ。
2026年9月7日にCodex CLI 0.153.4の`start_shell`で起動したシェルに
`CODEX_THREAD_ID`が存在することを確認した。

Codex CLIが直接起動するMCPサーバープロセスへは、Codex App Server自身の環境が
継承されない。Codex CLI 0.153.4で2026年9月9日に確認した。`thread/start`の
`config.mcp_servers.agents_server`へ完全な定義を渡す場合だけ、`env`の識別子が
そのプロセスへ届く。ホスト、CLIまたはSDKを更新した時点では、同じ起動形で
MCPサーバーの環境変数と起動通知を確認する。
"""

from __future__ import annotations

import dataclasses
import json
import logging
import pathlib
import stat
import uuid
from collections.abc import Mapping

from agent_toolkit._agents_server.shared_layout import (
    aliases_directory,
    hosts_directory,
    list_root_session_ids,
    list_status_files,
    status_directory,
    valid_session_id,
)
from agent_toolkit._common import delegated_session as _delegated_session
from agent_toolkit._common import registry_forwarding
from agent_toolkit._common.atomic_file import atomic_write
from agent_toolkit._common.next_action import ActionableError, recover_from_failure
lazy from agent_toolkit._agents_server.retained_results import read_retained_result
lazy from agent_toolkit._common import status_reader


@dataclasses.dataclass(frozen=True)
class StatusFileIdentity:
    root_session_id: str
    file_name: str
    host_session_id: str | None


@dataclasses.dataclass(frozen=True)
class ConversationRootResolution:
    current_session_id: str
    root_session_id: str
    alias_present: bool
    alias_valid: bool
    mapping_confirmed: bool


def resolve_root_session_id(environment: Mapping[str, str]) -> str | None:
    owner = _delegated_session.owner_session_id(environment) or environment.get("CLAUDE_CODE_SESSION_ID")
    return owner if owner is not None and valid_session_id(owner) else None


def resolve_status_file_identity(environment: Mapping[str, str]) -> StatusFileIdentity | None:
    owner = resolve_root_session_id(environment)
    if owner is None:
        return None

    host_session_id = (
        (environment.get("CLAUDE_CODE_SESSION_ID") if environment.get(_delegated_session.DELEGATED_SESSION_ENV) else None)
        or environment.get("CODEX_THREAD_ID")
        or environment.get("ANTIGRAVITY_CONVERSATION_ID")
        or environment.get("AGENT_TOOLKIT_STATUS_HOST_SESSION")
        or None
    )
    if host_session_id is not None and not valid_session_id(host_session_id):
        return None
    if host_session_id is None and _delegated_session.owner_session_id(environment) is not None:
        return None

    file_name = "root.json" if host_session_id is None else f"{host_session_id}.json"
    return StatusFileIdentity(owner, file_name, host_session_id)


PROCESS_ROOT_PREFIX = "mcp-"
"""環境から所有会話を解決できないMCPプロセス専用のルート識別子の接頭辞。"""


def create_process_root_identity() -> StatusFileIdentity:
    return StatusFileIdentity(f"{PROCESS_ROOT_PREFIX}{uuid.uuid4().hex}", "root.json", None)


def find_root_session_id_for_session(session_id: str, state_root: pathlib.Path | None = None) -> str | None:
    if not valid_session_id(session_id):
        return None
    matches: list[str] = []
    for root_session_id in list_root_session_ids(state_root):
        if read_retained_result(root_session_id, session_id, state_root) is not None:
            matches.append(root_session_id)
            continue
        for path in list_status_files(root_session_id, state_root):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except OSError, UnicodeError, json.JSONDecodeError:
                continue
            sessions = payload.get("sessions") if isinstance(payload, dict) else None
            if isinstance(sessions, list) and any(
                isinstance(session, dict) and session.get("session_id") == session_id for session in sessions
            ):
                matches.append(root_session_id)
                break
    unique = set(matches)
    return matches[0] if len(unique) == 1 else None


def resolve_conversation_root(
    environment: Mapping[str, str],
    state_root: pathlib.Path | None = None,
) -> ConversationRootResolution | None:
    """現行会話のルートsession識別子と対応の確認状態を返す。

    索引のキーは、委譲先なら所有session、最上位なら実行中の会話の識別子とする。
    ownerを持たないCodex最上位の会話では`CODEX_THREAD_ID`をキーにし、PostToolUseが保存した索引から
    MCPのプロセス専用ルートへ到達する。
    """
    current_session_id = (
        _delegated_session.owner_session_id(environment)
        or _delegated_session.current_conversation_session_id(environment)
        or _process_loop_session_id(environment)
    )
    return _resolve_conversation_root(current_session_id, state_root)


def _resolve_conversation_root(
    current_session_id: str | None, state_root: pathlib.Path | None, *, require_alias: bool = False
) -> ConversationRootResolution | None:
    if current_session_id is None or not valid_session_id(current_session_id):
        return None
    alias_path = aliases_directory(state_root) / f"{current_session_id}.json"
    alias_present = alias_path.is_file()
    try:
        payload = json.loads(alias_path.read_text(encoding="utf-8"))
    except FileNotFoundError, OSError, UnicodeError, json.JSONDecodeError:
        direct = not require_alias and status_directory(current_session_id, state_root).is_dir()
        return ConversationRootResolution(
            current_session_id=current_session_id,
            root_session_id=current_session_id,
            alias_present=alias_present,
            alias_valid=False,
            mapping_confirmed=direct,
        )
    root_session_id = payload.get("root_session_id") if isinstance(payload, dict) else None
    if (
        isinstance(payload, dict)
        and payload.get("version") == 1
        and isinstance(root_session_id, str)
        and valid_session_id(root_session_id)
    ):
        alias_valid = True
        mapping_confirmed = status_directory(root_session_id, state_root).is_dir()
        if mapping_confirmed:
            resolved_root_session_id = root_session_id
        else:
            mapping_confirmed = not require_alias and status_directory(current_session_id, state_root).is_dir()
            resolved_root_session_id = current_session_id
    else:
        alias_valid = False
        mapping_confirmed = not require_alias and status_directory(current_session_id, state_root).is_dir()
        resolved_root_session_id = current_session_id
    return ConversationRootResolution(
        current_session_id=current_session_id,
        root_session_id=resolved_root_session_id,
        alias_present=True,
        alias_valid=alias_valid,
        mapping_confirmed=mapping_confirmed,
    )


def persisted_wait_identity(session_id: str, state_root: pathlib.Path | None) -> StatusFileIdentity | None:
    """会話の環境を持たない側（移譲）が、待機側と同じ索引から会話の待機の経路を復元する。  pyfltr: allow-comment

    経路はルート索引を一度だけ読んだ結果から決める。索引が無い時だけ会話自身の状態ディレクトリへ倒し、
    索引も状態ディレクトリも無い会話は待機していないため、自身の`root.json`を返す。
    索引が別のルートを指すのに書込主体を確定できなければNoneを返す。
    索引や状態ディレクトリを権限・I/Oの失敗で確かめられない時は`OSError`、索引が壊れている時は`ValueError`を送出する。
    """
    if not valid_session_id(session_id):
        return None
    alias_root = _read_alias_root(session_id, state_root)
    if alias_root is not None and _directory_exists(status_directory(alias_root, state_root)):
        root = alias_root
    elif _directory_exists(status_directory(session_id, state_root)):
        root = session_id
    elif alias_root is None:
        return StatusFileIdentity(session_id, "root.json", None)
    else:
        return None
    writer = _confirmed_host_writer(root, session_id, state_root)
    if writer is not None:
        return writer
    return StatusFileIdentity(root, "root.json", None) if root == session_id else None


def _read_alias_root(session_id: str, state_root: pathlib.Path | None) -> str | None:
    path = aliases_directory(state_root) / f"{session_id}.json"
    try:
        payload = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError(f"ルート索引が壊れています: {path}: {error}") from error
    root = payload.get("root_session_id") if isinstance(payload, dict) and payload.get("version") == 1 else None
    if not isinstance(root, str) or not valid_session_id(root):
        raise ValueError(f"ルート索引の形式が不正です: {path}")
    return root


def _directory_exists(path: pathlib.Path) -> bool:
    try:
        return stat.S_ISDIR(path.stat().st_mode)
    except FileNotFoundError:
        return False


def _process_loop_session_id(environment: Mapping[str, str]) -> str | None:
    if environment.get("AGENT_TOOLKIT_PROCESS_LOOP_SESSION") != "1":
        return None
    return environment.get("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID")


def resolve_conversation_root_session_id(environment: Mapping[str, str], state_root: pathlib.Path | None = None) -> str | None:
    resolution = resolve_conversation_root(environment, state_root)
    return None if resolution is None else resolution.root_session_id


def unconfirmed_root_recovery(resolution: ConversationRootResolution, command: str) -> tuple[str, str]:
    if not resolution.alias_present:
        reason = "aliasが存在しません"
    elif not resolution.alias_valid:
        reason = "aliasの書式が不正です"
    else:
        reason = "aliasの参照先を確認できません"
    return (
        f"agents_serverのルートsession対応を確認できません。CLIが解決したroot={resolution.root_session_id}、{reason}。",
        f"MCPの`list`を1回呼び出してから`{command}`を再実行する",
    )


def write_root_alias(
    current_session_id: str,
    root_session_id: str,
    state_root: pathlib.Path | None = None,
) -> None:
    """現行session識別子のルート索引を書く。参照先を失った索引は期限の掃引（`shared_sweep`）が回収する。"""
    forwarded, _ = registry_forwarding.forward(
        "write_root_alias",
        {
            "current_session_id": current_session_id,
            "root_session_id": root_session_id,
            "state_root": state_root,
        },
    )
    if forwarded:
        return
    if not valid_session_id(current_session_id) or not valid_session_id(root_session_id):
        raise ValueError("invalid session_id")
    payload = {"version": 1, "root_session_id": root_session_id}
    atomic_write(aliases_directory(state_root) / f"{current_session_id}.json", json.dumps(payload, ensure_ascii=False) + "\n")


def resolve_status_owner_identity(
    environment: Mapping[str, str],
    state_root: pathlib.Path | None = None,
) -> StatusFileIdentity | None:
    """呼出主体を共有状態の書込主体へ解決し、対応が曖昧な場合は失敗する。"""
    identity = resolve_status_file_identity(environment)
    return None if identity is None else resolve_host_writer(identity, state_root)


def resolve_host_writer(identity: StatusFileIdentity, state_root: pathlib.Path | None) -> StatusFileIdentity:
    host = identity.host_session_id
    return identity if host is None else _confirmed_host_writer(identity.root_session_id, host, state_root) or identity


def _confirmed_host_writer(root: str, host: str, state_root: pathlib.Path | None) -> StatusFileIdentity | None:
    try:
        paths = tuple(hosts_directory(root, state_root).iterdir())
    except FileNotFoundError:
        paths = ()
    except OSError as error:
        raise ActionableError(
            f"書込主体索引を読めません: {error}",
            next_action=recover_from_failure(
                component="共有ルート索引",
                evidence="診断と索引ディレクトリ",
                first_step="索引ディレクトリの権限を確かめる",
                retry="許可された設定の修復後に再実行する",
            ),
        ) from error

    writers: list[str] = []
    for path in paths:
        if path.suffix != ".json" or not valid_session_id(path.stem):
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except OSError, UnicodeError, json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and payload.get("version") == 1 and payload.get("host_session_id") == host:
            writers.append(path.stem)
    current_writers: list[str] = []
    cutoff = status_reader.heartbeat_cutoff()
    for path in list_status_files(root, state_root):
        try:
            payload = status_reader.read_payload(path)
        except (OSError, UnicodeError, ValueError) as error:
            if path.stem in writers:
                raise ActionableError(
                    f"書込主体の現行状態を読めません: {path}: {error}",
                    next_action="状態ファイルの読取権限とJSONを確認し、同じ待機操作を再実行する",
                ) from error
            continue
        if payload.get("host_session_id") != host:
            continue
        if status_reader.heartbeat_is_current(payload, cutoff):
            current_writers.append(path.stem)

    if current_writers:
        writers = current_writers
    if not writers:
        return None
    if len(writers) != 1:
        raise ActionableError(
            "委譲元sessionに対応する書込主体を一意に解決できません: "
            f"host_session_id={host}, writers={','.join(sorted(writers))}",
            next_action=(
                recover_from_failure(
                    component="索引の書込主体",
                    evidence="診断に示されたsession IDと候補",
                    first_step="同じsessionで`atk agents list`を実行して書込主体を確かめる",
                    retry="書込主体を一意に解決できるまで書き込まない",
                )
            ),
        )
    writer_session_id = writers[0]
    return StatusFileIdentity(root, f"{writer_session_id}.json", writer_session_id)


def _codex_wait_identity(environment: Mapping[str, str], state_root: pathlib.Path | None) -> StatusFileIdentity | None:
    thread = environment.get("CODEX_THREAD_ID")
    owner = _delegated_session.owner_session_id(environment)
    if not thread or not owner or thread != _delegated_session.current_conversation_session_id(environment):
        return None
    resolution = _resolve_conversation_root(thread, state_root, require_alias=True)
    if resolution is None or not resolution.mapping_confirmed:
        return None
    root = resolution.root_session_id
    writer = _confirmed_host_writer(root, thread, state_root)
    if writer is not None:
        return writer
    if root == thread:
        return StatusFileIdentity(root, "root.json", None)
    return None


_EXPLICIT_ROOT_NEXT_ACTION = (
    "MCPの`list`が返す`root_session_id`を`--root-session-id`へ渡すか、`--root-session-id`を外して再実行する"
)


def _process_loop_claude_wait_identity(
    environment: Mapping[str, str],
    state_root: pathlib.Path | None,
) -> StatusFileIdentity | None:
    if environment.get("AGENT_TOOLKIT_PROCESS_LOOP_SESSION") != "1" or _delegated_session.is_delegated(environment):
        return None
    current = environment.get("CLAUDE_CODE_SESSION_ID")
    if not current and (
        _delegated_session.current_conversation_session_id(environment) or environment.get("CLAUDECODE") != "1"
    ):
        return None
    if not current or not valid_session_id(current):
        raise ActionableError(
            "巡回の通常待機で現在のClaude Code会話IDを確認できません。巡回IDだけでは待機先を確定できません。",
            next_action="現在のClaude Code会話のシェルから再実行し、会話IDが届かない場合はホストの起動経路を確認する",
        )
    resolution = _resolve_conversation_root(current, state_root)
    if resolution is not None and resolution.mapping_confirmed and resolution.root_session_id != current:
        if (writer := _confirmed_host_writer(resolution.root_session_id, current, state_root)) is not None:
            return writer
        if not status_directory(current, state_root).is_dir():
            raise ActionableError(
                "巡回の通常待機で現在のClaude Code会話に対応する書込主体を確認できません。",
                next_action="現在のClaude Code会話でMCPの`list`を呼び出し、書込先が確認できてから同じ会話で再実行する",
            )
    return StatusFileIdentity(current, "root.json", None)


def resolve_wait_identity(
    environment: Mapping[str, str],
    explicit_root_session_id: str | None,
    state_root: pathlib.Path | None = None,
) -> StatusFileIdentity | None:
    """待機に使うルートと書込主体を、明示入力を含む単一の契約で解決する。

    ownerを持たないCodex最上位の会話は書込主体を環境から解決できない。この会話のMCPはプロセス専用ルートの
    `root.json`へ書くため、索引が確認済みのルートを指す場合だけ、そのルートの`root.json`を読む。
    """
    direct = _codex_wait_identity(environment, state_root) or _process_loop_claude_wait_identity(environment, state_root)
    inferred = None if direct is not None else resolve_conversation_root(environment, state_root)
    identity = direct if direct is not None else resolve_status_owner_identity(environment, state_root)
    if explicit_root_session_id is None:
        if (
            identity is None
            and _delegated_session.owner_session_id(environment) is None
            and inferred is not None
            and (inferred.alias_valid or inferred.current_session_id == _process_loop_session_id(environment))
            and inferred.mapping_confirmed
        ):
            return StatusFileIdentity(inferred.root_session_id, "root.json", None)
        if identity is None or inferred is None or identity.root_session_id == inferred.root_session_id:
            return identity
        return StatusFileIdentity(inferred.root_session_id, identity.file_name, identity.host_session_id)
    if not valid_session_id(explicit_root_session_id):
        raise ActionableError(
            f"root_session_idの形式が不正です: {explicit_root_session_id}", next_action=_EXPLICIT_ROOT_NEXT_ACTION
        )
    if not status_directory(explicit_root_session_id, state_root).is_dir():
        raise ActionableError(
            f"指定したroot_session_idの状態ディレクトリが存在しません: {explicit_root_session_id}",
            next_action=_EXPLICIT_ROOT_NEXT_ACTION,
        )

    confirmed_root = None
    if direct is not None:
        confirmed_root = direct.root_session_id
    elif inferred is not None and inferred.mapping_confirmed:
        confirmed_root = inferred.root_session_id
    if confirmed_root is not None and confirmed_root != explicit_root_session_id:
        raise ActionableError(
            "確認済みのルートsessionと指定したroot_session_idが一致しません: "
            f"conversation={confirmed_root}, explicit={explicit_root_session_id}",
            next_action="`--root-session-id`を外して再実行する",
        )
    if identity is not None:
        return StatusFileIdentity(explicit_root_session_id, identity.file_name, identity.host_session_id)
    if _delegated_session.owner_session_id(environment) is not None:
        return None
    return StatusFileIdentity(explicit_root_session_id, "root.json", None)


def write_host_alias(
    root_session_id: str,
    writer_session_id: str,
    host_session_id: str,
    state_root: pathlib.Path | None = None,
) -> None:
    forwarded, _ = registry_forwarding.forward(
        "write_host_alias",
        {
            "root_session_id": root_session_id,
            "writer_session_id": writer_session_id,
            "host_session_id": host_session_id,
            "state_root": state_root,
        },
    )
    if forwarded:
        return
    if not all(valid_session_id(value) for value in (root_session_id, writer_session_id, host_session_id)):
        raise ValueError("invalid session_id")
    payload = {"version": 1, "host_session_id": host_session_id}
    atomic_write(
        hosts_directory(root_session_id, state_root) / f"{writer_session_id}.json",
        json.dumps(payload, ensure_ascii=False) + "\n",
    )


_LOG = logging.getLogger("agent-toolkit.agents-server.status-file")
