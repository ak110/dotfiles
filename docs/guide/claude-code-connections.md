# agent-toolkitの接続設定

Claudeの認証とCodexの認証の所在は、`atk serve`の「設定」→「接続・資格情報」で変更する。
従量課金の週次上限は[利用枠画面から変更する](claude-code-settings.md#設定の共有)。
接続の使用順は役割ごとに固定で、ユーザーは並べ替えられない。

接続の準備と切替条件を扱う。
保存するコマンドは[接続の設定例](claude-code-connection-examples.md)を参照。

## 起動ごとに接続を指定する

`opus`・`sonnet`・`fable` と `sol`・`astra`・`terra` では `--subscription`、`--payg`、`--credits` のうち1つで接続を選ぶ。
たとえば `opus --subscription` から `agents_server` で委譲すると、子・孫ともにClaudeのサブスクリプション接続だけを使う。
指定した接続が使えない場合は、理由を表示して起動せず、別の製品や接続には切り替えない。
`--payg` を指定しても、週次予算が0か上限に達していれば起動しない。

- Claudeの月次APIクレジットは、`opus --credits -p '依頼'` のような非対話起動とAgent SDKの委譲で使う。
  対話起動には適用しない。
- Codexの `--credits` を使う前に、専用のAPI認証を定義した `model_providers` のIDを `atk config set codex_explicit_credits_provider <ID>` で設定する。
  サブスクリプション・従量課金と同じproviderは指定できない。
  自動選択ではこの専用接続を使わない。
- Codexの `--subscription` はChatGPTログインを指定する。
  ChatGPTアカウント内でのプラン枠と購入済み利用クレジットの優先順は、OpenAI側のアカウント設定と契約に従う。
  Codexの `--credits` が指定する専用API接続とは別である。

## 接続の使い分け

設定画面では、共有する設定を項目内の「共通」の入力欄で編集する。
ホストごとの設定は、項目を開くと全ホストの入力欄が並び、まとめて保存できる。

従量課金の製品ごとの週次上限（`claude_payg_weekly_budget_usd`・`codex_payg_weekly_budget_usd`）とCodexのprovider ID（`codex_payg_provider`）は、端末ごとに設定する。
端末ごとにアカウントと契約が異なるためで、同じprivate-notesを同期する環境でも共有しない。
利用上限の待機方針は共有する。
provider IDの定義と認証は各端末の`config.toml`と環境変数に置く。
設定したIDがその端末の`config.toml`に無い場合は、「設定」に端末名・キーとともに警告が出る。
共有設定ファイルの場所は`atk config show`の標準エラーで確認できる。
特定のホストだけ変えるには`atk config temporary`か環境変数を使う。

`agents_server`の委譲先と、`atk wi process-loop`・all-reposの統括担当（オーケストレーター）は、Claude・Codexのそれぞれで次の3種類の接続を役割ごとの固定の順序で使い分ける。
`atk run-skill`のClaude起動も統括担当の使用順を使う。
ユーザーが直接起動するClaude Code・Codex、組み込みのサブエージェント、Codexの`atk run-skill`は対象外である。

| 種別 | 接続 | 用意するもの |
| --- | --- | --- |
| `subscription` | サブスクリプション（ClaudeのPro・Max、ChatGPTのプラン） | Claudeは`claude auth login`、Codexは`codex login`によるChatGPTログイン |
| `credits` | 有限のAPIクレジット（Claudeのみ。Codexではクレジットを自動で使わない） | 対象端末の`claude_credits_env`へ保存するAPI接続の環境変数 |
| `payg` | 従量課金API | Claudeは`credits`と同じ形式で対象端末の`claude_payg_env`へ接続先とキーを保存する。Codexは`config.toml`のprovider定義 |

Claudeの認証には[種別ごとの環境変数](#認証の用意)を用意する。
画面を開けない場合は`atk config set <キー> <値>`で保存する。

| キー | 内容 | 初期値 |
| --- | --- | --- |
| `codex_payg_provider` | Codexの`config.toml`の`model_providers`に定義したprovider ID（`openai`も指定できる） | 空 |
| `claude_credits_env`・`claude_payg_env` | Claudeの有限クレジット・従量課金APIの環境変数（KEY=VALUE） | 空 |
| `claude_payg_weekly_budget_usd`・`codex_payg_weekly_budget_usd` | 製品ごとの従量課金APIの週次上限（USD。`0`で禁止、数値で週次上限、`unlimited`で無制限）。それぞれの製品の使用額だけと比べる | `0` |

接続の使用順は役割別の固定規約とする（認証を設定していない種別は自動で除く）。

- 委譲先と`orchestrate_model`: 1巡目で全モデル候補のサブスクリプション（Claude委譲先は`credits`→`subscription`、agyは自身の認証）を順に試し、どの候補も起動できない時だけ2巡目で予算内の`payg`を使う。
- Claudeの`cli_model`（`atk wi process-loop`の統括CLI）: サブスクリプションを優先する。
  次の作業の区切りまでにサブスクリプションの枠が尽きる見込みか、既に上限に達した場合は、週予算内の従量課金を優先する。
  稼働中に枠が尽きると見込まれたときや、従量課金が週予算の上限に達したときは、進行中の操作を終えたところで統括が交代し、利用できる接続を選ぶ。
  `--cli-subscription`を指定すると従量課金は使わない。
- Codexの`cli_model`: 従量課金の週次予算が無制限、残額が半分以上、またはサブスクリプションの週間枠の使用率が90%以上の場合、週予算内の従量課金を優先する。

従量課金は、その製品の週次上限（`claude_payg_weekly_budget_usd`・`codex_payg_weekly_budget_usd`）へ正の数値または`unlimited`を設定した環境だけで使う。
その製品の今週（月曜0:00 JST起点）の推定使用額が上限に達すると、新規の`payg`起動とフォールバックを自動で抑止する。

- エンジンごとのAPI接続のキーをどちらも設定していない場合は、親の環境変数と通常の認証（ClaudeはAPIキー・Bedrock・Vertexなど、Codexは`config.toml`の通常設定）をそのまま使い、別の接続へ切り替えない。
  API接続のキーは、Claudeでは`claude_credits_env`・`claude_payg_env`、Codexでは`codex_payg_provider`である。
- 接続を設定していて、ある役割で使える接続が1つも無い場合は、原因と設定方法を表示して起動を止める。
- 認証の値が空の種別は候補から除く。
  値を設定したのに読めないか、認証・接続方式の変数が無い場合は、キー名と修正方法を表示して候補から除く。
- [APIクレジット](https://platform.claude.com/docs/en/about-claude/api-credits-for-subscribers)はClaude APIとAgent SDKを対象とし、Claude Codeを対象外とする。
  そのため`claude` CLIで起動するClaudeの統括担当（`atk wi process-loop`・`atk run-skill`）は`credits`を候補から除く。
  Agent SDKで起動する`agents_server`のClaudeは`credits`を使う。
- Codexの`subscription`はprovider `openai`をChatGPTログインで使う場合だけを指す。
  APIキーでログインしている場合は`subscription`を候補から除いて診断を表示するため、`codex_payg_provider`へ`openai`を設定する。

委譲先は`subscription`の利用上限、`credits`の残高不足、`payg`の不受理で、同じ会話のまま使用順の次の接続へ移る。
ただし、実行中の委譲先が待たない利用上限で拒否された時、その工程の別モデル候補がサブスクリプション（または`credits`・agy）で起動できる間は、同じ会話のまま`payg`へは移らず別モデルへの引き継ぎを案内し、どの候補も1巡目で起動できない時だけ`payg`へ移る。
解除を待つ設定（`claude_usage_limit_wait`・`codex_usage_limit_wait`）の対象の利用上限では、移らずに解除を待つ。
工程別モデル設定を変えた後、変更前のモデルで動く委譲先が利用上限で拒否された場合は、別モデルへの引き継ぎ起動を案内する。
案内に従った後任は、変更後の設定で新しい会話として作業を引き継ぐ（引き継ぐ記録は[引き継ぎ起動の設計](../development/design-agents-runtime-handoff-resume.md)を参照）。
設定を変えていない場合と、モデル候補を直接指定した委譲先では、元の待機・接続切替を保つ。
`credits`の残高不足を観測してから1時間は、新しい委譲先で`credits`を使用順の最後へ回す。
Claudeの統括担当は、起動時と再開時に利用可能な接続を確かめ、本作業にも同じ接続を使う。
サブスクに余裕があるか枯渇の見込みが不明なら、サブスクを先に試す。
次の安全な作業の区切りまでに枯渇する見込みがあり、週予算が残っていて従量課金に接続できる場合だけ、先に従量課金へ切り替える。
区切りまでの見積りは[接続切替の設計](../development/design-agents-runtime-connections.md#api失敗過負荷利用上限の待機)を参照。
利用上限で中断した場合は、起動元の`atk wi process-loop`が旧CLIの終了を確認し、
次の利用可能な接続で同じ会話を圧縮してから再開する。
手動で圧縮する必要はない。
代替がない場合の待機には既存の待機設定を使う。
Codexの統括担当は起動時に使用順の先頭の使える接続を選び、会話の途中では切り替えない。

継続・再開する会話は、Claude統括の接続切替を除き、選んだ接続を使い続ける。
認証を消した場合や従量課金の週次上限に達した場合など、その種別が使用順から外れた場合は、次の継続で使用順の先頭の使える接続へ移り、外れた種別へは戻らない。
利用上限で`subscription`から移ったClaudeの委譲先は、使用順で`subscription`が前にあれば、解除予定時刻の後の最初の継続で`subscription`へ戻る。
Codexの会話は移った接続を使い続け、新しい会話だけを使用順の先頭から評価する。

`AGENT_TOOLKIT_CONFIG_<キー名の大文字>`の環境変数を設定すると保存値より優先するため、設定を変える場合はこの変数も確認する。
切替と保持の詳細は[design-agents-runtime-connections.md](../development/design-agents-runtime-connections.md#api失敗過負荷利用上限の待機)を参照。

### 廃止したキーと保存値の確認

役割別の使用順のキー（`claude_worker_connections`など）と旧接続キー（`claude_api_env_file`・`codex_model_providers`など）は廃止し、2026年11月に自動移行も撤去した。
設定ファイルにこれらのキーが残っていても、読み込み時に無視する。
共有設定に残ったキーは、次に共有設定を保存した時に消える。
未知キーや重複保存の扱いは[未知の設定キーと重複保存の扱い](claude-code-settings.md#未知の設定キーと重複保存の扱い)を参照。

`set` で保存した値が環境変数や一時指定に覆われると、設定元と解除方法を案内して非0で終わる。
覆っている設定を解除すれば再保存せずに `get` で保存値を確かめられる。

### 緊急時だけ従量課金を許可する

通常は製品ごとの週次上限を`0`（または仕事環境の上限額）にし、緊急に追加支出が必要なときだけ一時指定で上限を緩める。

```sh
atk config temporary set claude_payg_weekly_budget_usd unlimited
atk config temporary set codex_payg_weekly_budget_usd unlimited
atk config temporary set claude_usage_limit_wait never
atk config temporary set codex_usage_limit_wait never
atk config temporary show
```

必要なAPI認証は既存のローカル接続定義を使う。
仕事の社内プロキシの実値や認証情報はリポジトリへ保存しない。
設定変更だけで実行中CLIの接続は変わらず、次の継続境界で適用する。
Claude統括が上限で停止した場合は、旧CLIの終了確認後に同じ会話IDで次の接続へ再開する既存経路を使う。
上限待機中の巡回を手動で再開する場合は、所有する巡回を停止して終了を確認し、`atk wi process-loop resume SESSION_ID`で同じ会話の再開を予約する。
巡回が停止中なら `atk wi process-loop` で起動する。
緊急指定を解除する操作は`atk config temporary clear`であり、その時点の通常設定へ戻る。
モデルの一時指定だけでは、従量課金やresetの消費を許可しない。

### 委譲先のモデルを指定して切り替える

作業を依頼しているエージェントへ、委譲先と切り替え先のモデルを指示する。
前任が終了したら、エージェントが前任の記録を要約せずに新しい会話へ渡す。
会話の行番号やWIを指定する必要はない（[引き継ぎの設計](../development/design-agents-runtime-handoff-resume.md)）。
切替元・切替先はClaude・Codex・Antigravity・OpenCodeに対応する。

### 同時に動かす委譲先の上限

`agents_server`は、マシン全体で作業中の委譲先の数が上限に達すると、新しい起動と止まった委譲先への追送を空きが出るまで待たせる。
役割・エンジン・起動ディレクトリを問わず合算する。
上限は既定で論理CPU数の2.5倍で、`atk config set agents_concurrency <値>`で変えられる。
値は係数（例: `3x`）、絶対値（例: `12`）、`off`（制限しない）のいずれかとする。
数える対象と判定の時点は[起動契約の設計](../development/design-agents-server-start.md#同時に動かす委譲先の上限)を参照。

### 認証の用意

ClaudeのAPI接続は、接続用の環境変数を端末ごとの設定の`claude_credits_env`（クレジット）・`claude_payg_env`（従量課金）へ保存する。
資格情報を共有のリポジトリへ複製しないため、private-notesを同期する環境でも端末ごとに保存する。
Anthropicへ直接接続する場合は、[Claude ConsoleのAPI keys](https://platform.claude.com/settings/keys)で発行したキーを`ANTHROPIC_API_KEY`へ記入し、Consoleで課金設定も用意する。
`atk serve`の「設定」→「接続・資格情報」で、端末の欄の対応するキーの「保存値」へ入力する。
CLIでは`atk config set claude_payg_env <KEY=VALUEの複数行文字列>`で保存し、`atk config get claude_payg_env`で確認する。

```dotenv
ANTHROPIC_API_KEY=YOUR_API_KEY
```

形式は1行1つの`KEY=VALUE`で、`export`、引用符、`#`のコメント行も使える。
別の接続先を使う場合は、提供元が指定するURLを`ANTHROPIC_BASE_URL`へ、Bearer認証のトークンを`ANTHROPIC_AUTH_TOKEN`へ記入する。
`ANTHROPIC_AUTH_TOKEN`は`ANTHROPIC_API_KEY`より優先するため、直接接続用の項目にはAPIキーだけを書く。
変数の意味は[Claude Codeの認証仕様](https://code.claude.com/docs/en/authentication#authentication-precedence)を参照。

値は端末の設定ファイルに平文で保存するため、そのファイルへのアクセスを制限する。
画面とCLIでは、名前に`KEY`・`TOKEN`・`SECRET`・`PASSWORD`を含む変数の値を`[REDACTED]`に伏せ、URL・リージョン・モデル名はそのまま表示する。
伏せ字を変えずに保存すると秘密値を保持し、新しい値で上書きできる。
変数の行を消すとその変数を削除し、空欄で保存するとその項目を空にする。
接続の環境変数は新しい会話の開始・再開時に適用する。
ユーザー設定（`~/.claude/settings.json`）などのsettingsの`env`へ接続関連の変数（`ANTHROPIC_API_KEY`、`AWS_PROFILE`など）を書いた場合、委譲先とオーケストレーターが実行するコマンドにはその変数が空の値で渡る。

CodexのAPI接続は、`config.toml`へ接続先とAPIキーの環境変数名をproviderとして定義する。
定義の書き方は[Codex利用ガイド](codex-guide.md#codexのサブスクとapi接続先)を参照。
