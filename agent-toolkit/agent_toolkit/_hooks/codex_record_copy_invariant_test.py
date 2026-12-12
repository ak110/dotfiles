"""取得済みの判定がCodexのバックアップへ依存しないことを検証する。  pyfltr: allow-comment"""

import pathlib

from scripts.verification_scan_rules import scan_files

_HOOKS = pathlib.Path(__file__).resolve().parent


def test_record_copy_is_not_used_for_read_acquisition():
    offenders = [
        str(path.relative_to(_HOOKS))
        for path in scan_files(__file__)
        if "aggregated_output" in path.read_text(encoding="utf-8")
    ]
    assert not offenders, f"記録のコピーを取得判定に使っている: {offenders}。公開読取の成功を使え"
