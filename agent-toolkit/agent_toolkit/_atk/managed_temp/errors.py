from __future__ import annotations

from agent_toolkit._common.next_action import recover_from_failure


class ManagedTempError(Exception):
    DEFAULT_NEXT_ACTION = recover_from_failure(
        component="一時領域",
        evidence="診断と対象パス",
        first_step="表示された原因とパスの状態を確認する",
        retry="原因を除去し、再実行が安全な場合だけ再試行する",
    )
    PERMISSION_NEXT_ACTION = (
        "表示されたパスの所有者と権限を確認する。現在のOSアカウントが所有するディレクトリは必要な権限0700を補う。"
        "エージェント由来の残存物は、由来・現在の利用・保存すべき成果・削除対象の同一性を確認する。"
        "他セッションや利用中の成果物の誤削除を防ぐため所有UIDだけで不要性や削除の認可を判断せず、通常の掃引では安全を確認できた対象だけを回収する。"
        "アクセスできない領域は残して作業を続け、成果に影響する時だけ、確認結果と残った理由を報告に書く"
    )
    REPLACED_NEXT_ACTION = recover_from_failure(
        component="一時領域の置換",
        evidence="診断と対象パス",
        first_step="別の主体が同じパスを操作していないか確かめる",
        retry="所有者を確認し、別主体の変更と競合しなくなってから再実行する",
    )

    def __init__(self, message: str, *, next_action: str | None = None) -> None:
        super().__init__(message)
        self.next_action = next_action or self.DEFAULT_NEXT_ACTION


class ManagedTempPermissionError(ManagedTempError):
    pass
