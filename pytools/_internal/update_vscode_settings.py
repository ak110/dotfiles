import collections.abc
import copy
import hashlib
import logging
import os
import platform
import socket
from pathlib import Path

from pytools._internal import common, log_format, post_apply_outcome

logger = logging.getLogger(__name__)

_IS_WINDOWS = platform.system() == "Windows"

# GitHub raw (raw.githubusercontent.com) は CSS を text/plain + nosniff で返しWebView に stylesheet として拒否されるの
# で、text/css で配信する jsDelivr CDN を経由する必要がある。
# ここを raw URL に安易に戻さないこと。 pyfltr: allow-comment(判断の理由)
_MARKDOWN_STYLE_URL = "https://cdn.jsdelivr.net/gh/ak110/dotfiles@master/share/vscode/markdown.css"

_LEGACY_KEYS_FOR_MACHINE_SCOPE: tuple[str, ...] = ("markdown.styles",)


def run(
    *,
    hostname: str | None = None,
    is_windows: bool | None = None,
    home: Path | None = None,
    environ: collections.abc.Mapping[str, str] | None = None,
) -> post_apply_outcome.PostApplyOutcome:
    win = _IS_WINDOWS if is_windows is None else is_windows
    settings_path = _settings_path(is_windows=win, home=home, environ=environ)
    if settings_path is None:
        logger.info(log_format.format_status("vscode", "VSCode未検出のためスキップ。未導入のため対応不要"))
        return post_apply_outcome.PostApplyOutcome()
    managed = _build_managed_settings(hostname=hostname, is_user_scope=win)
    legacy_keys: tuple[str, ...] = () if win else _LEGACY_KEYS_FOR_MACHINE_SCOPE
    changed = _apply(managed, settings_path, legacy_keys=legacy_keys)
    if changed is None:
        return post_apply_outcome.PostApplyOutcome(
            failure=f"{log_format.home_short(settings_path)} の書き込みに失敗",
            next_action="問題を解消した後に`update-dotfiles`を再実行する。",
        )
    return post_apply_outcome.PostApplyOutcome(changed=changed)


def _settings_path(
    *,
    is_windows: bool | None = None,
    home: Path | None = None,
    environ: collections.abc.Mapping[str, str] | None = None,
) -> Path | None:
    win = _IS_WINDOWS if is_windows is None else is_windows
    env = os.environ if environ is None else environ
    if win:
        appdata = env.get("APPDATA")
        if not appdata:
            return None
        base = Path(appdata) / "Code"
    else:
        base = (home or Path.home()) / ".vscode-server"
    if not base.exists():
        return None
    if win:
        return base / "User" / "settings.json"
    return base / "data" / "Machine" / "settings.json"


# pale red は pink (#FFAABB) と RGB 距離 38 と近接するため除外している。
# 全ペアの RGB 距離の最小値は 41.64 (light cyan vs pale blue)あり、連続 HSL サンプリング時代にユーザーが遭遇した近接ペ
# ア(#afd19e vs #c6cba1、距離 23.96) を 74% 上回る。 pyfltr: allow-comment(判断の理由)
_HOST_COLORS: tuple[str, ...] = (
    "#77AADD",
    "#99DDFF",
    "#44BB99",
    "#BBCC33",
    "#AAAA00",
    "#EEDD88",
    "#EE8866",
    "#FFAABB",
    "#BBCCEE",
    "#CCEEFF",
    "#CCDDAA",
    "#EEEEBB",
)


def _hostname_color(*, hostname: str | None = None) -> str:
    hostname = hostname or socket.gethostname()
    hostname = hostname.lower().removesuffix("-container")
    digest = hashlib.sha256(hostname.encode()).digest()
    index = int.from_bytes(digest[:4], "big") % len(_HOST_COLORS)
    return _HOST_COLORS[index]


def _build_managed_settings(*, hostname: str | None = None, is_user_scope: bool) -> dict:
    settings: dict = {
        "workbench.colorCustomizations": {
            "activityBar.background": _hostname_color(hostname=hostname),
        },
    }
    dotfiles_root = common.find_dotfiles_root()
    if dotfiles_root is not None:
        # HTTPS URL 指定は PDF 出力で CSS が適用されない可能性が公式 README に示唆されており、markdown.styles 側と揃え
        # て URL 化してはならない（揃えたくなる誘惑への注意）。 pyfltr: allow-comment(判断の理由)
        share_vscode = dotfiles_root / "share" / "vscode"
        settings["markdown-pdf.styles"] = [
            share_vscode.joinpath(name).as_posix()
            for name in (
                "markdown-pdf.css",
                "markdown-pdf_base.css",
                "markdown-pdf_content.css",
                "markdown-pdf_syntax.css",
            )
        ]
    if is_user_scope:
        settings["markdown.styles"] = [_MARKDOWN_STYLE_URL]
    return settings


def _apply(managed: dict, settings_path: Path, *, legacy_keys: tuple[str, ...] = ()) -> bool | None:
    source, data = common.read_settings(settings_path)
    original = copy.deepcopy(data)

    for key in legacy_keys:
        data.pop(key, None)

    for key, value in managed.items():
        if isinstance(value, dict) and isinstance(data.get(key), dict):
            data[key].update(value)
        else:
            data[key] = value

    short = log_format.home_short(settings_path)
    if common.json_values_equal(data, original):
        logger.info(log_format.format_status(short, "変更なし"))
        return False
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    if not common.write_settings_hybrid(settings_path, original, data, source=source, preserve_bom=True, tag=short):
        return None
    logger.info(log_format.format_status(short, "更新しました"))
    return True
