"""marketplace登録・検証・修復モジュール。

`install_claude_plugins`から呼ばれ、ローカルdotfilesリポジトリを参照する
directory型でmarketplaceを登録する。
GitHub型は`install-claude.sh`/`install-claude.ps1`のbootstrap経路が残す旧形式であり、
`chezmoi apply`経由で呼ばれた際にdirectory型へ自動マイグレーションする。
"""

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from pytools._internal import claude_common, codex_plugin_manifests, common, log_format

logger = logging.getLogger(__name__)


# marketplace 登録情報は known_marketplaces.json と settings.json.extraKnownMarketplaces の
# 2 箇所に保存されるため、両方を点検・修復する必要がある。
_KNOWN_MARKETPLACES_PATH = Path.home() / ".claude" / "plugins" / "known_marketplaces.json"


_SETTINGS_JSON_PATH = claude_common.SETTINGS_JSON_PATH


def is_directory_type_registered() -> bool:
    """現在の登録が directory 型で健全かを返す。

    ``install_claude_plugins`` がversion乖離の有無によらず毎回 `plugin install`
    を再実行するかどうかを判断するために参照する。健全なdirectory型登録があれば
    True、旧GitHub型や未登録の場合はFalse。

    判定は `_check_marketplace_from_file()` と同じロジックを使い、
    ``True`` のみをdirectory型健全とみなす。
    """
    return _check_marketplace_from_file() is True


def ensure_marketplace() -> bool:
    """対象marketplaceをdirectory型で登録する（既にdirectory型で健全なら何もしない）。

    登録済みでも旧GitHub型・別pathなどで破損している場合は自動でマイグレーションする。
    `install-claude.sh`/`.ps1`のbootstrapでGitHub型が登録された状態から
    `chezmoi apply`経由で呼ばれることを想定する。
    """
    file_check = _check_marketplace_from_file()
    if file_check is True:
        return True
    if file_check is False:
        logger.info(log_format.format_status("marketplace", "登録情報の不整合を検出。修復します"))
        dotfiles_root = common.find_dotfiles_root()
        if dotfiles_root is not None:
            local = codex_plugin_manifests.local_marketplace(dotfiles_root)
            known = _load_known_marketplace_entry()
            extra = _load_extra_known_marketplace_entry()
            previous = {"source": "directory", "path": str(dotfiles_root)}
            current = {"source": "directory", "path": str(local)}
            if local != dotfiles_root and all(
                entry is None or entry.get("source") in (previous, current) for entry in (known, extra)
            ):
                # Claude Codeは登録のremoveで導入済みpluginも解除する。  pyfltr: allow-comment
                return _rewrite_known_marketplaces_entry(local) and _rewrite_settings_extra_known_entry(local)
        return repair_marketplace()

    # file_check is None: 未登録。CLI 経路で最終確認したうえで登録する。  pyfltr: allow-comment
    result = claude_common.run_claude(["plugin", "marketplace", "list", "--json"])
    if result is not None and result.returncode == 0:
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError:
            data = None
        if _marketplace_already_registered(data):
            return True

    dotfiles_root = common.find_dotfiles_root()
    if dotfiles_root is None:
        logger.info(
            log_format.format_status(
                "marketplace",
                "dotfiles ルートが見つからず登録をスキップ。"
                "chezmoiの作業ツリーに`.claude-plugin/marketplace.json`を復元して`update-dotfiles`を再実行する",
            ),
            extra=log_format.SHOW,
        )
        return False
    dotfiles_root = codex_plugin_manifests.local_marketplace(dotfiles_root)
    add_result = claude_common.run_claude(
        ["plugin", "marketplace", "add", str(dotfiles_root), "--scope=user"],
        timeout=claude_common.PLUGIN_OPERATION_TIMEOUT,
    )
    if add_result is None or add_result.returncode != 0:
        stderr = add_result.stderr.strip() if add_result else ""
        logger.warning(
            log_format.format_status(
                "marketplace",
                f"登録に失敗したためスキップ: {stderr}。"
                f'`claude plugin marketplace add "{dotfiles_root}" '
                "--scope=user`を実行する",
            ),
            extra=log_format.SHOW,
        )
        return False
    logger.info(log_format.format_status("marketplace", f"{claude_common.MARKETPLACE_NAME} を登録しました"))
    return True


def repair_marketplace() -> bool:
    """破損したmarketplace登録を段階的に修復する。

    1. ``claude plugin marketplace remove`` で既存エントリを除去（失敗しても継続）
    2. ``claude plugin marketplace add <dotfiles絶対パス> --scope=user`` でdirectory型として再登録
    3. ``_check_marketplace_from_file`` で再検証し健全なら終了
    4. それでも解消しない場合は `known_marketplaces.json` と
       `settings.json.extraKnownMarketplaces` をdirectory型エントリで直接書き換え、
       続けて ``claude plugin marketplace update`` を呼んで整合性を確認する

    CLIのremove+addが`settings.json`側を更新しないケースや、Claude Code起動中の
    排他で書き込みが失敗するケースをJSON直接書き換えで救済する。

    Note:
        JSON直接書き換えのフォールバック経路はClaude Code CLIの既知不具合
        （``marketplace add``直後も ``settings.json.extraKnownMarketplaces`` を
         更新しない環境が存在する）への回避策であり、内部ファイル形式を前提とする。
        CLI側で該当不具合が解消したら、直接書き換え経路とその関連ヘルパー
        (``_rewrite_known_marketplaces_entry`` / ``_rewrite_settings_extra_known_entry``
         / ``_now_iso_millis`` / ``common.atomic_write_json``) は削除候補となる。
    """
    dotfiles_root = common.find_dotfiles_root()
    if dotfiles_root is None:
        logger.info(
            log_format.format_status(
                "marketplace",
                "dotfiles ルートが見つからず修復をスキップ。"
                "chezmoiの作業ツリーに`.claude-plugin/marketplace.json`を復元して`update-dotfiles`を再実行する",
            ),
            extra=log_format.SHOW,
        )
        return False

    claude_common.run_claude(["plugin", "marketplace", "remove", claude_common.MARKETPLACE_NAME])
    dotfiles_root = codex_plugin_manifests.local_marketplace(dotfiles_root)
    add_result = claude_common.run_claude(
        ["plugin", "marketplace", "add", str(dotfiles_root), "--scope=user"],
        timeout=claude_common.PLUGIN_OPERATION_TIMEOUT,
    )
    add_ok = add_result is not None and add_result.returncode == 0

    recheck = _check_marketplace_from_file()
    if recheck is True:
        logger.info(
            log_format.format_status("marketplace", f"{claude_common.MARKETPLACE_NAME} を再登録しました"),
        )
        return True
    # ファイル検査で判定不能 (両ファイル不在) でも CLI add が成功していれば登録済みとみなす
    if recheck is None and add_ok:
        logger.info(
            log_format.format_status("marketplace", f"{claude_common.MARKETPLACE_NAME} を再登録しました"),
        )
        return True

    logger.info(
        log_format.format_status(
            "marketplace",
            "CLI では修復できないため JSON を直接書き換えます。対応不要（処理は継続した）",
        ),
    )
    known_ok = _rewrite_known_marketplaces_entry(dotfiles_root)
    extra_ok = _rewrite_settings_extra_known_entry(dotfiles_root)
    if known_ok and extra_ok:
        # 書き換え後のメタデータ整合を念のため確認する (directory 型では validation のみだが、
        # 破損したエントリが残っていれば CLI 側でエラーが出るため早期検知できる)
        refresh_marketplace()
        logger.info(log_format.format_status("marketplace", "JSON 直接書き換えで修復しました"))
        return True
    logger.warning(
        log_format.format_status(
            "marketplace",
            "修復に失敗しました。"
            f"`claude plugin marketplace remove {claude_common.MARKETPLACE_NAME}`の後に`claude "
            f'plugin marketplace add "{dotfiles_root}" --scope=user`を実行する',
        ),
        extra=log_format.SHOW,
    )
    return False


def refresh_marketplace() -> bool:
    """marketplaceのメタデータを最新化する（`claude plugin marketplace update`）。

    JSON直接書き換え後に書き換え内容が反映済みかを確認するために呼ぶ。
    破損したエントリが残っていればCLI側でエラーが出るため早期検知できる。
    directory型ではキャッシュ同期には機能しない（validationのみ）ため、
    通常フローのキャッシュ同期は `install_claude_plugins._install_plugin` で行う。
    失敗してもbest-effort扱いで続行する。
    """
    result = claude_common.run_claude(
        ["plugin", "marketplace", "update", claude_common.MARKETPLACE_NAME],
        timeout=claude_common.PLUGIN_OPERATION_TIMEOUT,
    )
    if result is None or result.returncode != 0:
        logger.warning(
            log_format.format_status(
                "marketplace",
                f"{claude_common.MARKETPLACE_NAME} の refresh に失敗 "
                f"(続行): {common.format_cli_error(result)}。"
                f"手動で`claude plugin marketplace update {claude_common.MARKETPLACE_NAME}`を実行する",
            ),
            extra=log_format.SHOW,
        )
        return False
    return True


def _check_marketplace_from_file() -> bool | None:
    """`known_marketplaces.json` と `settings.json.extraKnownMarketplaces` の両方を検査する。  pyfltr: allow-comment

    Returns:
        True: 登録済みで、どちらのファイルの登録もdirectory型 + dotfiles絶対パスで健全。
        False: どちらかが破損している（旧GitHub型・別path・`source`欠落など）。
        None: Claude Codeへ未登録。CLI経路で新規登録が必要。
            `settings.json`だけに正しい登録がある時（`~/.claude/plugins`を消した時など）も、CLIは未登録として扱う。

    2ファイルを両方検査する理由:
        CLIの ``claude plugin marketplace remove``/``add`` が両ファイルを同時に
        更新しないケースがあり、片方だけに過去の登録が残留して
        ``Marketplace file not found`` エラーを引き起こす環境が確認されている。
        どちらか片方でも破損していれば修復対象とする。
    """
    known = _load_known_marketplace_entry()
    extra = _load_extra_known_marketplace_entry()
    if any(entry is not None and not _is_entry_healthy(entry) for entry in (known, extra)):
        return False
    return None if known is None else True


def _load_known_marketplace_entry() -> dict[str, object] | None:
    """known_marketplaces.json から対象 marketplace のエントリを読み込む。"""
    data = common.load_json_dict(_KNOWN_MARKETPLACES_PATH)
    if data is None:
        return None
    entry = data.get(claude_common.MARKETPLACE_NAME)
    return cast("dict[str, object]", entry) if isinstance(entry, dict) else None


def _load_extra_known_marketplace_entry() -> dict[str, object] | None:
    """settings.json.extraKnownMarketplaces から対象 marketplace のエントリを読み込む。"""
    try:
        _, data = common.read_settings(_SETTINGS_JSON_PATH)
    except (OSError, ValueError) as error:
        logger.info(
            log_format.format_status("marketplace", f"設定を読めないため登録を確かめられない: {error}"), extra=log_format.SHOW
        )
        return None
    extra = data.get("extraKnownMarketplaces")
    if not isinstance(extra, dict):
        return None
    entry = cast("dict[str, object]", extra).get(claude_common.MARKETPLACE_NAME)
    return cast("dict[str, object]", entry) if isinstance(entry, dict) else None


def _is_entry_healthy(entry: dict[str, object]) -> bool:
    """登録エントリがdirectory型の正常形式かを判定する。

    正常形式は ``source = {source: "directory", path: <dotfiles絶対パス>}``。
    旧GitHub型（``{"source": "github", "repo": "ak110/dotfiles"}``）は
    旧形式としてFalseと判定し、自動マイグレーションの対象とする。
    別path・``source``欠落・非dictもすべてFalse。

    dotfilesルートを検出できない環境（チェックアウトが破損しているなど）では
    比較対象がないためFalseを返し、CLI経路で再登録させる。
    """
    source = entry.get("source")
    if not isinstance(source, dict):
        return False
    source_dict = cast("dict[str, object]", source)
    if source_dict.get("source") != "directory":
        return False
    dotfiles_root = common.find_dotfiles_root()
    if dotfiles_root is None:
        return False
    return source_dict.get("path") == str(codex_plugin_manifests.local_marketplace(dotfiles_root))


def _marketplace_already_registered(data: object) -> bool:
    if isinstance(data, dict):
        dict_data = cast("dict[str, object]", data)
        if "marketplaces" in dict_data:
            return _marketplace_already_registered(dict_data["marketplaces"])
        return claude_common.MARKETPLACE_NAME in dict_data
    if isinstance(data, list):
        list_data = cast("list[object]", data)
        for item in list_data:
            if isinstance(item, dict) and cast("dict[str, object]", item).get("name") == claude_common.MARKETPLACE_NAME:
                return True
    return False


def _now_iso_millis() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _rewrite_known_marketplaces_entry(dotfiles_root: Path) -> bool:
    """`known_marketplaces.json` の対象エントリをdirectory型で上書きする。

    他のmarketplaceキー（例: claude-plugins-official）は保持する。
    ファイル自体がない場合は新規作成する（CLI addが失敗した直後のフォールバック用）。
    ``lastUpdated`` を欠落させると後続の ``marketplace update`` が
    ``Invalid input: expected string, received undefined`` で失敗するため、
    現在時刻をISO 8601文字列として書き込む。
    ``installLocation`` はdirectory型でも ``source.path`` と同一のフルパスを書く
    （`claude plugin marketplace add` で登録された正常エントリ形式に合わせる）。
    """
    path = _KNOWN_MARKETPLACES_PATH
    data = common.load_json_dict(path, tag="marketplace")
    if data is None:
        return False
    data[claude_common.MARKETPLACE_NAME] = {
        "source": {"source": "directory", "path": str(dotfiles_root)},
        "installLocation": str(dotfiles_root),
        "lastUpdated": _now_iso_millis(),
    }
    return common.atomic_write_json(path, data, tag="marketplace")


def _rewrite_settings_extra_known_entry(dotfiles_root: Path) -> bool:
    """`settings.json` の `extraKnownMarketplaces[対象]` をdirectory型で上書きする。

    `settings.json`自体が存在しない環境では書き込まない。
    `known_marketplaces.json`側が健全ならそれだけでClaude Codeは動作するため、
    ユーザーが作成していない`settings.json`を生成しない。
    正常登録形式（claude-plugins-officialと同様）に揃え ``installLocation`` は持たせない。
    """
    path = _SETTINGS_JSON_PATH
    if not path.exists():
        return True
    try:
        source, original = common.read_settings(path)
    except (OSError, ValueError) as error:
        logger.info(
            log_format.format_status("marketplace", f"設定を読めないため登録を書き換えない: {error}"), extra=log_format.SHOW
        )
        return False
    key, name = "extraKnownMarketplaces", claude_common.MARKETPLACE_NAME
    registered = original.get(key)
    extra = registered if isinstance(registered, dict) else {}
    entry = {"source": {"source": "directory", "path": str(dotfiles_root)}}
    return common.write_settings_hybrid(
        path,
        original,
        original | {key: extra | {name: entry}},
        tag="marketplace",
        source=source,
        preserve_bom=True,
        check_source=True,
        owned=(key, name) if name in extra else (key,),
    )
