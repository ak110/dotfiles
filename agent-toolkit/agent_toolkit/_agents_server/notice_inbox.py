from __future__ import annotations

import dataclasses
import json
import logging
import pathlib
from collections import defaultdict

from agent_toolkit._agents_server import delegation_ownership, shared_layout
from agent_toolkit._agents_server.result_projection import public_notice
from agent_toolkit._agents_server.shared_layout import notices_directory
from agent_toolkit._common import session_launchers, session_registry, status_reader


def recipient_matches(
    root_session_id: str,
    session_id: str,
    recipient_session_id: str | None,
    owner_status_file: str | None,
    state_root: pathlib.Path | None = None,
    *,
    observed_writer: dict | None = None,
) -> bool | None:
    if (transfer := delegation_ownership.lookup(session_id, state_root)) is not None:
        return (
            transfer.owner == recipient_session_id
            and root_session_id == transfer.source_root
            and owner_status_file == transfer.source_writer
        )
    sessions = (
        status_reader.load_root(root_session_id, state_root, reconcile_registry=False).sessions
        if observed_writer is None
        else observed_writer
    )
    owner = sessions.get(session_id, {}).get("owner_status_file")
    if owner is not None:
        return owner == owner_status_file
    launcher = session_launchers.read_launcher(session_registry.registry_directory(state_root) / f"{session_id}.json")
    return None if launcher is None else launcher == recipient_session_id


def pending_names(
    root: str,
    writer: str,
    recipient: str,
    state_root: pathlib.Path | None = None,
    *,
    only: set[str] | None = None,
) -> dict[str, tuple[set[str], str | None]]:
    directory = notices_directory(root, state_root)
    grouped: dict[str, set[str]] = defaultdict(set)
    for file in directory.glob("*.*.json"):
        sender, marker, sequence = file.name.removesuffix(".json").partition(".")
        if not marker or not sequence or not shared_layout.valid_session_id(sender):
            continue
        if only is not None and sender not in only:
            continue
        grouped[sender].add(file.name)
    if not grouped:
        return {}
    sessions = status_reader.load_root(root, state_root, reconcile_registry=False).sessions
    result = {}
    for sender, names in grouped.items():
        if recipient_matches(root, sender, recipient, writer, state_root, observed_writer=sessions) is True:
            label = sessions.get(sender, {}).get("label")
            result[sender] = names, label if isinstance(label, str) else None
    return result


@dataclasses.dataclass(frozen=True)
class PendingNotice:
    path: pathlib.Path
    sent_at: str
    body: str
    damaged: bool = False


def _read_notice(path: pathlib.Path, session_id: str, source: pathlib.Path) -> PendingNotice | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except OSError as exc:
        if path.name.startswith(f"{session_id}."):
            _LOG.warning(
                "上り通知を読めないため原本を保持した: %s: %s。読取権限を確認し、必要なら送信元に再送を依頼する",
                path,
                exc,
            )
        return None
    except (UnicodeError, json.JSONDecodeError) as exc:
        reason = str(exc)
    else:
        if (
            isinstance(payload, dict)
            and payload.get("version") == 1
            and payload.get("session_id") == session_id
            and isinstance(payload.get("sent_at"), str)
            and isinstance(payload.get("body"), str)
        ):
            return PendingNotice(path, payload["sent_at"], payload["body"])
        reason = "必須項目が不正です"
    if path.name.startswith(f"{session_id}."):
        return PendingNotice(path, "", f"{source / path.name}: {reason}", damaged=True)
    return None


def _taken_notice(notice: PendingNotice, *, action: str, retain_identity: bool = False) -> dict[str, str]:
    body = notice.body
    if notice.damaged:
        body = f"破損した上り通知を{action}しました: {body}。必要なら送信元に再送を依頼してください。"
    payload = {"body": body}
    if retain_identity and not notice.damaged:
        payload["notice_id"] = notice.path.stem.partition(".")[2]
    return public_notice(payload, include_identity=retain_identity)


def read_notices(
    root_session_id: str,
    session_id: str,
    state_root: pathlib.Path | None = None,
    *,
    recipient_session_id: str | None,
    owner_status_file: str | None,
    stash_directory: pathlib.Path | None = None,
) -> list[PendingNotice]:
    directory = notices_directory(root_session_id, state_root)
    paths = {path.name: path for path in directory.glob("*.json") if path.is_file()}
    if stash_directory is not None:
        paths.update(
            (path.name, path)
            for path in stash_directory.glob("*.json")
            if path.name.startswith(f"{session_id}.") and path.is_file()
        )
    if (
        not paths
        or recipient_matches(root_session_id, session_id, recipient_session_id, owner_status_file, state_root) is not True
    ):
        return []
    notices = [notice for path in paths.values() if (notice := _read_notice(path, session_id, directory)) is not None]
    return sorted(notices, key=lambda notice: (notice.sent_at, notice.path.name))


def consume_notices(pending: list[PendingNotice]) -> list[dict[str, str]]:
    taken = []
    for notice in pending:
        try:
            notice.path.unlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            _LOG.warning(
                "上り通知を削除できないため原本を保持した: %s: %s。権限を確認し、必要なら送信元に再送を依頼する",
                notice.path,
                exc,
            )
            continue
        taken.append(_taken_notice(notice, action="削除"))
    return taken


def take_notices(
    root_session_id: str,
    session_id: str,
    state_root: pathlib.Path | None = None,
    *,
    recipient_session_id: str | None,
    owner_status_file: str | None,
    stash_directory: pathlib.Path | None = None,
) -> list[dict[str, str]]:
    """CLIの同じ待機runでは退避済みの通知も再読する。"""
    pending = read_notices(
        root_session_id,
        session_id,
        state_root,
        recipient_session_id=recipient_session_id,
        owner_status_file=owner_status_file,
        stash_directory=stash_directory,
    )
    if stash_directory is None:
        return consume_notices(pending)
    taken = []
    for notice in pending:
        try:
            if notice.path.parent == stash_directory:
                # 旧CLIが退避済みで、削除前に停止した原本。
                (notices_directory(root_session_id, state_root) / notice.path.name).unlink(missing_ok=True)
            else:
                stash_directory.mkdir(parents=True, exist_ok=True)
                notice.path.replace(stash_directory / notice.path.name)
        except FileNotFoundError:
            continue
        except OSError as exc:
            _LOG.warning(
                "上り通知をこの待機で配送できなかった: %s: %s。権限を確認し、必要なら送信元に再送を依頼する",
                notice.path,
                exc,
            )
            continue
        taken.append(_taken_notice(notice, action="退避", retain_identity=True))
    return taken


_LOG = logging.getLogger("agent-toolkit.agents-server.status-file")
