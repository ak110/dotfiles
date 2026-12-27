import json
from pathlib import Path

import pytest

from agent_toolkit._atk import config_screen, config_settings
from agent_toolkit._atk.config_settings import MUTABLE_KEY_DEFAULTS
from agent_toolkit._common import env_values
from agent_toolkit._testing.config_support import _isolate_platformdirs, _main

__all__ = ["_isolate_platformdirs"]


_MODEL_CONSUMER = "config.parse_unresolved_model_candidatesとオーケストレーターの候補解決"
_CONNECTION_CONSUMER = "config_resolution の役割別接続解決"

_SETTING_USES = {
    "private_terms": ("config_settings.saved_private_terms", "公開前と投稿後に照合する語を非公開で共有する"),
    "gemini_credits_api_key": ("agyの特典接続", "前払いの請求先を指定して利用を許可する"),
    "gemini_payg_api_key": ("agyの従量接続", "特典とは別の請求先で従量課金する"),
    "gemini_payg_account": ("config_resolution.payg_budget_status", "複数端末の使用額を合算する"),
    "gemini_payg_weekly_budget_usd": ("config_resolution.payg_budget_status", "Geminiの従量課金の上限を決める"),
    "claude_credits_env": ("claude_connectionの共有接続環境", "有限クレジットの認証と接続先を編集する"),
    "claude_payg_env": ("claude_connectionの共有接続環境", "従量課金APIの認証と接続先を編集する"),
    "x_api_env": ("research_sources.x_token", "X APIの共有認証を編集する"),
    "protected_env_names": ("secret_values.collect", "環境独自の秘匿値を持つ変数を、会話へ入る前に伏せる対象へ足す"),
    "protected_values": ("secret_values.collect", "変数やファイルにない環境独自の秘匿値を、会話へ入る前に伏せる対象へ足す"),
    "execute_models": (_MODEL_CONSUMER, "実装で使うモデルの品質・料金を変える"),
    "review_models": (_MODEL_CONSUMER, "実行レビューの観点と品質を変える"),
    "review_fast_models": (_MODEL_CONSUMER, "短いレビューの応答時間を短くする"),
    "chores_models": (_MODEL_CONSUMER, "定型処理に使うモデルの費用を変える"),
    "chores_fast_models": (_MODEL_CONSUMER, "短い定型処理で応答時間を短くする"),
    "orchestrate_models": (_MODEL_CONSUMER, "オーケストレーターとrun-skillに合うモデルを選ぶ"),
    "write_models": (_MODEL_CONSUMER, "執筆に使うモデルを選ぶ"),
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
        "config_settings.account_rowを使う各読み取り箇所（codex_auto_reset）",
        "リセット権の自動使用をアカウントごとに変える",
    ),
    "claude_code_mode": (
        "update_claude_settings・agent_launcher・orchestratorのCode Mode制御",
        "仕事環境等でClaude CodeのCode Modeを無効化する",
    ),
    "codex_payg_provider": ("codex_connectionのプロバイダー解決", "従量課金を許したプロバイダーを指定する"),
    "codex_credits_provider": (
        "codex_connectionのプロバイダー解決とconfig_resolution.connection_order",
        "Codexの委譲先でクレジットを先に使い、--creditsの起動にも使うAPIプロバイダーを指定する",
    ),
    "repositories": ("config_settings.resolve_configured_repositories", "巡回と選定の対象を構成する"),
    "ops_sources": ("operations.checkの観測元", "読み取りを許可したサービスと起票先をホスト別に選ぶ"),
    "session_review_auto_start": ("run_skill_batchのセッションレビュー起動", "個別の振り返りを自動起動するか決める"),
    "weekly_meta_auto_start": ("weekly_scheduleのmeta起動判定", "週次のメタレビューに資源を使うか決める"),
    "weekly_architecture_auto_start": ("weekly_scheduleの起動判定", "週次の設計の点検に資源を使うか決める"),
    "weekly_ablation_auto_start": ("weekly_scheduleの起動判定", "週次の指示の削減の試行に資源を使うか決める"),
    "weekly_research_auto_start": ("weekly_scheduleのresearch起動判定", "週次の外部調査に資源を使うか決める"),
    "weekly_research_x_api": ("research_sourcesのX取得判定", "料金の掛かるX APIの利用を明示する"),
    "glatasks_url": ("glatasksとserve.glatasks_routesの接続先", "タスクを取り込むGLATasksサーバーのURLを指定する"),
    "glatasks_list_name": ("glatasksの対象リスト取得", "取り込んで方針をUWIで確かめるリスト名を指定する"),
    "entra_tenant_id": ("mail_graphのログイン先", "確認事項へ自分宛てのメールで答える時に、組織を指定する"),
    "entra_client_id": ("mail_graphのログイン", "確認事項へ自分宛てのメールで答える時に、許可を付けたアプリを指定する"),
    "entra_certificate_file": ("mail_graphのログイン", "確認事項へ自分宛てのメールで答える時に、アプリの証明書を指定する"),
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
    "serve_auth": (
        "serve.authのGate",
        "他の人も使えるサーバーで、パスキーでログインした人だけに画面を使わせる",
    ),
    "serve_service": ("serve_serviceとdotfilesのsetup_atk_serve", "この端末でatk serveを常駐させ、再起動後も自動で起動する"),
    "serve_port": ("serve.configとserve.commandの待受設定", "同じホストの起動済みサービスとポートを分ける"),
    "remote_hosts": ("serveのリモートのレビューの記録・セッション・設定", "この端末から扱うSSH接続先を指定する"),
}


def _undocumented(keys: set[str]) -> set[str]:
    return {key for key in keys if not all(part.strip() for part in _SETTING_USES.get(key, ("", "")))}


def test_each_active_setting_has_a_consumer_and_a_reason_to_change_it() -> None:
    undocumented = _undocumented(set(MUTABLE_KEY_DEFAULTS))
    assert not undocumented, f"消費箇所と変更する理由を確認できない設定キー: {sorted(undocumented)}"


@pytest.mark.parametrize("current", ["", "dummy-current"])
def test_retired_key_migrates_locally(tmp_path: Path, capsys: pytest.CaptureFixture[str], current: str) -> None:
    retired = "dummy-retired"
    key = "gemini_credits_api_key"
    config_settings.save_config({"gemini_api_key": retired, key: current, "gemini_payg_api_key": "dummy-payg"})
    assert "migration" not in config_screen.settings_snapshot(tmp_path)["settings"][key]
    for _ in range(2):
        assert _main(tmp_path, "config", "get", key) == 0
        out, err = capsys.readouterr()
        assert out.strip() == env_values.MASK
        assert retired not in out + err
        saved = config_settings.load_config_strict()
        assert "gemini_api_key" not in saved
        assert saved[key] == (current or retired)
        assert saved["gemini_payg_api_key"] == "dummy-payg"
        raw = json.loads(config_settings.config_file_path().read_text(encoding="utf-8"))
        assert raw[key].startswith(env_values.OBFUSCATED_PREFIX)
        assert (current or retired) not in json.dumps(raw)
    for args in (("get", "gemini_api_key"), ("set", "gemini_api_key", retired)):
        assert _main(tmp_path, "config", *args) == 2
        out, err = capsys.readouterr()
        assert retired not in out + err
        assert "gemini_credits_api_key" in err


def test_failed_key_migration_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    key = "gemini_credits_api_key"
    retired = "dummy-retry"
    config_settings.save_config({"gemini_api_key": env_values.obfuscate(retired)})

    def fail(*_args: object) -> None:
        raise OSError(retired)

    with monkeypatch.context() as patch:
        patch.setattr(config_settings, "atomic_write", fail)
        assert _main(tmp_path, "config", "get", key) == 0
    assert env_values.reveal(config_settings.load_config_strict()["gemini_api_key"]) == retired
    assert _main(tmp_path, "config", "get", key) == 0
    out, err = capsys.readouterr()
    assert retired not in out + err
    assert config_settings.load_config_strict()[key] == retired
