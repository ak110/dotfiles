# agent-toolkitの接続設定

agent-toolkitは、サブスクリプション・APIクレジット・従量課金APIの3種類の接続を役割ごとに自動で使い分ける。
接続種別の概要と使い分け、起動ごとの明示指定、認証の用意、セッションに入るAPIキーなどの伏せ方、緊急時の従量課金許可、委譲先の上限設定をまとめる。
具体的な設定例は[接続の設定例](claude-code-connection-examples.md)を参照。

認証の所在は`atk serve`の「設定」→「接続・資格情報」から、従量課金の週予算は[設定画面の「利用枠」](claude-code-settings.md#設定の共有)から変更できる（画面を使えない場合は`atk config set`を使う）。

## 接続の使い分け

### 対象範囲と3種類の接続

自動切替の対象は、`agents_server`の委譲先、`all-repos`のオーケストレーター、および`atk run-skill`のClaude起動である（ユーザーが直接起動するClaude Code・Codex、組み込みサブエージェント、Codexの`atk run-skill`は対象外）。

| 種別 | 接続 | 用意するもの |
| --- | --- | --- |
| `subscription` | サブスクリプション（Claude Pro・Max、ChatGPTプラン） | Claudeは`claude auth login`、Codexは`codex login`（ChatGPTログイン） |
| `credits` | 有限のAPIクレジット（委譲先で自動利用。オーケストレーターでは使わない） | Claudeは対象端末の`claude_credits_env`、Codexは`config.toml`のprovider定義と`codex_credits_provider` |
| `payg` | 従量課金API | Claudeは対象端末の`claude_payg_env`、Codexは`config.toml`のprovider定義 |

`agy`のGemini系は、特典用の`gemini_credits_api_key`を登録した環境ではサブスクリプションの後ろに特典を試し、サブスクリプションの枠が尽きると特典で起動する。
従量課金用の`gemini_payg_api_key`は配分が選んだときだけ使う。
特典用のキーは[前払いの準備と登録の条件](claude-code-models.md#agyでgemini-apiを使う)を確認してから登録する。

関連する設定キーは次のとおり。
provider IDと認証情報は端末ごとに契約が異なるため、private-notes同期環境でも共有せず端末ごとに保存する。
従量課金の上限は、従量課金アカウント名のない端末では端末ごと、ある端末ではアカウント名ごとに1つの値で保存する。

| キー | 内容 | 初期値 |
| --- | --- | --- |
| `codex_credits_provider` | Codexの有限クレジット用provider ID（`config.toml`の`model_providers`に定義。`openai`および`codex_payg_provider`と同値は不可） | 空 |
| `codex_payg_provider` | Codexの`config.toml`の`model_providers`に定義した従量課金用provider ID（`openai`も可。未定義時は設定画面に警告が出る） | 空 |
| `claude_credits_env`・`claude_payg_env` | Claudeの有限クレジット・従量課金APIの環境変数（`KEY=VALUE`） | 空 |
| `claude_payg_weekly_budget_usd`・`codex_payg_weekly_budget_usd`・`gemini_payg_weekly_budget_usd` | 製品ごとの従量課金APIの週次上限（USD。`0`で禁止、数値で上限、`unlimited`で無制限）。[同じ従量課金アカウント名の端末](claude-code-connection-examples.md#複数端末で同じ従量課金アカウントを合算する)は1つの値を共有する | `0` |

### 役割ごとの接続順

接続の使用順は役割ごとに既定の順があり、ユーザーは並べ替えられない（認証未設定の種別は自動で候補から外れる）。
例外として、許可を変えていない最新の期間配分の判断が支払い区分を選んでいれば、サブスクリプションとクレジットの順を判断に合わせる。

- 判断が選んだ区分を、判断に書かれた順に先に試す
- 判断が選ばなかった区分は削らず、既定の順のまま後ろで試す（例: 既定が`credits`→`subscription`で判断がサブスクリプションだけを選べば`subscription`→`credits`）
- 判断がどちらの区分も選ばなければ、既定の順のまま使う
- 締切などの理由で工程の第一候補が`payg`なら、同じアカウント・モデル・effortの許可された接続を週予算内で先に試す

既定の順は次のとおり。

- 委譲先と`orchestrate`工程: 1巡目で全モデル候補のサブスクリプションを試し、どの候補も起動できないときだけ2巡目で予算内の`payg`を使う。
  1巡目の順は、Claude・Codexの委譲先が`credits`→`subscription`、agyのGemini系が特典用キーの登録時に`subscription`→`credits`で、それ以外のagyは自身の認証である。
  process-loopのオーケストレーターを自動で選ぶときは、各巡でCodexの候補を最後に試す
- Claudeのオーケストレーター（`atk run-skill`のClaude起動を含む）: サブスクリプションを優先する。
  次の安全な作業区切りまでに枯渇する見込みがあるか上限に達しており、週予算が残るときだけ`payg`を優先する（`claude` CLI起動のため[APIクレジット](https://platform.claude.com/docs/en/about-claude/api-credits-for-subscribers)は対象外。Claudeで`credits`を自動利用するのはAgent SDKで起動する`agents_server`の委譲先のみ）
- Codexのオーケストレーター: クレジットは自動では使わず、従量課金の週予算が無制限、残額が半分以上、またはサブスクリプション週間枠の使用率が90%以上のとき、`payg`を優先する

従量課金は、該当製品の週次上限が正の数値または`unlimited`の端末だけで使う。
同じ従量課金アカウント名で同じprivate-notesを使う端末では、1台で保存した上限をほかの端末でも使う。
今週（日曜0:00 JST起点）の推定使用額が上限に達すると新規起動とフォールバックを抑止する。
Claudeの週予算に上限がある場合、委譲先の起動と追送では、オーケストレーターが配分を見直すための1回分の見込み額を残す。
ほかの接続も利用上限に達し、設定・許可済みのClaude従量課金で残額を確認でき、正の有限な週予算にオーケストレーターのどの候補も収まらない場合は、`atk wi process-loop status`と`logs`に週予算不足と解除方法を表示する。
この場合に今週だけ上限を引き上げる承認依頼（UWI）が届く。
未設定、予算0、接続の拒否、残額が不明の場合は対象外となる。
回答だけでは設定は変わらない。
すぐに再開したい場合は、金額と期限を確認して、対象の端末で依頼にあるコマンドを実行する。

- 専用のAPI接続を登録していない場合も、サブスクリプションの利用許可と枯渇後の支払い先を確認する。
  Codexでは未登録の既定providerに切り替えず、サブスクリプションに`openai`を指定する。
  枯渇時に停止するか、許可済みの区分だけに移ると確認できなければ、その接続を使わない。
  起動できる候補がないときは`atk config usage --refresh`で再取得し、確認できなければ許可済みの別の接続を使う。
  残高が0でも、補充後に消費する可能性があるため停止の証拠にはならない
- ClaudeとCodexのサブスクリプションはログインしていれば使う。
  クレジットは専用の接続（`claude_credits_env`・`codex_credits_provider`）の登録が利用の許可を兼ねる。
  使わない場合は接続を解除する。
  旧版の利用許可の設定は参照しない。
  接続や利用状況の記録を読めない場合は起動を止める
- モデルを単発で指定した場合はその候補を優先する。
  指定がなければ[工程別モデル](claude-code-models.md#工程別モデル)のユーザー設定、期間配分の判断、移行時の初回候補の順で使う
- 接続を設定しているのに使える接続が1つもない場合は、原因と設定方法を表示して起動を止める
- 認証を設定したのに読めない、または必須変数が欠けている場合は、キー名と修正方法を表示して候補から除く
- CodexでAPIキーログインしている場合は`subscription`対象外となるため、`codex_payg_provider`へ`openai`を設定する

### 切替とフォールバックの挙動

- 実行中の切替: 委譲先は`subscription`の利用上限、`credits`の残高不足、`payg`の不受理で同じセッションのまま次の接続へ移る。
  Claudeの週次・5時間の上限で解除を待つか、別の接続か別の候補で続けるかは、[利用枠とリセット設定](claude-code-models.md#利用枠とリセット設定)の方針が決める。
  方針の判断がない間のClaudeは、許可済みの別接続へ移り、なければ解除まで待つ。
  Codexの続け方も方針が決めるが、判断がない間に解除を待つのは5時間枠の上限だけで、週次の上限では待たない
- 明示したモデルへの切替は[新しいセッションへの引き継ぎ](../development/design-agents-server-runtime.md#引き継ぎ起動とcodexの再開)を使う。
  期間配分の更新だけでは実行中のセッションを中断しない
- `credits`残高不足の扱い: 観測から1時間は、新しい委譲先で`credits`を優先順の最後へ回す
- 継続中のセッションの保持: 継続・再開するセッションは原則として選んだ接続を使い続ける（認証削除や予算到達で外れた種別は先頭の使える接続へ移る）。
  利用上限で移ったClaude委譲先は解除予定時刻後の最初の継続で`subscription`へ戻るが、Codexのセッションは移った接続を使い続け新しいセッションだけ先頭から評価する
- オーケストレーターの切替: Claudeは起動・再開のたびに、[役割ごとの接続順](#役割ごとの接続順)の見込み（次の区切りまでに利用上限に達するか、既に達したか）で接続を選び直す。
  利用状況の観測が古いか無い時と、サブスクリプションと従量課金のアカウントの一致を確かめられない時は、見込みを不明として扱い、`payg`を先に選ばない（判定は`agent-toolkit/agent_toolkit/_atk/orchestrator.py`の`_claude_cli_reason`）。
  Codexは起動時に先頭の接続を選んで途中では切り替えない
- 環境変数と一時指定: `AGENT_TOOLKIT_CONFIG_<キー名の大文字>`は保存値より優先する。
  特定ホストだけ変えるときは`atk config temporary`か環境変数を使う（共有設定ファイルの場所は`atk config show`の標準エラーで確認）

## 起動ごとに接続を指定する

`opus`・`sonnet`・`fable`と`sol`・`astra`・`terra`では、`--subscription`・`--payg`・`--credits`のいずれかで接続を明示できる。
指定した接続は`agents_server`の委譲先（子・孫）にも引き継がれ、使えない場合は理由を表示して起動を止める（別製品や別接続へ切り替えない）。
`--payg`指定時も、週予算が0か上限到達なら起動しない。

- Claudeの`--credits`: `opus --credits -p '依頼'`のような非対話起動とAgent SDK委譲で使い、対話起動には適用しない
- Codexの`--credits`: 事前に専用の`model_providers` IDを`atk config set codex_credits_provider <ID>`で設定する（`openai`および`codex_payg_provider`と同じproviderは不可）
- Codexの`--subscription`: ChatGPTログインを指定する（プラン枠と購入済みクレジットの優先順はOpenAI側の契約に従い、専用API接続の`--credits`とは別）

## 認証の用意

Geminiの特典用キーは登録すると利用に同意したことになる。
登録前に[前払いの準備と登録の条件](claude-code-models.md#agyでgemini-apiを使う)を確認する。

ClaudeのAPI接続用環境変数は、端末ごとの`claude_credits_env`（クレジット）・`claude_payg_env`（従量課金）へ保存する（共有リポジトリへ複製しないため端末保存）。
Anthropicへ直接接続する場合は[Claude ConsoleのAPI keys](https://platform.claude.com/settings/keys)のキーを`ANTHROPIC_API_KEY`へ記入し、Consoleで課金設定を用意する。

`atk serve`の「設定」→「接続・資格情報」の「保存値」へ入力するか、CLIで`atk config set claude_payg_env <KEY=VALUEの複数行文字列>`を実行する（確認は`atk config get claude_payg_env`）。

```dotenv
ANTHROPIC_API_KEY=YOUR_API_KEY
```

- 書式: 1行1つの`KEY=VALUE`（`export`・引用符・`#`コメント行も可）。
  別接続先では`ANTHROPIC_BASE_URL`と`ANTHROPIC_AUTH_TOKEN`を使う（`ANTHROPIC_AUTH_TOKEN`は`ANTHROPIC_API_KEY`より優先するため、直接接続にはAPIキーだけを書く。仕様は[Claude Codeの認証仕様](https://code.claude.com/docs/en/authentication#authentication-precedence)）
- 伏せ字と編集: 画面とCLIでは名前に`KEY`・`TOKEN`・`SECRET`・`PASSWORD`を含む値を`[REDACTED]`で伏せる。
  伏せ字のまま保存すると秘密値を保持し、行を消すと変数削除、空欄保存で項目全体を空にする
- 保存と適用: 端末設定ファイルへ目視で読めない形に難読化して保存する（暗号ではなく同ユーザープロセスは元の値へ戻せるためファイル権限を制限する。旧管理サービスが残る間は平文保存で、更新後または`update-dotfiles`で難読化する）。
  環境変数は新しいセッションの開始・再開時に適用され、ユーザー設定（`~/.claude/settings.json`）の`env`へ書いた接続関連変数は委譲先とオーケストレーターのコマンドへ空値で渡る
- CodexのAPI接続: `config.toml`へproviderとして定義する（書き方は[Codex利用ガイド](codex-guide.md#codexのサブスクとapi接続先)）

## セッションに入るAPIキーなどを伏せる

エージェントが読んだ出力にAPIキーなどが含まれていても、セッションには値の代わりに`[伏せた秘匿値: 名前]`だけが入る。
対象は、agent-toolkitを使うClaude CodeとCodexのセッションのツール結果である。
ファイルやコマンドが扱う値は変わらない。

Claude Codeでは、agent-toolkitのModが値を置き換える。
Modを読み込まないセッションでは値は伏せられず、伏せていないことの知らせも出ない。
読み込まれているかは、[Modsの確認と停止](claude-code-settings.md#modsの確認と停止)の手順で確かめる。

### 登録しなくても伏せる値

- 名前に`KEY`・`TOKEN`・`SECRET`・`PASSWORD`を含む環境変数の値
- `atk config`に保存した資格情報と、ホームにある認証ファイル（Claude、Codex、Antigravity、GitHub CLI、GitLab CLI、npm、PyPI、Docker、Git、SSHの秘密鍵、`~/.env`）の資格情報の項目
- OpenAI、Anthropic、GitHub、GitLab、Googleのキーの形をした文字列と、秘密鍵
- Slack、Discord、Power Automate（TeamsのWorkflowsを含む）のWebhook URL

`correcthorse`のような英字だけの語、数値、パスは、登録しない限り伏せない。
`test`や`example`などを含むキーの形の文字列も、試験用とみなして伏せない。
Webhook URLは、`/services/`や`/webhooks/`に続く部分（Power Automateでは`sig`の値）に、`test`や`example`などの語か`XXXX`を含むものを、説明用とみなして伏せない。
8文字未満の値は、登録しても伏せない。

### 環境独自のキーを登録する

環境独自のキーと、登録しない限り伏せない値は、`atk serve`の「設定」→「接続・資格情報」で足す。
`atk config set`でも同じ値を設定できる。

| キー | 書き方 | 保存先 |
| --- | --- | --- |
| `protected_env_names` | 1行1つの環境変数名。`MYCORP_.*`のように、名前の全体に合う正規表現も書ける | private-notesを同期する全端末で共有 |
| `protected_values` | 1行1つの`名前=値`（8文字以上）。`社内キー=/corp_[A-Za-z0-9]{32}/`のように`/`で囲むと正規表現になる | この端末だけ（難読化して保存） |

- 書き方の誤った正規表現と、空の文字列にも合う正規表現は保存できない
- 登録は、実行中のセッションにも1分以内に反映される
- 守る対象の名前は、`protected_env_names`の欄の下に一覧で出る。
  登録したものと自動で見つけたものの両方を、`atk serve`を動かしている環境で調べて出す
  - 「短いため伏せられない」: 値が8文字未満である
  - 「普通の語やパスのため伏せていない」: 値が英字だけの語・数値・パスである。
    伏せたい時は、変数名をそのまま1行に書く
  - 「この端末では未設定」: 登録した名前に合う環境変数がない。
    名前の打ち間違いか、別の端末だけにある変数である
  - 「読めない設定」: 示した設定かファイルを読めず、そこにある値は伏せられない。
    設定の書式かファイルの権限を直す

### 伏せた後の操作

- エージェントが`[伏せた秘匿値: 名前]`をファイルへ書き込もうとすると、操作が止まる。
  ファイルにある本物の値が失われるのを防ぐためである
- Codexのスクリプト（Code Mode）は、キーを含む結果を受け取った行で例外になる。
  コマンドは実行済みで、例外の文に伏せた後の結果が入る

### 設定やファイルを読めない時の動作

Claude Codeでは、伏せる値を集められないと、画面に原因と次の操作が出る。
その間に伏せる範囲は、次のとおり変わる。

- セッションを始めてから一度も集められていない: 何も伏せられず、結果は元のままセッションに入る
- 集め直しに失敗した: 前に集めた値を伏せ続ける。
  その後に足した値は伏せられない
- 一部の設定やファイルだけを読めない: 読めた分を伏せる

Codexでは、読めない設定やファイルがあっても知らせは出ず、読めた分だけを伏せる。

### 伏せられない場合

次の場合は、セッションに値が入る。

- ユーザーが入力した文と、`@`で参照したファイル
- バックグラウンドの監視が通知で届ける出力
- 分割した値と、base64などで符号化した値
- Codexで失敗したMCPの結果、実行中のコマンドの途中の出力、Codex自身が備える一部のツールの結果
- AntigravityとOpenCodeのセッション

セッションで値を伏せても、端末に保存されるファイルには元の値が残ることがある。
セッションを共有する前や、キーが漏れた範囲を調べる時は、次のファイルも確かめる。

- セッションの記録ファイル: 編集前のファイルの全文や、Codexが画面に表示したコマンドの出力など、エージェントに渡らない控えも保存される。
  この仕組みを入れる前のセッションも、元のまま残る
- 長い出力を退避したファイル: セッションに収まらない出力は、元のまま別のファイルへ保存される

## 緊急時だけ従量課金を許可する

通常は製品ごとの週次上限を`0`（または仕事環境の上限額）に保ち、緊急時だけ一時指定で上限を緩める。

```sh
atk config temporary set claude_payg_weekly_budget_usd unlimited
atk config temporary set codex_payg_weekly_budget_usd unlimited
atk config temporary show
```

同じ従量課金アカウント名の端末があると、最小の値で判定するため、1台の一時指定だけでは上限が上がらない。
同じ名前の全端末で指定するか、設定画面でアカウントの週予算を変える。

上限で待つか従量課金へ移るかは期間配分の上限の方針が決める（以前の`claude_usage_limit_wait`・`codex_usage_limit_wait`の一時指定は廃止し、終了コード2で拒否する）。
`atk config temporary clear`で解除すると通常設定へ戻る。
設定変更だけで実行中CLIの接続は変わらず次の継続境界から適用され、モデルの一時指定だけでは従量課金やreset消費を許可しない。
仕事の社内プロキシ実値や認証情報はリポジトリへ保存しない。

## 委譲先のモデルを指定して切り替える

作業を依頼しているエージェントへ委譲先と切替先モデルを指示すると、前任終了後に記録を要約せず新しいセッションへ引き継ぐ（行番号やWIの指定は不要。詳細は[引き継ぎの設計](../development/design-agents-server-runtime.md#引き継ぎ起動とcodexの再開)）。
Claude・Codex・Antigravity・OpenCodeの相互切替に対応する。

## 同時に動かす委譲先の上限

`agents_server`は、マシン全体で作業中の委譲先数（役割・エンジン・起動ディレクトリを合算。process-loopのオーケストレーターは除外）が上限に達すると、新規起動と停止中委譲先への追送を空きが出るまで待機させる。
既定は論理CPU数の1.5倍で、`atk config set agents_concurrency <値>`により係数（例: `3x`）、絶対値（例: `12`）、`off`（無制限）で変更できる（詳細は[起動契約の設計](../development/design-agents-server.md#同時に動かす委譲先の上限)）。
Linuxでは、ホストの負荷（1分の負荷平均）が論理CPU数の1.5倍以上の間、上限に空きがあっても新しい委譲先の起動を待たせる（`off`では待たせない）。
動いている委譲先は止めず、追送と後任への引き継ぎもこの理由では待たせない。
`start`による新規起動と引き継ぎは、上限と負荷のどちらで待っても、230秒で空かなければ理由を示して起動せずに終わるので、同じ依頼をもう一度出せる。
`start_submit`で受け付けた起動は、この230秒では終わらず、空くまで順番を待つ。
追送も、この230秒の対象ではない。
Agentツールとワークフローで作る子は、この上限と待ちの対象外である。
`agents_concurrency`は端末ごとの設定である。
既定値へ戻すには、戻したい端末で`atk config set agents_concurrency --clear`を実行するか、`atk serve`の「設定」→「環境」の`agents_concurrency`で、「既定値:」の値をその端末の欄に入力して「保存」を押す。
欄の値が既に同じなら、`--clear`を使う。
どちらも保存値を消すだけで、環境変数`AGENT_TOOLKIT_CONFIG_AGENTS_CONCURRENCY`が優先している間は実効値が変わらないため、解除してから`atk config get agents_concurrency`で確かめる（[既定値と固定](claude-code-settings.md#atk-config)）。

## 補足・廃止したキーと保存値の確認

- 廃止キー: 役割別使用順キー（`claude_worker_connections`等）と旧接続キー（`claude_api_env_file`・`codex_model_providers`等）は廃止済みで、読み込み時に無視する（共有設定に残るキーは次の保存で消える。詳細は[未知の設定キーと重複保存の扱い](claude-code-settings.md#未知の設定キーと重複保存の扱い)）
- 上書き時の診断: `atk config set`で保存した値が環境変数や一時指定に覆われると、上書き元と解除方法を案内して非0で終わる（上書き解除後に再保存せず`get`で確かめられる）
