lazy from agent_toolkit._atk import usage_control

NOTICES = {
    "dotfiles-update": (
        "自ホストのdotfilesの更新",
        "process-loop/references/upkeep.md「自ホストのdotfilesの更新（`dotfiles-update`）」に従い、"
        "更新した回の出力を安いモデルに読ませ、見つかった異常の原因を調べる担当を決める",
    ),
    "alerts": ("CI失敗の確認", "登録されたCI失敗は空きレーンを待たずに直す担当へ渡し、取得の失敗は原因を解消する"),
    "publication": (
        "公開待ちと放置されたレーンの点検",
        "公開担当の起動、前回の反映の完了、レーンの片付けのうち要るものを判断する。理由と対象が変わらなければ、次は24時間後に届く",
    ),
    "report": (
        "画面への点検報告",
        "process-loop/references/upkeep.md「画面への点検報告」に従いatk wi process-loop judgment reportで記録する",
    ),
    "operations": ("サービスのログ点検", "候補を既存WIと照合して起票か追記をし、失敗した観測元を確かめる"),
    "glatasks": (
        "GLATasksのタスク取り込み",
        "process-loop/references/upkeep.md「GLATasksの取り込み」に従い、未完了のタスクの方針をまとめてUWIで確かめ、認証の失敗は再連携を求める",
    ),
    "followup": ("追従一覧の確認", "読み取りの失敗を解消する"),
    "efficiency": ("efficiency（効率の点検）", "枯渇・コスト・採用の内訳・見送りを調べ、最大の要因を直すAWIを優先する"),
    "queue": (
        "キューの再判定",
        "atk wi process-loop candidates --pullで全候補を取り直し、"
        "同じturnで、「次の割り当て」のコマンドをprocess-wi/references/selection.md「選定」に従って実行する。"
        "要対応・観測期限超過と冷却期限はprocess-loop/references/upkeep.md「キューの再判定（`queue`）」に従い項目ごとに処置する",
    ),
}


def periodic_notice(key: str) -> tuple[str, str]:
    title, action = NOTICES[key]
    if key == "queue" and (notice := usage_control.review_notice(before_stop=True)):
        action += "。" + notice
    return title, action
