lazy from agent_toolkit._atk import usage_control

NOTICES = {
    "dotfiles-update": (
        "自ホストのdotfilesの更新",
        "追跡系統の上流が適用済みの版より進んでいればupdate-dotfilesを実行し、終了コードと稼働版を確かめる",
    ),
    "alerts": (
        "CI失敗とIssue・PRの確認",
        "atk wi check-alerts --configured-reposを1回実行し、CI失敗と取り込んだIssue・PRを処理へ回す",
    ),
    "publication": (
        "公開待ちと放置されたレーンの点検",
        "統合済みで未公開の変更と片付いていないレーンを確かめ、公開担当の起動か片付けを判断する",
    ),
    "report": (
        "画面への点検報告",
        "process-loop-upkeepの「画面への点検報告」に従いatk wi process-loop judgment reportで記録する",
    ),
    "operations": ("サービスのログ点検", "atk ops checkで異常をまとめ、既存WIと照合して起票か追記をする"),
    "glatasks": (
        "GLATasksのタスク取り込み",
        "process-loop-upkeepの「GLATasksのタスク取り込み」に従い、"
        "未着手の資料を比較し、独立検収後に採る案の進め方か無変更の目的・前提の認識を合わせる",
    ),
    "followup": ("追従一覧の確認", "巡回対象の姉妹以外で未確認の項目を数え、重複を除いて適用AWIを起こす"),
    "efficiency": ("efficiency（効率の点検）", "枯渇・費用・採用の内訳・見送りを調べ、最大の要因を直すAWIを優先する"),
    "queue": (
        "キューの再判定",
        "atk wi process-loop candidates --pullで全候補を取り直し、先行の例外とレーン枠を含む配分はprocess-loopの「選定」に従う",
    ),
}


def periodic_notice(key: str) -> tuple[str, str]:
    title, action = NOTICES[key]
    if key == "queue" and (notice := usage_control.review_notice()):
        action += "。" + notice
    return title, action
