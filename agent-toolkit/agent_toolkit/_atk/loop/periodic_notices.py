NOTICES = {
    "dotfiles-update": (
        "自ホストのdotfilesの更新",
        "process-loop/references/upkeep.md「自ホストのdotfilesの更新（`dotfiles-update`）」に従い、"
        "更新した回の点検の依頼のファイルを安いモデルに渡し、見つかった異常の原因を調べる担当を決める",
    ),
    "alerts": ("CI失敗の確認", "登録されたCI失敗は空きレーンを待たずに直す担当へ渡し、取得の失敗は原因を解消する"),
    "publication": (
        "公開待ちと放置されたレーンの点検",
        "公開担当の起動、前回の反映の完了、レーンの片付けのうち要るものを判断する。理由と対象が変わらなければ、次は24時間後に届く",
    ),
    "reviews": (
        "CopilotとDependabotの報告の確認",
        "delegate/roles/copilot-review-audit.parent.mdに従って監査の担当を起こし、照会の失敗は原因を解消する。"
        "同じ報告と同じリポジトリの失敗は、24時間は届かない",
    ),
    "report": (
        "点検報告",
        "process-loop/references/upkeep.md「点検報告」に従いatk wi process-loop judgment reportで記録する",
    ),
    "notices": ("1日1件の通知の配達", "ためた通知を届けられなかった原因を直す（次の回で送り直す）"),
    "operations": (
        "サービスのログ点検",
        "候補を既存WIと照合して起票か追記をし、失敗した観測元を確かめる。利用枠の配分の未保存やリセット権の未確認は原因を調べ、権限内で直す。原因の修正か状況の変化後に該当する担当（allocation-reviewかallocation-reset-check）に頼み、atk ops checkで解消を確かめる",
    ),
    "glatasks": (
        "GLATasksのタスク取り込み",
        "process-loop/references/upkeep.md「GLATasksの取り込み」に従い、未完了のタスクの方針をまとめてUWIで確かめ、認証の失敗は再連携を求める",
    ),
    "followup": ("追従一覧の確認", "読み取りの失敗を解消する"),
    "upstream": (
        "上流の新しいバージョンの確認",
        "着手できるようになったWIはキューの再判定で割り当て、続けて読めないパッケージは、WIの待ちの名前と接続を確かめて直す",
    ),
    "dependency-update": (
        "依存の一括更新",
        "更新を始められなかった原因か、取り込んだ後に手元へ反映できなかった原因を直す（更新や検証の失敗は、2回続くとAWIが登録される）",
    ),
    "session-review": ("振り返りの自動の開始", "始められなかった原因を直す（未評価の対象は残り、次の回で始め直す）"),
    "efficiency": (
        "efficiency（効率の点検）",
        "process-loop/references/upkeep.md「効率の点検」に従って枯渇・コスト・採用の内訳・見送りを調べ、"
        "直す要因を同節の基準で選ぶ（なければ選ばずに点検を終える）",
    ),
    "queue": (
        "キューの再判定",
        "atk wi process-loop candidates --pullで全候補を取り直し、"
        "同じターンで、「次の割り当て」のコマンドをprocess-wi/references/selection.md「選定」に従って実行する。"
        "要対応と冷却期限はprocess-loop/references/upkeep.md「キューの再判定（`queue`）」に従い項目ごとに処置する。対象が変わらなければ、次は24時間後に届く",
    ),
}


def periodic_notice(key: str) -> tuple[str, str]:
    return NOTICES[key]
