from agent_toolkit._common import env_values

CONNECTION_GUIDE_URL = "https://github.com/ak110/dotfiles/blob/master/docs/guide/connections.md#接続の使い分け"
"""ガイドはプラグインの配布物に含まれないため、リポジトリの`master`ブランチの公開URLを案内する。
pyfltr: allow-comment(判断の理由)
"""

CONNECTION_GUIDE_NOTICE = (
    f"接続（サブスクリプション・APIクレジット・従量課金API）の使い分けの説明と設定例: {CONNECTION_GUIDE_URL}"
)

CONFIG_HELP: dict[str, dict[str, str]] = {
    "atk config usage": {
        "summary": "利用枠・回復時刻とCodexのリセット権の在庫を確認する",
        "description": (
            "利用枠・回復時刻とCodexのリセット権の在庫を確認する。\n\n"
            "目的: このホストの名前と製品ごとのアカウント、残量、回復時刻、最終観測、Codexのリセット権の在庫、委譲の保護の状態を表示する。\n"
            "利用場面: 利用上限の回復やリセット権の在庫を確認するとき。\n"
            "対象と出力: ローカルの観測を表示する。"
            "アカウントの識別子は先頭の8文字で、別のホストの表示と同じなら同じアカウントの枠である。"
            "--refreshで観測を更新する。"
            "resetの消費や許可の変更は行わない。\n"
            "前提: 更新するエンジンへのログインが必要。\n"
            "復元・後始末: 観測は状態ディレクトリへ保持する。"
        ),
        "epilog": "実行例:\n\n  atk config usage\n  atk config usage --refresh\n  atk config usage --json",
    },
    "atk config allocation": {
        "summary": "期間配分の材料を読み、判断を保存する（内部用）",
        "description": (
            "利用枠の期間配分を扱う（内部用）。\n\n"
            "目的: 工程ごとのモデルの候補と上限での待ち方の判断を保存する。\n"
            "利用場面: 役割allocation-reviewが配分を見直すとき。\n"
            "対象と出力: snapshotは現状を読み、claimは判断の材料を集め、commitは保存の結果を要約する。詳細はatk config usage --jsonで確認する。"
            "snapshotとclaimは、値を書き換えれば保存できる原稿（decision_draft）と、選べる候補（candidate_choices）も返す。\n"
            "前提: commitには、claimで得たreadと判断の組が要る。--save-claimでは両ファイルを残し、submissionをそのまま渡す。"
            "材料が変わっていても保存し、次の見直しの契機にする。\n"
            "復元・後始末: 保存した判断は次の見直しで更新する。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk config allocation snapshot\n"
            "  atk config allocation claim --save-claim\n"
            """  atk config allocation commit --decision-file <submissionの絶対パス> --decision-json '{"reason":"期限を優先"}'"""
        ),
    },
    "atk config temporary": {
        "summary": "通常設定に重ねる一時指定を操作する",
        "description": (
            "通常設定に重ねる一時指定を操作する。\n\n"
            "目的: 工程別モデル、従量課金の週予算、Code ModeとClaudeの週の利用枠の取り置きを一時的に上書きする。\n"
            "利用場面: 緊急時の追加課金接続などを一時的に指定するとき。\n"
            "対象と出力: ローカルの単一の上書き集合を操作する。"
            "期限はclaude_weekly_reserveだけが単独で、ほかのキーは共通。"
            "通常設定は保存し直さない。\n"
            "前提: set、clear、showを指定する。\n"
            "復元・後始末: clearで解除する。"
            "期限後は最新の通常設定へ戻る。"
        ),
        "epilog": "実行例:\n\n  atk config temporary show\n  atk config temporary clear",
    },
    "atk config temporary set": {
        "summary": "1つの一時設定を変更する",
        "description": (
            "1つの一時設定を変更する。\n\n"
            "目的: KEYをVALUEで一時指定する。\n"
            "利用場面: 通常設定を保ったまま次の起動へ別の値を適用するとき。\n"
            "対象と出力: このホストだけの上書き集合へ追加する。"
            "共有設定は変えない。"
            "--untilは、claude_weekly_reserveではその解除だけの期限に、ほかのキーではclaude_weekly_reserveを除く集合全体の期限になる。"
            "保存値と期限を表示する。"
            "--json、エージェント環境、標準出力が端末でない場合は保存値と実効値をJSONで返す。"
            "稼働中のターンは切り替えない。\n"
            "前提: claude_weekly_reserve は off と次回のリセット時刻を示す --until を指定する。"
            "ほかの値は通常設定と同じ書式。"
            "期限は時差付きISO 8601で指定する。"
            "工程別モデルには`execute_models`など複数形のキーを使う。\n"
            "復元・後始末: temporary clearで解除する。"
            "期限を省略できるキーは省略時に明示解除まで維持する。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk config temporary set codex_payg_weekly_budget_usd 0\n"
            "  atk config temporary set claude_code_mode false --until 2030-01-01T12:00:00+09:00"
        ),
    },
    "atk config temporary clear": {
        "summary": "キーの一時指定、またはすべての一時指定を解除する",
        "description": (
            "キーの一時指定、またはすべての一時指定を解除する。\n\n"
            "目的: 通常設定の適用へ戻す。\n"
            "利用場面: 緊急運用や一時的な変更を終えるとき。\n"
            "対象と出力: 指定したキーの一時値を除き、キーを省略した場合はすべて除く。"
            "保存値と期限を表示する。"
            "--json、エージェント環境、標準出力が端末でない場合は保存値と実効値をJSONで返す。"
            "通常設定は変更しない。\n"
            "前提: なし。\n"
            "復元・後始末: 再指定にはtemporary setを使う。"
        ),
        "epilog": "実行例:\n\n  atk config temporary clear",
    },
    "atk config temporary show": {
        "summary": "一時指定と適用期限を表示する",
        "description": (
            "一時指定と適用期限を表示する。\n\n"
            "目的: 保存値と期限・実効値を確認する。\n"
            "利用場面: 通常設定との違いや期限切れを確かめるとき。\n"
            "対象と出力: ローカルの一時指定と期限を表示する。"
            "JSONの`until`はclaude_weekly_reserveを除く一時指定の期限、`claude_weekly_reserve_until`はその解除の期限である。"
            "--json、エージェント環境、標準出力が端末でない場合はJSONで返す。\n"
            "前提: なし。\n"
            "復元・後始末: 読取だけのため不要。"
        ),
        "epilog": "実行例:\n\n  atk config temporary show",
    },
    "atk config": {
        "summary": "XDG関連パス・モデル設定・公開担当を確認・変更する",
        "description": (
            "XDG関連パスと設定を確認・変更する。\n\n"
            "目的: 設定、状態、データの各ディレクトリ、private-notesの解決結果と変更できる設定を確認し、変更できる設定を更新する。"
            "サブコマンドを省略した場合はshowと同じ動作をする。"
            "実装はexecute、オーケストレーターはorchestrate、レビューはreview、執筆はwrite。"
            "実装の候補順は`atk config set execute_models`で共有する。"
            "このホストだけで候補列を一時的に置き換えるには`atk config temporary set execute_models`を使う。"
            "現在の候補は`atk config usage`で確認する。\n"
            "利用場面: 接続・予算・許可などの設定を切り替えるとき。"
            "コマンドが参照するパスを確認するとき。\n"
            "対象と出力: サブコマンドを省略した場合はshowと同じく、設定ファイルと環境変数から解決した値を標準出力へ書く。\n"
            "前提: 設定ファイルはXDGの設定ディレクトリ配下に置く。"
            "環境変数`AGENT_TOOLKIT_STORAGE_ROOT`を指定すると、設定・状態・データ・キャッシュ・private-notesをすべてその絶対パスの配下へ置く（`AGENT_TOOLKIT_PRIVATE_NOTES`の指定が優先する）。"
            "存在しない場合は各設定の初期値を表示する。"
            "設定ファイルにある知らないキー（廃止したキーを含む）は無視する。\n"
            "復元・後始末: `set`で変更した値は`set`で元の値へ戻す。"
        ),
        "epilog": f"実行例:\n\n  atk config show\n  atk config get private_notes\n\n{CONNECTION_GUIDE_NOTICE}",
    },
    "atk config show": {
        "summary": "XDG関連パスと設定を一覧表示する",
        "description": (
            "XDG関連パスと設定を一覧表示する。\n\n"
            "目的: XDG関連パス、Claude・Codexの接続・予算・利用許可などを`<キー> <値>`で1キー1行ずつ表示する。"
            "各キーの受理値と初期値は`atk config set --help`に示す。"
            "工程別のモデル候補は`execute_models`などで期間配分の判断を上書きできる。"
            "現在の候補は`atk config usage`に示す。"
            "利用上限での待機と週の利用枠の取り置きは設定キーではなく期間配分の上限の方針で決まり、`atk config usage`に示す。\n"
            "利用場面: 現在の設定値を確認するとき。"
            "サブコマンドを省略した場合も同じ動作をする。"
            "キーを付けると`atk config get`と同じくその値だけを出す。\n"
            "対象と出力: 設定ファイルと環境変数を読み取り、標準出力へ一覧を書く。"
            "通信や設定の書き換えは行わない。"
            "端末で表示する場合、このホストで最後にCodexの委譲を起動したときの速度の判定と時刻を標準エラーに表示する。\n"
            "前提: 設定ファイルが未作成の場合も各設定の初期値を表示する。"
            "系列名の解決は委譲の起動時に行う。\n"
            "復元・後始末: 読み取り専用のため不要。"
        ),
        "epilog": "実行例:\n\n  atk config show",
    },
    "atk config get": {
        "summary": "1件以上の設定値を取得する",
        "description": (
            "1件以上の設定値を取得する。\n\n"
            "目的: 指定した設定キーの値を指定順に1行ずつ出力する。"
            "工程別モデルの上書きは複数形（`execute_models`など）で、未設定なら空行を返す。"
            "単数形（`execute_model`など）は、その工程の現在の候補列（系列名を含む）を返す。"
            "実装（execute）などの出所は `atk config usage`、このホストの一時指定の期限は `atk config temporary show` で確認する。\n"
            "利用場面: シェルから`private_notes`などの解決値または工程の現在の候補列を取得するとき。\n"
            "対象と出力: 設定ファイルと環境変数を読み取り、標準出力へ値だけを書く。"
            "未知のキーは終了コード2で理由を示す。\n"
            "前提: KEYは`atk config show`が出力するキーと同じ名前で指定する。"
            "系列名の解決は委譲の起動時に行う。\n"
            "復元・後始末: 読み取り専用のため不要。\n"
            "`--account codex:<識別子>|current`を付けると、アカウントごとの値を持てるキーについて、そのアカウントの実効値を返す。"
            "付けない場合、アカウントごとの値を持つキーはこのホストで直近に観測したアカウントの実効値を返す。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk config get private_notes\n"
            "  atk config get write_models execute_models\n\n"
            "  execute_modelsだけが未設定なら、1行目はwrite_modelsの値、2行目はexecute_modelsの空行です。\n"
            "  末尾の空行が見分けにくいときは、atk config get execute_models で単独の値を確認できます。"
        ),
    },
    "atk config approval-request": {
        "summary": "接続・課金の設定の変更をユーザーに承認してもらうUWIを出す",
        "description": (
            "接続・課金の設定の変更をユーザーに承認してもらうUWIを出す。\n\n"
            "目的: 確認に答える人がいない実行（agents_serverの担当、Codex）でも、ユーザーが承認した接続・課金の設定と一時指定の変更だけを実行できるようにする。"
            "工程別のモデルは期間配分の判断が許可の範囲で選ぶため、承認の対象にしない。\n"
            "利用場面: `atk config set`の保護対象のキー、`temporary set`・`temporary clear`（claude_weekly_reserveを次回リセットまで外す操作とその解除を除く）、保護対象の`update`を、確認に答える人がいない実行で行う前（`atk config`に断られてからでも、承認が要ると分かった時点で先に出してもよい）。\n"
            "対象と出力: `--`に続く`atk config`の引数（`update`は標準入力の操作のJSON）と`--reason`から、固定の雛形で本文を組み立て、選択肢「許可する」「許可しない」の質問のUWIをprivate-notesへ保存する。"
            "本文は実行するコマンド、変わるキーの現在の実効値と変更後、期限、理由を示す。"
            "保存したファイル名と、回答後に実行するコマンドを標準出力へ書く。"
            "ユーザーが「許可する」と回答すると、中身（サブコマンド、キー、値、期限、操作）が一致する変更を`--scope`の回数まで`atk config`が確認なしで保存する。\n"
            "前提: 承認の要らない操作と解析できない引数は終了コード2で拒否する。\n"
            "復元・後始末: 不要になったUWIは`atk wi reject`で終える。"
            "回数を使い終えた承認は再び使えない。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk config approval-request --reason '締切前の修正に従量課金を使う' -- temporary set codex_payg_weekly_budget_usd 30 --until 2030-01-01T12:00:00+09:00\n"
            "  atk config approval-request --reason 'Claudeの従量課金の週予算を決める' -- set claude_payg_weekly_budget_usd 50"
        ),
    },
    "atk config snapshot": {
        "summary": "設定画面の取得に使う設定一覧をJSONで出力する。",
        "description": (
            "設定の保存値・実効値と編集情報を取得する。\n\n"
            "目的: 設定画面の表示データを取得する。\n"
            "利用場面: SSH先の設定取得を診断するとき。\n"
            "対象と出力: 実行先の設定と編集情報を標準出力へJSONで書く。\n"
            "前提: SSH先でatkを起動できること。\n"
            "復元・後始末: 通常の読取では不要。"
        ),
        "epilog": "実行例:\n\n  atk config snapshot",
    },
    "atk config update": {
        "summary": "設定画面から受け取った設定操作を適用する。",
        "description": (
            "設定画面の操作を反映する。\n\n"
            "目的: 設定画面から受け取った操作を実行する。\n"
            "利用場面: SSH先の設定を保存するとき。"
            "手で値を変更するときはsetなどを使う。\n"
            "対象と出力: 実行先の設定を変更し、結果を標準出力に書く。"
            "保存できれば、一時指定・環境変数が優先して実効値が指定値にならないときも成功で終わり、優先元を結果に添える。\n"
            "前提: 設定操作を表すUTF-8のJSONオブジェクト1件を標準入力へ渡す。\n"
            "復元・後始末: 保存値は以前の値に再設定する。"
            "一時設定はconfig temporary clearで解除する。"
        ),
        "epilog": "実行例:\n\n  atk config update",
    },
    "atk config set": {
        "summary": "変更可能な設定値を更新する",
        "description": (
            "変更可能な設定値を更新する。\n\n"
            "目的: 変更できる設定値を更新して設定ファイルへ保存する。\n"
            "利用場面: Claude・Codexの接続認証・従量課金週次予算・Code Mode・Codexのリセット権の自動使用、`atk serve`の待受と接続先を切り替えるとき。\n"
            "対象と出力: Code Modeなどの共有キーはprivate-notesの`atk-config.json`へ保存する。"
            "private-notesがない場合とホスト固有キー（接続先・資格情報、`serve_port`など）は`config.json`へ保存する。"
            "従量課金の週次予算は、アカウント名（`claude_payg_account`など）のある端末では同じ名前の端末で共有する1つの値として、ない端末では`config.json`へ保存する。"
            "アカウントごとの設定（`codex_auto_reset`）は`--account`を付けたときだけ保存し、付けない指定は拒否する。"
            "指定値が実効値にならない場合は優先元を示して終了2で返す。"
            "ホストだけ一時的に変えるには`atk config temporary`を使う。\n"
            "工程別モデル:\n"
            "  orchestrate_models、execute_models、review_models、review_fast_models、chores_models、chores_fast_models、write_models。\n"
            "  実装はexecute_models、日本語の書き直しはwrite_modelsを使う。"
            "全工程の候補順を共有する。"
            "執筆とホスト別の一時指定は単独の候補でもよく、それ以外はclaudeとcodexを各1つ以上含める。"
            "執筆の指定候補がすべて使えないときは委譲元が書く。"
            "許可と予算は変えない。"
            "試す順にASCIIカンマで区切る。\n"
            "  claude・codex・agyは <engine>:<model>[/<effort>]、OpenCodeは opencode:<provider>/<model>[@<effort>]（orchestrate_modelsでは不可）。"
            "省略時はmedium。"
            "非対応なら列全体を保存せず使える値を示す。"
            "確認できなければ警告して保存する。\n"
            "  設定: atk config set execute_models claude:sonnet/low,codex:astra/medium\n"
            "  確認: atk config get execute_models（現在の候補は atk config usage）\n"
            "  解除: atk config set execute_models --clear\n"
            "  単数形のキーは終了2で移行先を案内する。\n\n"
            "前提: KEYは変更できるキー。"
            "支払い区分はサブスクリプション・クレジット・従量課金（`payg`）の3つで、サブスクリプションはログイン、クレジットは専用接続の設定、従量課金は接続と週予算で決める。"
            "従量課金の許可と週次上限はClaude用の`claude_payg_weekly_budget_usd`、Codex用の`codex_payg_weekly_budget_usd`、Gemini用の`gemini_payg_weekly_budget_usd`（いずれも初期値`0`、数値USD、または`unlimited`。"
            "それぞれの製品の今週の使用額だけと比べる）で制御する。"
            "利用上限での待機と、ユーザーの手動利用のために委譲で使い残す週の利用枠の取り置きは、設定キーではなく期間配分の判断が製品ごとに決める（判断がない間、Claudeは5時間枠・週次の上限で許可した同じClaudeの別の接続へ移り、移れなければ解除を待ち、週の利用枠を取り置かない（従量課金の週予算の残りがなく、使用率が週の経過の割合を超えている間は、process-loopの新しい作業をClaudeで始めない。"
            "今止めているかは`atk config usage`で確かめる）。"
            "Codexは5時間枠の上限だけ待って取り置かない。"
            "旧キー`claude_worker_quota_guard`・`claude_worker_quota_margin_percent`・`claude_usage_limit_wait`・`codex_worker_quota_guard`・`codex_worker_quota_margin_percent`・`codex_usage_limit_wait`は廃止し、保存済みの値は読まない）。"
            "`codex_auto_reset`（初期値`false`、アカウントごとの設定）はONのアカウントでCodexの週の利用枠を取り置かず、週次の利用上限に届いたときにリセット権があれば1回使って続けるかを制御する（期間配分の見直しが温存を選んだ週の期間は使わない）。"
            "`claude_code_mode`（初期値`true`）は対話Claude CodeのCode Modeを制御する。"
            "`codex_credits_provider`と`codex_payg_provider`はCodexの`config.toml`に定義したプロバイダーID 1つを受理し、初期値は空（`codex_payg_provider`は`openai`も可。"
            "`codex_credits_provider`は`openai`および`codex_payg_provider`と同値は不可）。"
            "切替の規則と条件ごとの設定例はガイドに示す（URLは末尾を参照）。"
            "`serve_host`は待受ホスト、`serve_port`は1〜65535の待受ポート（初期値はLinux等28766、Windows28876）、`serve_encrypted_transport`はアプリケーション層の暗号化の有効・無効（true・false、初期値false）、`serve_auth`は登録したパスキーでログインした人だけに画面を使わせるか（true・false、初期値false）、`remote_hosts`はSSH接続先名のJSON文字列配列を受理し、`atk serve`の次回起動から反映する（`serve_auth`と、設定・利用枠の画面が読む`remote_hosts`は、起動し直さなくても反映する）。"
            "`serve_auth`を`true`にするには、先に`atk serve`の設定画面でパスキーを登録する。"
            "保存すると、登録済みのパスキーを表示する。"
            "画面を開けなくなったら、そのホストで`atk config set serve_auth false`を実行する。\n"
            "既定値と固定: 既定値と同じ値を指定するとキーを保存せず（保存済みの値は消す）、以後も既定値に従う（既定値が変われば新しい既定値で動く）。"
            "週次の作業の設定（`weekly_*_auto_start`と`weekly_research_x_api`）だけは、既定値と同じ値も保存する（`--clear`は既定値を保存する）。"
            "既定値と異なる値を指定すると、その値に固定する。"
            "アカウントごとの設定と表を持つ設定（`repositories`・`account_settings`）は対象外とする。"
            "従量課金アカウント名のある端末の週次予算では、0の指定も`--clear`も共有の値を0にし、同じ名前の全端末に及ぶ。\n"
            "復元・後始末: 週次予算のその場合を除き、`--clear`で保存値（共有設定を含む）を消し、既定値に従う状態へ戻す。"
            "元の値へ戻す場合は同じコマンドで以前の値を設定する。"
            "CodexのプロバイダーIDは空文字列を設定して解除する。\n"
            "`--account codex:<識別子>|current`は、`codex_auto_reset`を、共有設定の`account_settings`の表のアカウントの行へ書く。"
            "`current`はそのキーのエンジンで直近に観測したアカウントを指す。"
            "`--account`と`--clear`でその行のキーを消し、既定値へ戻す（`--account`を付けない`--clear`は端末の保存値を消す）。"
            "行のないアカウントと識別できないアカウントは既定値を使う。"
            "このキーは端末の値として保存せず、atk serveの設定画面でも変更できる。"
            "環境変数と一時指定は行より優先する。"
            "`account_settings`を直接書き換える操作もユーザーの指示があるときだけ行う。\n"
            "repositoriesは識別子をキーとするJSON mapで、edit（allow/awi/deny、必須）・path（任意）・process_loop（真偽、省略時false）・platforms（linux/windowsの配列、省略時は両方）を持つ。"
            "全体setにもreposと同じ検証を適用する。"
        ),
        "epilog": (
            f"gemini_credits_api_key: {env_values.GEMINI_NOTICE}\n\n"
            "実行例:\n\n"
            "  atk config set codex_payg_weekly_budget_usd 30\n"
            "  atk config set claude_code_mode false\n"
            "  atk config set agents_concurrency --clear\n\n"
            f"{CONNECTION_GUIDE_NOTICE}"
        ),
    },
    "atk config add": {
        "summary": "配列設定へ要素を1件追加する",
        "description": (
            "配列設定へ要素を1件追加する。\n\n"
            "目的: 配列全体を指定せずVALUEを追加する。\n"
            "利用場面: SSH接続先名を1件追加するとき。\n"
            "対象と出力: config.jsonへ保存する。"
            "既存の要素なら変更せず成功する。\n"
            "前提: 現在の配列設定はremote_hosts。"
            "配列以外はsetを案内して終了2。\n"
            "復元・後始末: removeで要素を削除できる。"
        ),
        "epilog": "実行例:\n\n  atk config add remote_hosts remote-host",
    },
    "atk config remove": {
        "summary": "配列設定から要素を1件削除する",
        "description": (
            "配列設定から要素を1件削除する。\n\n"
            "目的: 配列全体を指定せずVALUEを削除する。\n"
            "利用場面: SSH接続先名を1件外すとき。\n"
            "対象と出力: config.jsonへ保存する。"
            "不在なら現在の一覧を示して終了2。\n"
            "前提: JSON文字列配列の設定を指定する。"
            "配列以外はsetを案内して終了2。\n"
            "復元・後始末: addで要素を戻せる。"
        ),
        "epilog": "実行例:\n\n  atk config remove remote_hosts remote-host",
    },
    "atk config repos": {
        "summary": "リポジトリの編集可否とprocess-loop対象・検証OS・ブランチ・公開担当を管理する",
        "description": (
            "リポジトリの扱いを管理する。\n\n"
            "目的: repositoriesのJSON mapと公開担当を管理する。"
            "公開担当はprivate-notesのatk-repository-publishersに別途保存する。\n"
            "利用場面: 公開担当（set --publisher）を変更するとき。"
            "編集可否、process-loop対象、検証OS、継続して作業が入るブランチを登録するとき。\n"
            "対象と出力: private-notesがある場合、pathとprocess_loop以外の属性は全端末で共通の共有設定（private-notesのatk-config.json）へ、pathとprocess_loopはこの端末のconfig.jsonへ保存する。"
            "この端末のconfig.jsonに残る共通の属性は、次のatkの実行で共有設定へ自動で移す。"
            "共有設定に同じ登録があって値が違うときは、他の端末が使っている共有の値を残し、この端末の値は使わない。"
            "使わなかった値の記録は14日間、repos listと設定画面の該当する登録に表示する。\n"
            "前提: 識別子はoriginの正規化URL、originなしは元リポジトリの絶対パス。"
            "worktreeも同じ扱いとなる。"
            "未登録は編集不可。\n"
            "復元・後始末: setで以前の属性へ戻し、removeで登録を削除できる。"
        ),
        "epilog": "実行例:\n\n  atk config repos list\n  atk config repos add example.org/team/repo --edit awi",
    },
    "atk config repos add": {
        "summary": "未登録リポジトリを追加する",
        "description": (
            "未登録リポジトリを追加する。\n\n"
            "目的: REPOを--edit allow|awi|denyで登録する。\n"
            "利用場面: 編集可否を初めて設定するとき。\n"
            "対象と出力: private-notesがある場合、pathとprocess_loop以外の属性は共有設定（private-notesのatk-config.json）へ、pathとprocess_loopはこの端末のconfig.jsonへ保存する。"
            "private-notesのない端末とoriginのないリポジトリでは、すべての属性をこの端末のconfig.jsonへ保存する。\n"
            "前提: クローンのないURLも登録できる。"
            "ローカルパスならoriginを解決する。"
            "pathは任意だがprocess-loop対象では同じリポジトリの実在するworktreeが必要。"
            "platformsはlinux,windowsのカンマ区切りで、省略時は両方を対象とする。"
            "--branchesはoriginに実在するブランチ名のカンマ区切りで、--default-branch（ブランチを省略したWIの宛先）が必要。"
            "--merge-fromは<取り込む側>=<取り込み元>で、取り込む側のリリース前に取り込み元のマージを求める。"
            "ブランチの登録にはpathが必要。"
            "ブランチごとにWIの宛先とprocess-loopの処理対象が分かれる。\n"
            "復元・後始末: repos removeで登録を削除できる。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk config repos add <リポジトリのパス> --edit allow --process-loop --platforms windows\n"
            "  atk config repos add <リポジトリのパス> --edit allow --process-loop --branches release-1.x,main --default-branch main --merge-from main=release-1.x"
        ),
    },
    "atk config repos set": {
        "summary": "登録済みリポジトリの指定属性を変更する",
        "description": (
            "登録済みリポジトリの属性を変更する。\n\n"
            "目的: 指定した属性だけを更新して他の属性を保持する。"
            "公開担当は--publisher hereでこの場所、--publisher USER@HOSTでremote_hostsの照会で特定できた場所へ移す。"
            "エージェントはユーザーの指示がある場合だけ--user-instructionを付ける。\n"
            "利用場面: 編集可否・ローカルパス・検証OS・ブランチを変えるとき。\n"
            "対象と出力: private-notesがある場合、パスとprocess_loop以外の属性は共有設定へ、パスとprocess_loopはこの端末のconfig.jsonへ保存する。"
            "端末側だけに残る共通の属性は、変更のときに共有設定へ移す。"
            "別の端末で登録済みのリポジトリは--pathだけでこの端末のクローンを関連付ける。"
            "パスはcwd起点の絶対パスへ正規化し、originが登録と違うクローンは拒否する。\n"
            "前提: 登録済みの識別子を指定する。"
            "--no-process-loopで対象から外す。"
            '--branches ""でブランチの登録（default_branchのブランチと取り込み元を含む）を外す。'
            "登録から外したブランチを宛先に持つWIはblocked_reason=branch-unregisteredで着手不能になる。\n"
            "復元・後始末: 同じ操作で以前の値を設定できる。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk config repos set example.org/team/repo --edit deny --no-process-loop\n"
            "  atk config repos set example.org/team/repo --path <リポジトリのパス>"
        ),
    },
    "atk config repos remove": {
        "summary": "リポジトリ登録を削除する",
        "description": (
            "リポジトリ登録を削除する。\n\n"
            "目的: 未登録時の扱い（編集不可）へ戻す。\n"
            "利用場面: リポジトリを登録対象から外すとき。\n"
            "対象と出力: config.jsonの登録を削除する。"
            "ほかの端末と共有するリポジトリでは、private-notesの共有設定（atk-config.json）の登録と短縮名も削除し、全部の端末に及ぶ。"
            "不在は終了2。\n"
            "前提: 登録済みの識別子を指定する。\n"
            "復元・後始末: repos addで登録を戻せる。"
        ),
        "epilog": "実行例:\n\n  atk config repos remove example.org/team/repo",
    },
    "atk config repos list": {
        "summary": "リポジトリの登録内容を一覧表示する",
        "description": (
            "リポジトリの登録内容を一覧表示する。\n\n"
            "目的: edit・path・process_loop・platformsと、ブランチを登録したリポジトリのbranches・default_branch・merge_fromを確認する。\n"
            "利用場面: 編集や設定変更の前に扱いを確認するとき。\n"
            "対象と出力: 人の端末では編集可否・process-loopの対象か・検証OSと登録属性を表示する。"
            "公開担当がある場合は端末とJSONの両方にpublisherを表示する。"
            "--json、エージェント環境、標準出力が端末でない場合は従来のJSON mapを返す。\n"
            "前提: 登録がなければその旨を表示する（JSONでは空のmap）。\n"
            "復元・後始末: 一覧表示だけなら不要。"
        ),
        "epilog": "実行例:\n\n  atk config repos list",
    },
}
