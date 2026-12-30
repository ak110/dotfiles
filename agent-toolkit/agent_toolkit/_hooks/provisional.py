import hashlib
import json
import os
import pathlib
import subprocess

from agent_toolkit._common import delegated_session, private_notes
from agent_toolkit._common.session_state import read_state
lazy from agent_toolkit._atk import managed_temp
lazy from agent_toolkit._atk.wi import provisional
lazy from agent_toolkit._common import atomic_file, plugin_roots
lazy from agent_toolkit._hooks import (
    agent_id,
    context_boundary,
    message_format,
    notice,
    notice_render,
    notice_text,
    output_budget,
    plugin_resources,
)

_FIELD = "provisional_policies"


def _digest(data: object) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _inline(removed: list[str], policies: dict[str, provisional.Policy], *, full: bool) -> str | None:
    if not delegated_session.is_delegated(os.environ):
        return None
    rows = [f"- {pathlib.PurePosixPath(key).name}: {item.rule}（解除: {item.release}）" for key, item in policies.items()]
    rows += [f"- 解除された方針: {pathlib.PurePosixPath(key).name}" for key in removed]
    body = notice_render.provisional_inline(rows="\n".join(rows), full=full)
    return body if len(body) <= output_budget.NOTICE_BODY_CHARS else None


def _told_by_supervisor(session: str, payload: dict) -> bool:
    """オーケストレーターへは起動の依頼とスーパーバイザーの伝言が全件を届ける。圧縮で失われた時だけ、ここから届け直す。
    pyfltr: allow-comment(判断の理由)
    """
    return (
        payload.get("source") != "compact"
        and agent_id.resolve_hook_agent_id(payload) == agent_id.MAIN_AGENT_ID
        and delegated_session.is_delegated(os.environ)
        and context_boundary.is_orchestrator(session, payload, os.environ)
    )


def changes(session: str, actor: str, payload: dict, hook: str, *, start: bool = False) -> str:
    """被験は渡したバージョンの文書だけで判断させるため、先行適用を配らない（改訂前のバージョンの試行に改訂後の指示が混ざる）。
    pyfltr: allow-comment(判断の理由)
    """
    if not session or delegated_session.is_evaluation_subject(os.environ):
        return ""
    previous = read_state(session).get(_FIELD, {}).get(actor, [])
    before = json.loads(previous[0]) if previous else {}
    suspended = before.pop("suspended", False)
    if _told_by_supervisor(session, payload):
        return ""
    root = private_notes.default_private_notes()
    if not before and not suspended and not (root / ".git").exists():
        return ""
    try:
        version = plugin_roots.installed_plugin_version(plugin_resources.plugin_root(), "agent-toolkit")
        if not version:
            raise ValueError("配布版が不明")
        excluded = delegated_session.provisional_exclusions(os.environ)
        items = {
            key: policy
            for key, policy in provisional.current(root, str(payload.get("cwd") or "")).items()
            if pathlib.PurePosixPath(key).name not in excluded
        }
        after = {key: _digest((str(root), policy, version)) for key, policy in items.items()}
        if before == after and not suspended and not (start and items):
            return ""
        full = start or suspended
        removed = before.keys() - after.keys()
        selected = after.keys() if full else {k for k in after if after[k] != before.get(k)}
        inline = _inline(sorted(removed), {k: items[k] for k in sorted(selected)}, full=full)
        data = {
            "方針を保存したディレクトリ": str(root),
            "配布版": version,
            "解除": sorted(removed),
            "先行適用": {k: items[k]._asdict() for k in sorted(selected)},
        }
        if inline is not None:
            body = inline
        else:
            path = managed_temp.resolve_session_temp(session) / f"wi-policy-{_digest(data)[:16]}.json"
            atomic_file.atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2))
            body = notice_render.provisional_changes(path=str(path), full=full)
    except OSError, ValueError, RuntimeError, subprocess.SubprocessError, managed_temp.ManagedTempError:
        if suspended and not start:
            return ""
        body = notice_text.PROVISIONAL_UNAVAILABLE
        after = {**before, "suspended": True}
    text = message_format.llm_notice(body, hook)
    notice.stage_delivery(text, session, _FIELD, actor, json.dumps(after), replace=True)
    return text
