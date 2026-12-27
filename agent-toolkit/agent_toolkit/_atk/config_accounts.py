from __future__ import annotations

import json
from collections.abc import Callable
from typing import cast

from agent_toolkit._atk import config_settings as _config_settings
from agent_toolkit._atk import config_shared_migration
from agent_toolkit._atk.config_resolution import current_account, legacy_account_settings
from agent_toolkit._common.rejection import Check


def account_target(account: str, key: str) -> str:
    engine = _config_settings.ACCOUNT_SETTING_ENGINE.get(key)
    if engine is None:
        allowed = ", ".join(_config_settings.ACCOUNT_SETTING_ENGINE)
        raise ValueError(Check.MISTAKE.explain(f"アカウントごとに値を持てないキーである: {key}（{allowed}だけを指定できる）"))
    if account == "current":
        identifier = current_account(engine)
        if identifier is None:
            raise ValueError(
                Check.MISTAKE.explain(
                    f"このホストの{engine}のアカウントを観測していない。`atk config usage --refresh`で取得してから指定する"
                )
            )
        return identifier
    parsed = _config_settings.account_identifier(engine, account.partition(":")[2])
    if account.partition(":")[0] != engine or parsed != account:
        raise ValueError(
            Check.MISTAKE.explain(
                f"{key}は{engine}のアカウントの設定である。`--account {engine}:<識別子>`か`--account current`で指定する"
            )
        )
    return account


def update_account_setting(account: str, key: str, value: str | None) -> bool:
    """表は全アカウントの値を1つのキーに持つため、同期と排他の内側で読んだ現在の表から書き換える。
    同期前に読んだ表を書き戻すと、他の端末が先に保存した値を古い値へ戻してしまう。
    pyfltr: allow-comment(判断の理由)
    """
    if value is not None:
        _config_settings.validate_mutable_setting(key, value)

    def updated(current: str) -> str:
        table = _config_settings.parse_account_settings(current, keep_unknown=True)
        row = dict(table.get(account, {}))
        if value is None:
            row.pop(key, None)
        else:
            row[key] = value
        if row:
            table[account] = row
        else:
            table.pop(account, None)
        return _config_settings.normalize_setting("account_settings", json.dumps(table))

    return update_table(updated)


def save_payg_budgets(updates: dict[str, str]) -> tuple[dict[str, str], bool]:
    """既定値の0も行へ書く。
    行を消すと、端末ごとに残る古い週予算へ戻るためである。 pyfltr: allow-comment(判断の理由)
    """
    if not _config_settings.PAYG_BUDGET_KEYS & updates.keys():
        return updates, False
    local = _config_settings.local_setting_strings(_config_settings.load_config_strict()) | updates
    rows = {key: row for key in updates if (row := _config_settings.payg_budget_row(key, local=local)) is not None}
    changed = [update_account_setting(row, key, updates[key]) for key, row in rows.items()]
    return {key: value for key, value in updates.items() if key not in rows}, any(changed)


def update_table(updated: Callable[[str], str], *, repair: bool = False) -> bool:
    def current_table(local: dict[str, str] | None, shared: dict[str, str]) -> str:
        if not repair:
            return _config_settings.raw_mutable_setting("account_settings", local=local, shared=shared)
        if "account_settings" in shared:
            return shared["account_settings"]
        saved = local if local is not None else _config_settings.editable_local_settings(_config_settings.load_config_strict())
        return saved.get("account_settings", "{}")

    shared_path = config_shared_migration.shared_write_path()
    if shared_path is not None:
        return config_shared_migration.update_shared_settings(
            shared_path,
            lambda current: current | {"account_settings": updated(current_table(None, current))},
            read_values=lambda path: _config_settings.load_shared_settings(path, defer_accounts=repair),
        )
    local_path = _config_settings.config_file_path()
    with _config_settings.local_config_lock(local_path):
        saved = _config_settings.load_config_strict()
        local = _config_settings.editable_local_settings(saved) if repair else _config_settings.local_setting_strings(saved)
        table = updated(current_table(local, {}))
        if saved.get("account_settings") == table:
            return False
        _config_settings.write_config_locked(local_path, saved | {"account_settings": table})
    return True


def migrate_host_account_settings() -> list[str]:
    accounts = {engine: current_account(engine) for engine in _config_settings.ACCOUNT_SETTING_KEYS}
    movable = {key for key, engine in _config_settings.ACCOUNT_SETTING_ENGINE.items() if accounts[engine] is not None}
    local_path = _config_settings.config_file_path()
    local = {key: value for key, value in legacy_account_settings().items() if key in movable}
    shared_path = config_shared_migration.shared_write_path()
    shared_values = _config_settings.load_shared_settings(shared_path) if shared_path is not None else {}
    shared = {key: shared_values[key] for key in sorted(movable) if key in shared_values}
    if not local and not shared:
        return []
    moved: list[str] = []

    def merge(table: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
        moved.clear()
        table = {account: dict(row) for account, row in table.items()}
        for source in (local, shared):
            for key, value in source.items():
                engine = _config_settings.ACCOUNT_SETTING_ENGINE[key]
                current = cast(str, accounts[engine])
                targets = [current] if source is local else sorted({current} | {a for a in table if a.startswith(f"{engine}:")})
                for account in targets:
                    row = table.setdefault(account, {})
                    if key not in row:
                        row[key] = value
                        moved.append(f"{key}={value} → {account}")
        return table

    def normalized(table: dict[str, dict[str, str]]) -> str:
        return _config_settings.normalize_setting("account_settings", json.dumps(table))

    if shared_path is not None:

        def update(current: dict[str, str]) -> dict[str, str]:
            table = _config_settings.parse_account_settings(current.get("account_settings", "{}"), keep_unknown=True)
            remaining = {key: value for key, value in current.items() if key not in shared}
            return remaining | {"account_settings": normalized(merge(table))}

        config_shared_migration.update_shared_settings(shared_path, update)
    else:
        update_table(lambda current: normalized(merge(_config_settings.parse_account_settings(current, keep_unknown=True))))
    if local:
        with _config_settings.local_config_lock(local_path):
            saved = _config_settings.load_config_strict()
            _config_settings.write_config_locked(local_path, {key: value for key, value in saved.items() if key not in local})
    return moved
