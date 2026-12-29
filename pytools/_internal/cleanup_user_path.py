import logging
import ntpath
import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path, PureWindowsPath

from pytools._internal import common, log_format, post_apply_outcome, winutils

logger = logging.getLogger(__name__)

_PATH_SEPARATOR = ";"
_LOG_LABEL = "PATH 整理"

_REG_SZ = 1
_REG_EXPAND_SZ = 2

_PLACEHOLDER_VAR_ORDER: tuple[str, ...] = ("LOCALAPPDATA", "APPDATA", "USERPROFILE")

_VARIABLE_REFERENCE = re.compile(r"%([^%]+)%")
_WINDOWS_VARIABLES = frozenset(
    {
        "ALLUSERSPROFILE",
        "APPDATA",
        "COMMONPROGRAMFILES",
        "COMMONPROGRAMFILES(X86)",
        "COMMONPROGRAMW6432",
        "HOMEDRIVE",
        "HOMEPATH",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMW6432",
        "PUBLIC",
        "SYSTEMDRIVE",
        "SYSTEMROOT",
        "USERNAME",
        "USERPROFILE",
        "WINDIR",
    }
)


def run() -> post_apply_outcome.PostApplyOutcome:
    try:
        with winutils.user_path_lock():
            outcome = _clean()
    except OSError as e:
        return post_apply_outcome.PostApplyOutcome(
            failure=f"ユーザー PATH の更新の排他に失敗: {e}",
            next_action="同時に動いている`update-dotfiles`の終了後に、`update-dotfiles`を再実行する。",
        )
    if outcome.changed:
        winutils.broadcast_environment_change()
    return outcome


def _clean() -> post_apply_outcome.PostApplyOutcome:
    try:
        user_value, reg_type = winutils.read_user_env_var("Path")
    except OSError as e:
        return post_apply_outcome.PostApplyOutcome(
            failure=f"ユーザー側 PATH の読み込みに失敗: {e}",
            next_action="問題を解消した後に`update-dotfiles`を再実行する。",
        )
    if not user_value:
        return post_apply_outcome.PostApplyOutcome()
    try:
        system_value, _ = winutils.read_system_env_var("Path")
    except OSError as e:
        return post_apply_outcome.PostApplyOutcome(
            failure=f"システム側 PATH の読み込みに失敗: {e}",
            next_action="問題を解消した後に`update-dotfiles`を再実行する。",
        )

    env_map = _collect_userprofile_env(os.environ)

    original_entries = _split(user_value)
    replacements: list[tuple[str, str]] = []
    placeholder_entries: list[str] = []
    for entry in original_entries:
        new_entry = _replace_placeholders(entry, env_map)
        placeholder_entries.append(new_entry)
        if new_entry != entry:
            replacements.append((entry, new_entry))

    new_value, removed = _filter_user_path(
        _PATH_SEPARATOR.join(placeholder_entries), system_value or "", obsolete_key=_obsolete_toolkit_bin_key()
    )
    new_value, removed_winget = _filter_missing_winget_paths(new_value)
    removed.extend(removed_winget)

    missing, unresolved = _find_missing_paths(_split(new_value))
    for original, expanded in missing:
        logger.warning(
            log_format.format_status(
                _LOG_LABEL,
                f"ユーザー PATH に存在しないエントリーを検出: {original} "
                f"(展開: {expanded})。"
                "再導入の予定が無ければWindowsの「環境変数」でユーザーのPathからこのエントリーを削除する",
            ),
        )
    for original, expanded, error in unresolved:
        logger.info(
            log_format.format_status(
                _LOG_LABEL,
                "ユーザー PATH のエントリーを検査できないため保持: "
                f"{original} (展開: {expanded}): {error}。"
                "保持したため対応不要（処理は継続した）",
            ),
        )

    needs_type_promotion = reg_type == _REG_SZ and "%" in new_value
    new_reg_type = _REG_EXPAND_SZ if needs_type_promotion else reg_type

    if not (replacements or removed or needs_type_promotion):
        return post_apply_outcome.PostApplyOutcome()
    try:
        winutils.write_user_env_var("Path", new_value, new_reg_type)
    except OSError as e:
        return post_apply_outcome.PostApplyOutcome(
            failure=f"ユーザー PATH の書き込みに失敗: {e}",
            next_action="問題を解消した後に`update-dotfiles`を再実行する。",
        )
    for original, new_entry in replacements:
        logger.info(log_format.format_status(_LOG_LABEL, f"ユーザー PATH を整理: {original} → {new_entry}"))
    for entry in removed:
        logger.info(log_format.format_status(_LOG_LABEL, f"ユーザー PATH から除外: {entry}"))
    return post_apply_outcome.PostApplyOutcome(changed=True)


def _filter_missing_winget_paths(value: str) -> tuple[str, list[str]]:
    """WinGetは更新のたびに新しいバージョンのPATHを足し、消えたバージョンの分を残す。 pyfltr: allow-comment(外部制約)"""
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        return value, []
    packages = PureWindowsPath(local) / "Microsoft" / "WinGet" / "Packages"
    kept: list[str] = []
    removed: list[str] = []
    for entry in _split(value):
        expanded = ntpath.expandvars(entry)
        path = PureWindowsPath(expanded)
        if (
            path != packages
            and path.is_relative_to(packages)
            and ".." not in path.parts
            and "%" not in expanded
            and not _uses_own_variable(entry)
        ):
            try:
                Path(expanded).stat()
            except FileNotFoundError:
                removed.append(entry)
                continue
            except OSError:
                pass
        kept.append(entry)
    return _PATH_SEPARATOR.join(kept) if removed else value, removed


def _collect_userprofile_env(environ: Mapping[str, str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for name in _PLACEHOLDER_VAR_ORDER:
        value = environ.get(name, "")
        if value:
            result[f"%{name}%"] = value
    return result


def _uses_own_variable(entry: str) -> bool:
    return any(name.upper() not in _WINDOWS_VARIABLES for name in _VARIABLE_REFERENCE.findall(entry))


def _replace_placeholders(entry: str, env_map: Mapping[str, str]) -> str:
    if _uses_own_variable(entry):
        return entry
    expanded = ntpath.expandvars(entry)
    if not expanded:
        return entry
    entry_parts = PureWindowsPath(expanded).parts
    if not entry_parts:
        return entry
    entry_keys = tuple(part.lower() for part in entry_parts)
    for placeholder, env_value in env_map.items():
        env_parts = PureWindowsPath(env_value).parts
        if not env_parts:
            continue
        env_keys = tuple(part.lower() for part in env_parts)
        if len(env_keys) > len(entry_keys):
            continue
        if entry_keys[: len(env_keys)] != env_keys:
            continue
        remainder = entry_parts[len(env_keys) :]
        if not remainder:
            return placeholder
        return placeholder + "\\" + "\\".join(remainder)
    return entry


def _obsolete_toolkit_bin_key() -> str | None:
    root = common.find_dotfiles_root()
    if root is None:
        return None
    old = root / "agent-toolkit" / "bin"
    try:
        if old.exists():
            return None
    except OSError:
        return None
    return winutils.path_key(str(old))


def _filter_user_path(user_value: str, system_value: str, *, obsolete_key: str | None = None) -> tuple[str, list[str]]:
    system_keys = {winutils.path_key(entry) for entry in _split(system_value) if not _uses_own_variable(entry)}
    seen_user_keys: set[str] = set()
    kept: list[str] = []
    removed: list[str] = []
    for entry in _split(user_value):
        key = str(PureWindowsPath(entry)).lower() if _uses_own_variable(entry) else winutils.path_key(entry)
        if key and (key == obsolete_key or key in system_keys or key in seen_user_keys):
            removed.append(entry)
            continue
        if key:
            seen_user_keys.add(key)
        kept.append(entry)
    return _PATH_SEPARATOR.join(kept), removed


def _find_missing_paths(
    entries: Iterable[str],
) -> tuple[list[tuple[str, str]], list[tuple[str, str, OSError]]]:
    missing: list[tuple[str, str]] = []
    unresolved: list[tuple[str, str, OSError]] = []
    for entry in entries:
        expanded = ntpath.expandvars(entry)
        if not expanded or "%" in expanded:
            continue
        try:
            exists = Path(expanded).exists()
        except OSError as error:
            unresolved.append((entry, expanded, error))
            continue
        if not exists:
            missing.append((entry, expanded))
    return missing, unresolved


def _split(path_value: str) -> list[str]:
    return [entry for entry in path_value.split(_PATH_SEPARATOR) if entry]
