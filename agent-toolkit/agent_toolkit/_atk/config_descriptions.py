from __future__ import annotations

from agent_toolkit._atk.config_keys import (
    ARRAY_KEYS,
    PAYG_ACCOUNT_KEYS,
    PAYG_BUDGET_KEYS,
    PROCESS_LOOP_SERVICE_SETTING,
    PROVIDER_KEYS,
    SERVE_SERVICE_SETTING,
    SETTING_CHOICES,
)
from agent_toolkit._common import env_values, payg_budget, usage_settings, weekly_work

_SETTING_DESCRIPTIONS = {
    "ops_sources": "ログの観測元。読み取り専用のコマンドだけを登録し、引数や出力に秘匿値を含めない",
    "gemini_credits_api_key": env_values.GEMINI_NOTICE,
    "gemini_payg_api_key": "agyの従量課金用キー",
    "gemini_payg_weekly_budget_usd": "Geminiの従量課金APIの週次上限（USD）",
    "gemini_payg_account": "同じ請求先の端末で同じ名前にすると、週次上限を1つの値で共有し、合計使用額をその上限と比べます。",
    "execute_model": "実装を担当するモデル候補",
    "review_model": "通常のレビューを担当するモデル候補",
    "review_fast_model": "一括置換後レビューを担当するモデル候補",
    "chores_model": "補助作業を担当するモデル候補",
    "chores_fast_model": "軽量な補助作業を担当するモデル候補",
    "orchestrate_model": "オーケストレーターとrun-skillを担当するモデル候補",
    "write_model": "文書執筆を担当するモデル候補",
    "codex_payg_provider": "Codexの従量課金用プロバイダーID",
    "codex_credits_provider": "Codexの委譲先と--creditsで使うAPIクレジット用プロバイダーID",
    "claude_payg_weekly_budget_usd": "Claudeの従量課金APIの週次上限（USD）",
    "codex_payg_weekly_budget_usd": "Codexの従量課金APIの週次上限（USD）",
    "claude_payg_account": (
        "Claudeの従量課金のアカウント名。remote_hostsの端末と同じ名前にすると、週次上限を1つの値で共有し、使用額の合計で判定する"
    ),
    "codex_payg_account": (
        "Codexの従量課金のアカウント名。remote_hostsの端末と同じ名前にすると、週次上限を1つの値で共有し、使用額の合計で判定する"
    ),
    "codex_auto_reset": (
        "Codexの週次の利用上限に届いた時に、リセット権を1回使って委譲を続けるか（trueの間は週の利用枠の取り置きで止めない）"
    ),
    "account_settings": "アカウントごとの設定の表（Codexの自動リセットと従量課金の週次上限）",
    "claude_code_mode": "対話Claude CodeでCode Modeを有効にするか",
    "repositories": "処理対象リポジトリと編集可否・検証OS・ブランチの登録",
    "session_review_auto_start": "セッションの終わりに振り返りの候補を自動で処理するか",
    **{
        work.setting: (
            f"Claudeの週間上限のリセットから12時間後に、公開担当の端末（未登録なら各端末）で{work.title}を自動で起動するか"
        )
        for work in weekly_work.DEFINITIONS.values()
    },
    "weekly_research_x_api": "外部情報の調査でX APIの有償取得を使うか",
    env_values.PROTECTED_ENV_NAMES: (
        "セッションに入る前に値を伏せる環境変数。名前にKEY・TOKEN・SECRET・PASSWORDを含む環境変数は、登録しなくても伏せる。"
        "値が普通の語・数値・パスの時は、変数名をそのまま書いた場合だけ伏せる"
    ),
    env_values.PROTECTED_VALUES: (
        "セッションに入る前に伏せる値。この端末だけに保存し、セッションでは[伏せた秘匿値: 名前]と表示する。"
        "保存済みの値は[REDACTED]と表示し、[REDACTED]のまま保存すると元の値を保つ"
    ),
    "glatasks_url": "タスクを取り込むGLATasksのベースURL（空欄で無効）",
    "glatasks_list_name": "GLATasksから取り込み、方針をUWIで確かめる対象のリスト名",
    "mail_tenant_id": "確認事項のメールでの回答に使う、Entra IDのテナントID（空欄で無効）",
    "mail_client_id": "確認事項のメールでの回答に使う、Entra IDのアプリケーションID（空欄で無効）",
    "mail_certificate_file": "同じアプリへ登録した証明書と、パスフレーズのない秘密鍵を入れたPEMファイル（空欄で無効）",
    "private_terms": "公開先への送信前と投稿後に照合する非公開の語",
    "agents_concurrency": "委譲先の同時実行数の上限",
    "dotfiles_mode": "dotfilesの配布範囲",
    PROCESS_LOOP_SERVICE_SETTING: (
        "process-loopをsystemdのユーザーサービスとして常駐させるか（Linuxのみ）。"
        "有効にすると保存時に起動し、PCの再起動後も自動で起動する。端末から既に動いている時は保存できない"
    ),
    "serve_host": "ブラウザーから接続するサーバーの待受アドレス",
    "serve_encrypted_transport": (
        "ブラウザーとの通信を、HTTPSに重ねてアプリケーション層でも暗号化するか。"
        "HTTPSか127.0.0.1・localhostで開いた画面でだけ使える"
    ),
    "serve_auth": (
        "登録したパスキーでログインした人だけに、atk serveの画面を使わせるか。パスキーを1つ以上登録してから有効にする"
    ),
    SERVE_SERVICE_SETTING: (
        "atk serveを、画面を出さないサービスとしてこの端末に常駐させるか（LinuxのsystemdとWindows）。"
        "autoは、dotfilesがサーバーと定めたLinuxの端末だけで常駐させる"
    ),
    "serve_port": "ブラウザーから接続するサーバーの待受ポート",
    "remote_hosts": "設定・レビューの記録・エージェント・セッションのSSH接続先",
}


def setting_format(key: str) -> str:
    if key in usage_settings.STAGE_MODEL_KEYS:
        return (
            "同じprivate-notesを使う全ホストで共有。執筆以外はclaudeとcodexを含め、<engine>:<model>[/<effort>]を"
            "試す順にカンマで区切る。空欄で期間配分の判断に任せる。一時指定はこのホストだけで、1候補でもよい"
        )
    if key in env_values.GEMINI_KEYS:
        return "空白を含まないキー1つ。空欄で削除"
    if key == env_values.X_API_KEY:
        return f"{env_values.X_TOKEN_VARIABLE}=<値>の1行。行を削除すると登録を削除"
    if key in env_values.SETTING_FILES:
        return "1行1つのKEY=VALUE。行を削除すると変数を削除"
    if key == env_values.PROTECTED_ENV_NAMES:
        return "1行1つの環境変数名。MYCORP_.*のように、名前の全体に合う正規表現も書ける"
    if key == env_values.PROTECTED_VALUES:
        return (
            f"1行1つの名前=値（{env_values.PROTECTED_MINIMUM_LENGTH}文字以上）。"
            "社内キー=/corp_[A-Za-z0-9]{32}/のように/で囲むと正規表現になる。行を削除すると登録を削除"
        )
    if key == "glatasks_url":
        return "http://またはhttps://で始まるURL。空欄で無効"
    if key == "glatasks_list_name":
        return "対象のリスト名。空欄で無効"
    if key in ("mail_tenant_id", "mail_client_id"):
        return "Entra IDの画面に出るID。空欄で無効"
    if key == "mail_certificate_file":
        return "絶対パスか~/で始まるパス。空欄で無効"
    if key == "private_terms":
        return "語を並べたJSON文字列配列。大小文字を区別せず部分一致で照合。空配列なら未照合"
    if key in SETTING_CHOICES:
        return ", ".join(SETTING_CHOICES[key])
    if key in PAYG_BUDGET_KEYS:
        return "金額はカンマなしで入力（例: 1000）。0で従量課金を禁止、unlimitedで無制限"
    if key in PAYG_ACCOUNT_KEYS:
        return f"{payg_budget.ACCOUNT_NAME_MAX_LENGTH}文字以内の名前（空文字列でこの端末だけの枠）"
    if key in PROVIDER_KEYS:
        return "config.tomlのプロバイダーID 1つ、または空文字列"
    if key in ARRAY_KEYS:
        return "SSHホスト名のJSON文字列配列"
    return {
        "ops_sources": "名前name、起票先repo、読み取り専用の引数配列argvを持つJSONオブジェクトの配列",
        "repositories": "リポジトリIDと登録属性のJSONオブジェクト",
        "agents_concurrency": "上限の整数、論理CPU数への倍率（例: 1.5x）、またはoff",
        "account_settings": "<engine>:<アカウント識別子>か<engine>-payg:<従量課金のアカウント名>をキーとする、設定キーと値の表",
        "serve_host": "空でないホスト名またはIPアドレス",
        "serve_port": "1から65535までの整数",
    }.get(key, "設定値")


def setting_description(key: str) -> str:
    if key == env_values.X_API_KEY:
        return (
            f"週次の外部情報の調査でXを読むための認証（{env_values.X_TOKEN_VARIABLE}）。"
            "この端末だけに保存するため、公開担当の端末に入れる。"
            "保存済みの値は[REDACTED]と表示し、[REDACTED]のまま保存すると元の値を保つ"
        )
    if key in env_values.SETTING_FILES:
        return (
            "このホストだけで使う接続の環境変数。KEY・TOKEN・SECRET・PASSWORDを含む変数名の値は[REDACTED]と表示し、"
            "[REDACTED]のまま保存すると元の値を保つ。"
        )
    if key in usage_settings.STAGE_MODEL_KEYS:
        return _SETTING_DESCRIPTIONS[key.removesuffix("s")]
    return _SETTING_DESCRIPTIONS.get(key, key)
