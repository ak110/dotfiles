"""アカウントごとの設定（共有設定の`account_settings`の表）の行の指定・更新と、端末に残る値の移行。  pyfltr: allow-comment"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import cast

from agent_toolkit._atk import config_settings as _config_settings
from agent_toolkit._atk import config_shared_migration
from agent_toolkit._atk.config_resolution import current_account, legacy_account_settings
from agent_toolkit._common.rejection import Check


def account_target(account: str, key: str) -> str:
    """`--account`の指定を、キーのengineに合う表の行のキーへ解決する。  pyfltr: allow-comment"""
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


def update_account_setting(account: str, key: str, value: str | None) -> None:
    """共有設定の`account_settings`の表で、アカウントの行のキーを書き換える。`None`なら消す。  pyfltr: allow-comment

    表は全アカウントの値を1つのキーに持つため、同期と排他の内側で読んだ現在の表から書き換える。
    同期前に読んだ表を書き戻すと、他の端末が先に保存した値を古い値へ戻してしまう。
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

    _update_table(updated)


def _update_table(updated: Callable[[str], str]) -> None:
    """保存先の排他の内側で現在の`account_settings`を読み、`updated`で作った表を書く。  pyfltr: allow-comment

    共有設定では同期（pull）の後に読むため、他の端末が先に保存した行や値を上書きしない。
    """
    shared_path = config_shared_migration.shared_write_path()
    if shared_path is not None:
        config_shared_migration.update_shared_settings(
            shared_path,
            lambda current: (
                current
                | {"account_settings": updated(_config_settings.raw_mutable_setting("account_settings", shared=current))}
            ),
        )
        return
    local_path = _config_settings.config_file_path()
    with _config_settings.local_config_lock(local_path):
        saved = _config_settings.load_config_strict()
        local = _config_settings.local_setting_strings(saved)
        # 書く先の端末の表から作る。Git管理でないprivate-notesの表から作ると端末の行を失う。  pyfltr: allow-comment
        table = updated(_config_settings.raw_mutable_setting("account_settings", local=local, shared={}))
        _config_settings.write_config_locked(local_path, saved | {"account_settings": table})


def migrate_host_account_settings() -> list[str]:
    """ホストの保存値として残るアカウントごとの設定を、このホストで観測したアカウントの行へ移す。  pyfltr: allow-comment

    ホストの保存値は値の解決に使わないため、移さないとユーザーへ知らせずに既定値へ変わる。
    端末の値はこのホストのアカウントの行へ、共有設定の値は表にある同じengineのすべての行とこのホストのアカウントの行へ移す。
    行に同じキーの値があれば行の値を保つ。アカウントを観測していないengineの値は移さずに残す。
    移した内容を`<キー>=<値> → <行のキー>`の形で返す。
    """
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
        for key, value in [*local.items(), *shared.items()]:
            engine = _config_settings.ACCOUNT_SETTING_ENGINE[key]
            current = cast(str, accounts[engine])
            targets = [current] if key in local else sorted({current} | {a for a in table if a.startswith(f"{engine}:")})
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
        _update_table(lambda current: normalized(merge(_config_settings.parse_account_settings(current, keep_unknown=True))))
    if local:
        with _config_settings.local_config_lock(local_path):
            saved = _config_settings.load_config_strict()
            _config_settings.write_config_locked(local_path, {key: value for key, value in saved.items() if key not in local})
    return moved
