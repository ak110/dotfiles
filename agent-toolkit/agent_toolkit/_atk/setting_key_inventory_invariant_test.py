from agent_toolkit._atk.config_settings import MUTABLE_KEY_DEFAULTS

_MODEL_CONSUMER = "config.resolve_model_candidatesとorchestratorの候補解決"
_CONNECTION_CONSUMER = "config_resolution の役割別接続解決"

_SETTING_USES = {
    "gemini_credits_api_key": ("agyの特典接続", "前払いの請求先を指定して利用を許可する"),
    "gemini_payg_api_key": ("agyの従量接続", "特典とは別の請求先で従量課金する"),
    "gemini_payg_account": ("config_resolution.payg_budget_status", "複数端末の使用額を合算する"),
    "gemini_payg_weekly_budget_usd": ("config_resolution.payg_budget_status", "Geminiの従量課金の上限を決める"),
    "claude_credits_env": ("claude_connectionの共有接続環境", "有限クレジットの認証と接続先を編集する"),
    "claude_payg_env": ("claude_connectionの共有接続環境", "従量課金APIの認証と接続先を編集する"),
    "weekly_research_x_env": ("research_sources.x_token", "X APIの共有認証を編集する"),
    "execute_model": (_MODEL_CONSUMER, "実装で使うモデルの品質・料金を変える"),
    "review_model": (_MODEL_CONSUMER, "実行レビューの観点と品質を変える"),
    "review_fast_model": (_MODEL_CONSUMER, "短いレビューの応答時間を短くする"),
    "chores_model": (_MODEL_CONSUMER, "定型処理に使うモデルの費用を変える"),
    "chores_fast_model": (_MODEL_CONSUMER, "短い定型処理で応答時間を短くする"),
    "orchestrate_model": (_MODEL_CONSUMER, "オーケストレーターとrun-skillに合うモデルを選ぶ"),
    "write_model": (_MODEL_CONSUMER, "執筆に使うモデルを選ぶ"),
    **{
        f"{engine}_{kind}_permitted": (
            "config_resolution.allocation_kindsと期間配分の利用許可",
            "製品とアカウントごとに使ってよい支払い区分を決める",
        )
        for engine in ("claude", "codex")
        for kind in ("subscription", "credits")
    },
    "claude_payg_weekly_budget_usd": (_CONNECTION_CONSUMER, "Claudeの従量課金APIの週次上限予算を決める"),
    "codex_payg_weekly_budget_usd": (_CONNECTION_CONSUMER, "Codexの従量課金APIの週次上限予算を決める"),
    "claude_payg_account": (
        "config_resolution.payg_budget_statusとpayg_peersの合算",
        "複数端末で同じClaudeの従量課金アカウントを使う時に週次上限を共有する",
    ),
    "codex_payg_account": (
        "config_resolution.payg_budget_statusとpayg_peersの合算",
        "複数端末で同じCodexの従量課金アカウントを使う時に週次上限を共有する",
    ),
    "codex_auto_reset": (
        "codex_auto_reset・codex_start・codex_resetのCodex週次の利用上限での自動リセット",
        "リセット権を持つアカウントで取り置きをやめ、利用上限でリセット権を使って委譲を続ける",
    ),
    "account_settings": (
        "config_settings.account_rowを使う各読み取り箇所（allocation_kinds・codex_auto_resetなど）",
        "支払い区分の利用許可とリセット権の自動使用をアカウントごとに変える",
    ),
    "claude_code_mode": (
        "update_claude_settings・agent_launcher・orchestratorのCode Mode制御",
        "仕事環境等でClaude CodeのCode Modeを無効化する",
    ),
    "codex_payg_provider": ("codex_connectionのprovider解決", "従量課金を許したproviderを指定する"),
    "codex_credits_provider": (
        "codex_connectionのprovider解決とconfig_resolution.connection_order",
        "Codexの委譲先でクレジットを先に使い、--creditsの起動にも使うAPIプロバイダーを指定する",
    ),
    "repositories": ("config_settings.resolve_configured_repositories", "巡回と選定の対象を構成する"),
    "progress_report_minutes": ("progress_report._settings", "進捗報告を送る間隔を決める"),
    "ops_sources": ("operations.checkの観測元", "読み取りを許可したサービスと起票先をホスト別に選ぶ"),
    "progress_report_argv": ("progress_report.send_report", "この端末の報告先へ送るコマンドと引数を選ぶ"),
    "session_review_auto_start": ("run_skill_batchのセッションレビュー起動", "個別の振り返りを自動起動するか決める"),
    "weekly_meta_auto_start": ("weekly_scheduleのmeta起動判定", "週次のメタレビューに資源を使うか決める"),
    "weekly_architecture_auto_start": ("weekly_scheduleの起動判定", "週次の設計の点検に資源を使うか決める"),
    "weekly_ui_sweep_auto_start": ("weekly_scheduleの起動判定", "週次の画面の巡回に資源を使うか決める"),
    "weekly_research_auto_start": ("weekly_scheduleのresearch起動判定", "週次の外部調査に資源を使うか決める"),
    "weekly_research_x_api": ("research_sourcesのX取得判定", "料金の掛かるX APIの利用を明示する"),
    "agents_concurrency": ("_agents_server.admission.configured_limit", "ホストの利用可能な資源に同時稼働数を合わせる"),
    "dotfiles_mode": ("_common.dotfiles_modeとpost_apply", "端末の用途に応じて導入範囲を変える"),
    "process_loop_service": (
        "loop.serviceのsystemdユーザーサービス",
        "この端末でprocess-loopを常駐させ、再起動後も自動で起動する",
    ),
    "serve_host": ("serve.configとserve.commandの待受設定", "アクセスを許す待受アドレスを決める"),
    "serve_encrypted_transport": (
        "serve.configとserve.appのEncryptedTransport",
        "HTTPSに重ねてアプリケーション層でも通信を暗号化する端末を選ぶ",
    ),
    "serve_installed": ("serve.cliのversions", "未導入のホストではatk serveの版の照合を省く"),
    "serve_port": ("serve.configとserve.commandの待受設定", "同じホストの起動済みサービスとポートを分ける"),
    "remote_hosts": ("serveのリモート計画・セッション・設定", "この端末から扱うSSH接続先を指定する"),
}


def _undocumented(keys: set[str]) -> set[str]:
    return {key for key in keys if not all(part.strip() for part in _SETTING_USES.get(key, ("", "")))}


def test_each_active_setting_has_a_consumer_and_a_reason_to_change_it() -> None:
    undocumented = _undocumented(set(MUTABLE_KEY_DEFAULTS))
    assert not undocumented, f"消費箇所と変更する理由を確認できない設定キー: {sorted(undocumented)}"
