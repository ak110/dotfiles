"""端末の設定ファイルに残る共通の値（リポジトリ登録の共通属性と共有キー）を、共有設定へ自動で移す。  pyfltr: allow-comment

共有にない値は共有へ加え、共有に同じ対象があり値が違うときは、他の端末が既に使っている共有の値を残す。
移した後の端末側には、リポジトリ登録の`path`・`process_loop`と端末ごとのキーだけを残す。
共有へ書けないときは端末側の値を消さずに次の実行へ持ち越す。読む処理は共有の値を優先する合成で続ける。
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import time
from typing import Any

from agent_toolkit._atk import config_repositories, config_settings, outcome
from agent_toolkit._common import env_values, state_paths
from agent_toolkit._common import next_action as _next_action
from agent_toolkit._common.atomic_file import atomic_write
lazy from agent_toolkit._atk import config_repository_readers, config_shared_migration

# 失敗の原因は数分で解消しないことが多く、実行ごとの同期で遅くしないよう間隔を置く。  pyfltr: allow-comment
_RETRY_SECONDS = 600
_NOTICE_SECONDS = 14 * 24 * 3600


@dataclasses.dataclass
class _Plan:
    repositories: config_repositories.Repositories = dataclasses.field(default_factory=dict)
    overrides: config_repositories.Repositories = dataclasses.field(default_factory=dict)
    removed: config_repositories.Repositories = dataclasses.field(default_factory=dict)
    keys: dict[str, str] = dataclasses.field(default_factory=dict)
    unmovable: dict[str, str] = dataclasses.field(default_factory=dict)

    def empty(self) -> bool:
        return not (self.repositories or self.overrides or self.removed or self.keys)


def _state_path() -> pathlib.Path:
    return state_paths.state_dir() / "config-shared-migration.json"


def _read_state() -> dict[str, Any]:
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
    except FileNotFoundError, ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(data: dict[str, Any]) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def notices() -> list[dict[str, str]]:
    """移行で採用しなかった値の記録を返す。設定画面が該当する登録・キーに表示する。  pyfltr: allow-comment"""
    now = time.time()
    return [
        notice
        for notice in _read_state().get("notices", [])
        if isinstance(notice, dict) and now - float(notice.get("at", 0)) < _NOTICE_SECONDS
    ]


def _plan(local: dict[str, Any], shared: dict[str, str]) -> _Plan:
    plan = _Plan()
    shared_repositories = config_repositories.parse_shared(shared.get("repositories", "{}"))
    raw = local.get("repositories", "{}")
    entries = config_repositories.local_entries(raw) if isinstance(raw, str) else {}
    for key, value in entries.items():
        try:
            repo_id, item = config_repositories.parse_local_entry(key, value)
        except (ValueError, OSError) as error:
            plan.unmovable[key] = str(error)
            continue
        if not config_repositories.is_shared_id(repo_id):
            continue
        if not config_repositories.is_link(item):
            plan.repositories[key] = item
        elif repo_id not in shared_repositories:
            plan.removed[key] = item
        elif item.get("overrides"):
            plan.overrides[key] = item
    for key in config_settings.SHARED_SETTING_KEYS:
        if isinstance(value := local.get(key), str):
            plan.keys[key] = value
    return plan


def _merge_into_shared(plan: _Plan, shared: dict[str, str], discarded: list[dict[str, str]]) -> dict[str, str]:
    repositories = config_repositories.parse_shared(shared.get("repositories", "{}"))
    added = False
    for key, item in plan.repositories.items():
        repo_id, _ = config_repositories.identifier(key)
        attributes = config_repositories.shared_attributes(item)
        if repo_id not in repositories:
            repositories[repo_id] = attributes
            added = True
            continue
        _record_discarded(discarded, repo_id, repositories[repo_id], attributes)
    for key, item in plan.overrides.items():
        repo_id, _ = config_repositories.identifier(key)
        if repo_id in repositories:
            _record_discarded(discarded, repo_id, repositories[repo_id], item["overrides"])
    for key, item in plan.removed.items():
        discarded.append(
            {
                "kind": "removed",
                "target": key,
                "detail": "共有設定で削除済みの登録だったため、この端末の記録"
                + (f"（path: {item['path']}）" if item.get("path") else "")
                + "を消した",
            }
        )
    values = dict(shared)
    for key, value in plan.keys.items():
        if key not in values:
            values[key] = value
        elif values[key] != value:
            discarded.append(
                {"kind": "key", "target": key, "detail": f"この端末の値 {value} を使わず、共有の値 {values[key]} を残した"}
            )
    if added:
        values["repositories"] = json.dumps(repositories, ensure_ascii=False, sort_keys=True)
    return values


def _record_discarded(
    discarded: list[dict[str, str]],
    repo_id: str,
    kept: config_repositories.RepositoryEntry,
    local: config_repositories.RepositoryEntry,
) -> None:
    for unit in config_repositories.SHARED_UNITS:
        theirs = {key: kept.get(key) for key in unit if key in kept}
        ours = {key: local.get(key) for key in unit if key in local}
        if ours and ours != theirs:
            discarded.append(
                {
                    "kind": "repository",
                    "target": repo_id,
                    "detail": f"{'・'.join(unit)}: この端末の値 {json.dumps(ours, ensure_ascii=False)} を使わず、"
                    f"共有の値 {json.dumps(theirs, ensure_ascii=False)} を残した",
                }
            )


def _clean_local(plan: _Plan, snapshot: dict[str, Any]) -> None:
    path = config_settings.config_file_path()
    with config_settings.local_config_lock(path):
        latest = config_settings.load_config_strict()
        changed = dict(latest)
        for key, value in plan.keys.items():
            if latest.get(key) == value:
                changed.pop(key)
        raw = latest.get("repositories", "{}")
        if isinstance(raw, str):
            entries = config_repositories.local_entries(raw)
            before = config_repositories.local_entries(snapshot.get("repositories", "{}"))
            for key in (*plan.repositories, *plan.overrides, *plan.removed):
                if entries.get(key) != before.get(key):
                    continue
                item = plan.removed.get(key)
                if item is not None:
                    entries.pop(key)
                    continue
                item = plan.repositories.get(key) or plan.overrides[key]
                repo_id, _ = config_repositories.identifier(key)
                entries.pop(key)
                entries[repo_id] = config_repositories.host_attributes(item)
            changed["repositories"] = json.dumps(entries, ensure_ascii=False)
            if entries == {} and "repositories" not in latest:
                changed.pop("repositories")
        if changed != latest:
            config_settings.write_config_locked(path, changed)


def _migrate_gemini_key() -> None:
    path = config_settings.config_file_path()
    with config_settings.local_config_lock(path):
        local = config_settings.load_config_strict()
        old = local.pop("gemini_api_key", None)
        if not isinstance(old, str):
            return
        if old and not local.get("gemini_credits_api_key"):
            local["gemini_credits_api_key"] = env_values.reveal(old)
        config_settings.write_config_locked(path, local)


def migrate(*, suppress_repeats: bool = False) -> None:
    """端末側の共通の値を共有設定へ移す。移せないときは理由を示して次の実行へ持ち越し、例外を送出しない。  pyfltr: allow-comment

    `suppress_repeats`は常駐する入口（process-loop、`atk serve`）が指定し、前回と同じ失敗の理由を繰り返し表示しない。
    """
    try:
        local = config_settings.load_config_strict()
        if "gemini_api_key" in local:
            _migrate_gemini_key()
        shared_path = config_settings.shared_storage_path()
        if shared_path is None:
            return
        plan = _plan(local, config_settings.load_shared_settings(shared_path))
    except OSError, ValueError:
        return
    state: dict[str, Any] = _read_state()
    reported = state.get("unmovable", {})
    for key, reason in plan.unmovable.items():
        if reported.get(key) != reason:
            outcome.report_warning(
                f"端末の設定のリポジトリ登録{key}を共有設定へ移せない: {reason}",
                next_action=f"`atk config repos remove {key}`で消してから、originのURLで登録し直す",
            )
    if plan.unmovable != reported:
        state = {**state, "unmovable": plan.unmovable}
        _write_state(state)
    if plan.empty():
        return
    if time.time() - float(state.get("failed_at", 0)) < _RETRY_SECONDS:
        return
    discarded: list[dict[str, str]] = []
    try:
        if plan.repositories or plan.overrides or plan.removed:
            # 端末側の登録を分離形式へ書き換えるため、旧版の管理サービスが読まない状態を確かめる。  pyfltr: allow-comment
            config_repository_readers.require_compatible_readers("移行")
        config_shared_migration.update_shared_settings(shared_path, lambda shared: _merge_into_shared(plan, shared, discarded))
        _clean_local(plan, local)
    except (_next_action.ActionableError, ValueError, OSError) as error:
        reason = str(error)
        if not (suppress_repeats and state.get("failure") == reason):
            outcome.report_warning(
                f"端末の設定に残る共通の値を共有設定へ移せなかった: {reason}",
                next_action=f"端末の値で動作を続け、{_RETRY_SECONDS // 60}分後以降のatkの実行で再び移す",
            )
        _write_state({**state, "failure": reason, "failed_at": time.time()})
        return
    now = time.time()
    recorded = [*notices(), *({**notice, "at": now} for notice in discarded)]
    _write_state({"notices": recorded, "unmovable": plan.unmovable})
    for notice in discarded:
        outcome.report_warning(
            f"端末の設定を共有設定へ移した。{notice['target']}: {notice['detail']}",
            next_action=_notice_action(notice),
        )


def _notice_action(notice: dict[str, str]) -> str:
    target = notice["target"]
    if notice["kind"] == "key":
        return f"この端末の値を使う場合は、`atk config set {target} <値>`か設定画面で設定し直す（全端末の共有の値が変わる）"
    if notice["kind"] == "removed":
        return f"この登録を再び使う場合は、`atk config repos add {target} --edit <allow|awi|deny>`で登録し直す"
    return (
        f"この端末の値を使う場合は、`atk config repos set {target}`へ変える属性（`--edit`など）を付けるか、"
        "設定画面で設定し直す（全端末の共有の値が変わる）。この記録は14日間`atk config repos list`でも確かめられる"
    )
