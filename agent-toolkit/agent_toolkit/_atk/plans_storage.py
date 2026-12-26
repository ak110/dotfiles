from __future__ import annotations

import os
import pathlib

from agent_toolkit._atk import plans_bundle as _plans_bundle
from agent_toolkit._atk.wi import web_input as _wi_web_input
from agent_toolkit._common.next_action import recover_from_failure
from agent_toolkit._plan import locations as _plan_file


def require_regular(private_notes: pathlib.Path, saved_files: tuple[pathlib.Path, ...]) -> None:
    for saved_file in saved_files:
        if os.path.lexists(saved_file) and (saved_file.is_symlink() or not saved_file.is_file()):
            raise _wi_web_input.WebInputError(
                f"保存先の記録が通常ファイルではありません: {saved_file}",
                next_action=recover_from_failure(
                    component="記録の保存先",
                    evidence="診断と管理リポジトリの状態",
                    first_step=f"`git -C {private_notes} status`で保存先の状態を確認する",
                    retry="保存済みの内容を確認し、未反映の処理だけを再実行する",
                ),
            )


def _require_unchanged(
    working_bundle: tuple[pathlib.Path, ...], snapshots: dict[pathlib.Path, tuple[tuple[int, int], bytes]]
) -> None:
    for source in working_bundle:
        identity, content = snapshots[source]
        current = source.stat(follow_symlinks=False)
        if (current.st_dev, current.st_ino) != identity or source.read_bytes() != content:
            raise _wi_web_input.WebInputError(
                f"保存処理中に作業ファイルが変更されたため回収しません: {source}",
                next_action=_plans_bundle.CHANGED_DURING_SAVE_NEXT_ACTION,
            )


def working_snapshots(
    working_bundle: tuple[pathlib.Path, ...],
) -> dict[pathlib.Path, tuple[tuple[int, int], bytes]]:
    snapshots: dict[pathlib.Path, tuple[tuple[int, int], bytes]] = {}
    for source in working_bundle:
        metadata = source.stat(follow_symlinks=False)
        snapshots[source] = ((metadata.st_dev, metadata.st_ino), source.read_bytes())
    return snapshots


def remove_checked_out_working_bundle(
    working_bundle: tuple[pathlib.Path, ...],
    snapshots: dict[pathlib.Path, tuple[tuple[int, int], bytes]],
    relative_main: pathlib.Path,
) -> None:
    _require_unchanged(working_bundle, snapshots)
    for source in sorted(working_bundle, key=lambda path: (path.name == relative_main.name, path.name)):
        source.unlink()
    _plans_bundle.remove_working_residue(working_bundle[0].parent / relative_main.name)


def update_saved_bundle(
    destination_directory: pathlib.Path,
    saved_bundle: tuple[pathlib.Path, ...],
    working_contents: dict[str, bytes],
) -> tuple[pathlib.Path, ...]:
    """`atk serve`は作成日時を記録の並び順へ使うため、同名の既存ファイルは置換せず書き込み、新規ファイルだけを排
    他的に作成する。 pyfltr: allow-comment(判断の理由)
    """
    saved_by_name = {path.name: path for path in saved_bundle}
    for name, content in working_contents.items():
        destination = destination_directory / name
        if name in saved_by_name:
            destination.write_bytes(content)
        else:
            _plans_bundle.write_exclusive_private_bytes(destination, content)
        if destination.read_bytes() != content:
            raise _wi_web_input.WebInputError(
                f"保存したファイルの読戻し内容が一致しません: {destination}",
                next_action=_plans_bundle.READBACK_NEXT_ACTION,
            )
    for name, path in saved_by_name.items():
        if name not in working_contents:
            path.unlink()
    return tuple(sorted(destination_directory / name for name in working_contents))


def checkout_conflict_differences(
    recorded: dict[str, bytes],
    working: dict[str, bytes],
    saved: dict[str, bytes],
    remote: dict[str, bytes],
) -> str:
    differences: list[str] = []
    for name in sorted(recorded.keys() | working.keys() | saved.keys() | remote.keys()):
        if saved.get(name) not in (recorded.get(name), working.get(name)):
            differences.append(f"{name}（保存元が取得時点とも作業側とも異なる）")
        if remote.get(name) not in (recorded.get(name), working.get(name)):
            differences.append(f"{name}（保存元のリモートが取得時点とも作業側とも異なる）")
    return "、".join(differences)


def birth_date(path: pathlib.Path) -> str:
    try:
        return _plan_file.file_birth_date(path).strftime("%Y/%m/%d")
    except OSError as error:
        raise _wi_web_input.WebInputError(
            str(error), next_action=f"{path}の存在と読み取り権限を確認してから再実行する"
        ) from error
