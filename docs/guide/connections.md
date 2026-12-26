# 接続と費用

## 接続の使い分け

対象は、エージェントが起動する委譲先・process-loop・`atk run-skill`である。
自分で開いたClaude CodeとCodexは、ログインした接続のまま動く。
Xの認証（`x_api_env`）は、[外部情報の調査でXを読む](settings.md#外部情報の調査でxを読む)手順で登録する。

```mermaid
flowchart TD
    start["新しい作業"] --> credits["登録したAPIクレジット（委譲先だけ・前払いの残高から引かれる）"]
    credits -->|"使えない"| sub["サブスクリプション（追加の料金なし）"]
    sub -->|"全候補のモデルで使えない"| payg["従量課金API（週予算が残る時だけ・使った分の請求）"]
    payg -->|"週予算なし"| stop["解除を待つか、起動を止めて理由を表示する"]
```

Claude・Codex・Geminiとも同じ順で、クレジットを使い切ると、同じモデルの仕事がサブスクリプションの枠で続く。
エージェントは、週予算の範囲で従量課金を先に選ぶことがある。
従量課金を使わせない製品は、週予算を`0`（初期値）にする。

| 種類 | Claude | Codex |
| --- | --- | --- |
| サブスクリプション | `claude auth login` | `codex login` |
| APIクレジット | `claude_credits_env` | `codex_credits_provider` |
| 従量課金API | `claude_payg_env`と`claude_payg_weekly_budget_usd` | `codex_payg_provider`と`codex_payg_weekly_budget_usd` |

週予算は米ドルで指定し、`0`が禁止、数値が上限、`unlimited`が無制限を表す。
日曜0時（日本時間）からの推定使用額が上限に達すると、新しい起動を止める。
クレジットは登録すると使われ、登録を消すと止まる。

## 接続を登録する

キーと接続先は端末ごとに保存する。

### Claude

[Claude ConsoleのAPI keys](https://platform.claude.com/settings/keys)でキーを作り、「設定」の「接続・資格情報」を開く。
`claude_credits_env`か`claude_payg_env`に、1行1つの`KEY=VALUE`で書く。

```dotenv
ANTHROPIC_API_KEY=YOUR_API_KEY
```

別の接続先では`ANTHROPIC_BASE_URL`と`ANTHROPIC_AUTH_TOKEN`を使う。
両方のキーを書くと`ANTHROPIC_AUTH_TOKEN`が使われる。
画面では値が`[REDACTED]`と出る。
そのまま保存すると元の値が残り、行を消すと変数が消える。

### Codex

[API接続を登録する](codex.md#api接続を登録する)の手順で登録する。

## 設定例

### サブスクリプションだけ使う

```bash
atk config set claude_credits_env ''
atk config set codex_credits_provider ''
atk config set gemini_credits_api_key --clear
atk config set gemini_payg_weekly_budget_usd 0
atk config set claude_payg_weekly_budget_usd 0
atk config set codex_payg_weekly_budget_usd 0
```

### サブスクリプションとAPIクレジットを使う（私用など）

```bash
atk config set codex_credits_provider my-credits
atk config set claude_payg_weekly_budget_usd 0
atk config set codex_payg_weekly_budget_usd 0
```

Claudeのクレジットは画面で`claude_credits_env`に登録する。

### 週予算の範囲で従量課金も使う（仕事など。Codexだけ週20ドル）

```bash
atk config set codex_payg_provider my-payg
atk config set claude_payg_weekly_budget_usd 0
atk config set codex_payg_weekly_budget_usd 20
```

## 週予算を複数の端末で合算する

同じ従量課金アカウントを使う各端末で、`claude_payg_account`・`codex_payg_account`・`gemini_payg_account`に同じ名前を入れ、`remote_hosts`に互いを登録する。
各端末の使用額を合計して1つの週予算と比べる。

名前を付けた後は、1台で週予算を変えると同じ名前の全端末の値が変わる。
1台だけ変えたい時は、先に`atk config set claude_payg_account ''`で名前を外す。
端末ごとの値が違う間（一時指定した端末がある時など）は、一番小さい値で判定する。

## 起動ごとに接続を選ぶ

`opus`・`sonnet`・`fable`と`sol`・`astra`・`terra`に、`--subscription`・`--payg`・`--credits`のどれかを付ける。
指定した接続はその会話の委譲先にも引き継ぎ、使えない時は理由を出して止まる。

Claudeの`--credits`は`opus --credits -p '依頼'`のような非対話の起動で使う。
`--payg`も週予算の範囲で動く。

## 従量課金を一時的に許可する

一時的に週予算を変えるには、次のコマンドを使う（Codexは`codex_payg_weekly_budget_usd`）。

```sh
atk config temporary set claude_payg_weekly_budget_usd unlimited --until 2030-01-01T12:00:00+09:00
atk config temporary show
atk config temporary clear claude_payg_weekly_budget_usd
```

`--until`を省くと、`clear`するまで続く。
期限は`claude_weekly_reserve`を除く一時指定で共通なので、後から別の項目を一時指定する時も、同じ`--until`を付ける。
同じ従量課金アカウント名の端末がある時は、一番小さい値で判定するため、全端末で指定するか設定画面でアカウントの週予算を変える。

## Gemini APIを使う

Antigravity CLIの委譲先で使う。
Google Developer Programの特典を使う手順は次のとおりである。

1. [Google Developer Program](https://developers.google.com/profile/help/faq)の特典を有効にし、請求先に適用する
2. 請求先を[前払い（Prepay）](https://aistudio.google.com/docs/billing)にし、5ドル以上を入金して、自動チャージを無効にする。
   後払いのキーを登録すると、請求が上限なく増える
3. その請求先のプロジェクトでAI Studioのキーを作り、1つの端末だけで`gemini_credits_api_key`に登録する
4. 特典が尽きると前払いの残高を使う。
   残高が尽きるとサブスクリプションの枠に移り、入金すれば6時間以内に再び使われる

この特典は、サブスクリプションの枠より先に使われる。
同時に使うのは1つの委譲先だけで、ほかの委譲先はサブスクリプションの枠で動く。
従量課金は、別のキーを`gemini_payg_api_key`に登録し、`gemini_payg_weekly_budget_usd`で週予算を決める。
特典と前払いの分は週予算に含めない。
やめる時は、キーの欄を空にして保存する。

## 困った時

### 使える接続がないと出て始まらない

表示されたキー名の設定を直す。
接続は`atk config show`、工程ごとの候補と外れた理由は`atk config usage`で見る。

### 「枯渇時の課金先が不明」としてCodexが候補から外れる

`atk config usage --refresh`を実行する。

### CodexをAPIキーでログインしている

`codex_payg_provider`に`openai`を設定し、週予算を決める。

### 利用枠の画面でGeminiの週予算の欄に理由が出る

単価か使用量を確かめられず、従量課金を止めている。
