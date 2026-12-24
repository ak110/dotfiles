import dataclasses
import logging
import typing
from collections.abc import Callable, Sequence

from pytools._internal import log_format, post_apply_outcome, winutils

logger = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True)
class _RegistrySpec:
    description: str
    sub_key: str
    value_name: str
    value_type: str
    value: int | str | bytes


_REGISTRY_SETTINGS: list[_RegistrySpec] = [
    _RegistrySpec(
        description="Explorer の拡張子表示を有効化",
        sub_key=r"Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced",
        value_name="HideFileExt",
        value_type="REG_DWORD",
        value=0,
    ),
    _RegistrySpec(
        description="タスクバーの検索ボックスを最小化",
        sub_key=r"Software\Microsoft\Windows\CurrentVersion\Search",
        value_name="SearchboxTaskbarMode",
        value_type="REG_DWORD",
        value=0,
    ),
    _RegistrySpec(
        description="新規ショートカット作成時に「～へのショートカット」を付けない",
        sub_key=r"Software\Microsoft\Windows\CurrentVersion\Explorer",
        value_name="link",
        value_type="REG_BINARY",
        value=b"\x00\x00\x00\x00",
    ),
    _RegistrySpec(
        description="フォルダータイプの自動認識を無効化",
        sub_key=(
            r"Software\Classes\Local Settings\Software\Microsoft\Windows"
            r"\Shell\Bags\AllFolders\Shell"
        ),
        value_name="FolderType",
        value_type="REG_SZ",
        value="NotSpecified",
    ),
]


def run(
    *,
    apply_fn: Callable[[Sequence[_RegistrySpec]], None] | None = None,
) -> post_apply_outcome.PostApplyOutcome:
    (apply_fn or _apply_all)(_REGISTRY_SETTINGS)
    return post_apply_outcome.PostApplyOutcome(changed=True)


def _apply_all(specs: Sequence[_RegistrySpec]) -> None:
    wr = winutils.import_winreg()
    for spec in specs:
        logger.info(log_format.format_status("registry", spec.description))
        _write_value(wr, spec)


def _write_value(wr: typing.Any, spec: _RegistrySpec) -> None:
    r"""親キーが未作成のパス（`...\\Bags\\AllFolders\\Shell` など）を含むため、中間キーをまとめて作成する `CreateKeyEx`
    を使う（`OpenKey` では `FileNotFoundError` になる）。 pyfltr: allow-comment(外部制約)
    """
    reg_type = getattr(wr, spec.value_type)
    with wr.CreateKeyEx(wr.HKEY_CURRENT_USER, spec.sub_key, 0, wr.KEY_SET_VALUE) as key:
        wr.SetValueEx(key, spec.value_name, 0, reg_type, spec.value)
