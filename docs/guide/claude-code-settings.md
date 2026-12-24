# Claude CodeとVSCodeの設定

設定画面の分類から説明を探すときは[対応表](index.md#設定画面から探す)を使う。
端末・共有・一時指定の違いは[atk config](#atk-config)、Claude Code本体やVSCodeの設定は下記へ進む。

## Claude Codeの推奨設定

### `~/.claude/settings.json`

次の設定を推奨する（`update-dotfiles`で管理される項目を含む）。

| キー | 推奨値 | 目的 |
| --- | --- | --- |
| `autoMemoryEnabled` | `false` | 自動メモリー機能を無効化 |
| `feedbackDrafts` | `"off"` | `SendFeedback`ツールとフィードバック下書き自動作成を無効化 |
| `showClearContextOnPlanAccept` | `false` | plan mode承認時のコンテキストクリア案内を非表示 |
| `env.CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR` | `"1"` | Bash呼び出しごとに作業ディレクトリをプロジェクトへ戻す |
| `env.CLAUDE_CODE_NO_FLICKER` | `"1"` | 画面のちらつきを抑制 |
| `env.CLAUDE_CODE_EXPERIMENTAL_CODE_MODE` | `"1"` | 新規ターミナルのセッションでCode Modeを有効化（`claude_code_mode`が`false`なら`"0"`） |
| `env.PLAYWRIGHT_MCP_OUTPUT_DIR` | `~/.cache/playwright-mcp`の絶対パス | 作業リポジトリへの`.playwright-mcp/`残留を防止 |
| `permissions` | [管理設定の例](https://github.com/ak110/dotfiles/blob/master/share/claude_settings_json_managed.json) | 許可・拒否するツールやパターンを指定 |
| `autoCompactWindow` | 配布値（共通定義から生成） | 作業区切りでの圧縮ができなかったときの安全網 |

- 圧縮のコスト: Claude Codeのメインのセッションの圧縮は、agent-toolkitが要約を作らずに元のセッションの記録を参照する形へ置き換える。
  要約の料金と待ちはなく、復元で読み直す分のコストだけが残る（仕組みと例外は[設計記録](../development/design-hooks.md#メインの会話圧縮予約)）。
- 上書きに注意する配布値: `full`モードの`update-dotfiles`はClaude設定の更新でトップレベルの`autoCompactWindow`と`feedbackDrafts`を毎回配布値で上書きする。
  同じ更新で、`/autocompact <値>`が保存したモデルごとの境界（`modelSettings.<モデル>.autoCompactWindow`）も消し、全モデルの境界を配布値へ戻す（`/autocompact auto`で保存した値も消す。仕様は[設定の仕様](https://code.claude.com/docs/en/settings-reference#modelsettings)）。
  このため`/autocompact`による変更は、次に`full`モードの`update-dotfiles`を実行するまでの一時的な変更である。
  `minimal`モードの`update-dotfiles`はClaude設定を更新しないため、これらの値をどれも変えない。
  `feedbackDrafts`を恒久的に変える場合は配布原本`share/claude_settings_json_managed.json`を編集して`full`モードで`update-dotfiles`を実行する。

### `~/.claude/keybindings.json`

dotfilesは、入力欄でのEscキーの割り当てを外したキー割り当てを配る。
押し間違いで実行中の処理が止まるのを防ぐためである。
処理を止めるときはCtrl+Xに続けてCtrl+Cを押す。
変更は`/keybindings`で開くファイルではなく、配布元の`.chezmoi-source/dot_claude/keybindings.json`を編集する（`update-dotfiles`で上書きされるため）。

### Code Mode

Code Modeは、Claude Code 2.1.323以降のネイティブ実行ファイルと対応アカウント・モデルで使える実験的機能である（詳細な要件は[公式のCode Mode手順](https://code.claude.com/docs/en/code-mode#requirements)）。
初回起動時は確認に回答し、画面の`Code Mode (experimental) is on`を確かめる。

有効・無効は共有設定`claude_code_mode`（例: `atk config set claude_code_mode false`）で切り替え、次の起動から反映される。

- `opus`・`sonnet`・`fable`などのラッパー: 起動のたびに設定値を渡すため、どのホストで変えても次の起動から反映される（Code Modeで始めたセッションは`claude_code_mode`が`true`の間にラッパーの`--resume`で再開する）
- 素の`claude`: `~/.claude/settings.json`の`env.CLAUDE_CODE_EXPERIMENTAL_CODE_MODE`に従う。
  同ホストで変えたときは即時書き換わり次の起動から、別ホストで変えたときは初回起動時に書き換わりその次の起動から反映される
- 対象外と制限: Agent SDK、`-p`、VSCodeパネルは対象外。
  Remote Control・Chrome連携・computer useとは併用できず、Desktopやcloudへのセッションの移動もできない（再開もCode Mode有効なターミナルで行う）

### `/plugin`コマンド

`claude-plugins-official`のプラグインは次の方針で扱う（無効化する理由は[Claude Codeの設定の配布](../development/operations-claude-settings.md#配布する設定と除去する旧設定)を参照）。

- 推奨: `typescript-lsp`（必要な`typescript-language-server`と`typescript`は`update-dotfiles`の`full`モードで導入）
- 任意: `skill-creator`
- 参照のみ（有効化しない）: `plugin-dev`・`mcp-server-dev`（資料として読むため導入不要。有効化すると自動起動で質問が増える）
- 無効: `context7`、`claude-md-management`（導入済みなら自動で無効化）、`pyright-lsp`（推奨されても導入後に`Disable`）

### Modsの確認と停止

Modsを使うにはCLIが2.1.287以降であることを`claude --version`で確認する。
読み込み状況の確認と個別停止は`/plugin`のInstalledタブから行う（`disableAllHooks: true`は設定hookやstatuslineも止めるため個別停止を優先する。読み込み条件は[公式の読み込み条件](https://code.claude.com/docs/en/plugins/mods/overview#turn-mods-on-or-off)）。

- 対話パネル（`/atk`）: agent-toolkitのModを読み込んだメインのターミナルのセッションで`/atk`を実行すると、担当の選択、指示の追送、effortの相対変更（次ターンから適用）、セッションと子孫の推定費用確認を行える（「閉じる」またはEscで閉じる）
- 再読み込みと再接続: Modを読み込んだセッションでは、更新後に`apply_runtime_changes`で再読み込みを予約でき、MCP接続失敗時もClaudeが自分で再接続を予約できる（Modなしでは`/reload-plugins`・`/mcp`を使う）
- 再起動をまたぐ待機: Mod有効のメインのセッションで単独バックグラウンド処理として`atk agents wait`を実行していた場合、手動の`/restart`や`/update`の後も同じセッションで待機を続ける。
  ほかのバックグラウンド処理とREPL内の実行は止めないため、それらの実行中は本体が再起動を拒否する場合がある

### 組織でModsを利用する設定

組織の管理者が組み込みガードを保ったままModを配布する場合は、組織のOwnerがclaude.aiの「Organization settings」→「Claude Code」→「Managed settings」で設定する（導入バージョンに対応する[公式の組織Mod配布手順](https://code.claude.com/docs/en/plugins/mods/admin#install-your-organizations-mods-and-set-the-order)を参照）。

Claude Code 2.1.324以降でリモートmarketplaceを使う場合は次の3点を指定する（agent-toolkitのIDは`agent-toolkit@ak110-dotfiles`）。

- `extraKnownMarketplaces`: marketplaceを宣言する
- `enabledPlugins`: 対象プラグインを`true`にする
- `prependPlugins`または`appendPlugins`: 対象プラグインIDを列挙する（`prependPlugins`では組み込みガード保持のため`sec-default@builtin`も列挙する）

補足・注意点:

- ローカルmarketplace配布: 管理設定の絶対パスと各端末の配置を合わせ、marketplaceからプラグインを相対パスで列挙する。
  そのディレクトリと上位ディレクトリは管理者だけが書き込めるようにする（`strictKnownMarketplaces`は導入制限用で組織Mod区分には使わない。digest指定の例は2.1.322で確認）
- 組み込みガードを使わない組織: `{"prependPlugins": []}`で組み込みガード全体を外すと全Modのhookが省略されずに動く（特定hookだけの有効化には使えない）
- 反映確認: server-managed settingsは反映まで時間がかかる場合があるため、新しいセッションの`/plugin`または`claude --debug`（`tier prepend`）で確認する（個別組織での実配信は未確認）

## VSCode設定（任意）

ターミナル内での右クリックによる意図しない貼り付けを防ぐには、`settings.json`へ次を追加する。

```json
{
  "terminal.integrated.rightClickBehavior": "nothing"
}
```

## atk config

agent-toolkitの設定は、`atk serve`の「設定」画面（CLIと同じキー名と日本語説明を表示。キーボード移動時も読み上げ）またはCLIで確認・変更する。

- 既定値と固定: 既定値と同じ値を保存すると値を固定せずに既定値に従い（後で既定値が変わると新しい既定値で動く）、異なる値を保存するとその値に固定する。
  固定しているかどうかは画面に出ない。
  既定値に従わせたい時は、下の固定を外す操作をする（既に従っていれば何も変わらない）。
  環境変数（`AGENT_TOOLKIT_CONFIG_<キーの大文字>`）か一時指定が優先している間は、画面にその値と優先元を示す。
  固定を外すには、その端末で`atk config set <キー> --clear`を実行する（アカウントごとの設定と、表を持つ`repositories`・`account_settings`は対象外）。
  次の項目は、「設定」で項目を開いて外すこともできる。
  - 「既定値:」に値が出る項目（アカウントごとの設定を除く）: 外したい端末の欄（全端末で共有する設定は「共通」の欄）にその値を入力し、「保存」を押す。
    欄の値が既に同じで「保存」を押せない時は、`--clear`で外す
  - 工程別モデル（`*_models`）: 「設定を削除」を押してから「保存」を押す
  - アカウントごとの設定（`codex_auto_reset`）: アカウントの欄で「未設定（保存値を削除）」を選び、「保存」を押す。
    既定値と同じ値を選ぶと、その値に固定する

  従量課金アカウント名のある端末の週次上限（`*_payg_weekly_budget_usd`）では、`0`の保存も`--clear`も同じ名前の全端末の値を`0`にする。
  週次上限のこの場合を除き、どちらもその行の保存値を消すだけで、環境変数か一時指定が優先していれば実効値は変わらない。
  画面は保存できれば優先元があっても保存の結果を示し、優先元は欄の下の注記で示す。
  CLI（`--clear`と既定値と同じ値の`set`）は保存値を消したうえで、優先元が残っていれば出力にその優先元を示す。
  終了コードは、CLIが優先元の値を既定値の表記（画面の「既定値:」の表記）と文字どおりに比べて決める。
  一致すれば成功で終わり、優先元が残っていて解除するまで既定値の変更に従わないことを示す。
  一致しなければ、同じ意味の別表記（`1.5x`に対する`1.50x`など）でも、優先元と解除の操作を示して終了コード2で終わる。
  `dotfiles_mode`は例外で、環境変数が優先していても警告を出して成功で終わる。
  終了コードだけで優先元の有無を判断せず、出力の優先元の表示を確かめ、優先元を解除してから`atk config get <キー>`で実効値を確かめる
- 一覧と確認: `atk config list`（または`atk config show`）で実効値を一覧し、`atk config get <KEY>`で個別確認する（操作一覧は`atk config --help`）
- リポジトリ設定の確認: `atk config repos list`で編集可否・処理対象・検証OSを確認する（[登録例](claude-code-workflows.md#自律型)）
- リポジトリの短縮名: `atk config repos set REPO --short-name 名前`（解除は`--short-name ''`、設定画面からも変更可）。
  正規化リモート識別子の短縮名はprivate-notes同期端末で共有し、ローカル登録は端末にのみ保存する（未対応端末では従来の識別子表示を保つ）
- 設定ディレクトリの場所: Linuxは`$XDG_CONFIG_HOME/agent-toolkit`（未指定時は`~/.config/agent-toolkit`）、Windowsは`%LOCALAPPDATA%\agent-toolkit`（`%APPDATA%`は使わない）。
  実パスは`atk config get config_dir`で確認する

### 設定の共有

同じprivate-notesを同期する端末では、共通で使える設定を`atk-config.json`で自動共有し、端末固有の値や資格情報は各端末にだけ保存する。

| 保存先 | 対象の設定 |
| --- | --- |
| 共有（private-notesの`atk-config.json`） | [工程別モデル](claude-code-models.md#工程別モデル)（全7工程）、アカウント別設定（従量課金のアカウント名を付けた端末の週次上限を含む）、リポジトリ共通属性（編集可否・検証OS・系統・GitHub取り込み設定・短縮名）など、次の行にない設定すべて |
| 端末ごと（`config.json`） | cloneのパスとprocess-loopの対象の有無、待受と認証（`serve_host`・`serve_port`・`serve_auth`・`serve_encrypted_transport`・`serve_installed`）、同時実行数（`agents_concurrency`）、導入範囲（`dotfiles_mode`）、接続先のホスト（`remote_hosts`）、読み取るサービス（`ops_sources`）、この端末で動かす処理（`process_loop_service`・`weekly_meta_auto_start`・`weekly_architecture_auto_start`・`weekly_ablation_auto_start`・`weekly_research_auto_start`・`weekly_research_x_api`）、資格情報と伏せる値（`claude_credits_env`・`claude_payg_env`・`weekly_research_x_env`・`gemini_credits_api_key`・`gemini_payg_api_key`・`protected_values`）、Codexの接続先（`codex_credits_provider`・`codex_payg_provider`）、従量課金のアカウント名（`claude_payg_account`・`codex_payg_account`・`gemini_payg_account`）、アカウント名がない端末の従量課金の週次上限（`claude_payg_weekly_budget_usd`・`codex_payg_weekly_budget_usd`・`gemini_payg_weekly_budget_usd`） |

- 従量課金の週予算変更: ブラウザーでは`atk serve`の「設定」→「利用枠」から端末の行へ米ドルで入力して保存する。
  同じ従量課金アカウント名で同じprivate-notesを使う端末は1つの行にまとまり、保存した値を全端末で使う（一時指定か環境変数で上書きした端末があれば、どの端末も上書きした値と保存した値の小さい方で判定する。資格情報と接続先は共有先へ複製しない。認証の用意は[認証の用意](claude-code-connections.md#認証の用意)）
- 別端末でのリポジトリ関連付け: 共有済みのリポジトリはcloneを1コマンドで関連付けられる（`origin`が異なる場合は関連付けない。新規端末で巡回するときは`--process-loop`を追加）

```bash
atk config repos set github.com/example/project --path ~/project
```

- 同期の挙動と競合解決: remoteがない間も`atk-config.json`へ保存・commitし、同期先ができたら反映する（private-notes自体がない端末はすべて端末保存）。
  オフライン中の変更は同期先の上へ載せ直し、他端末が変えた別キーは保持、同じキーの競合は先に同期先へ届いた値を優先する（使われなかったキー名だけ警告表示。必要なら`atk config set`で再設定）
- ローカル専用登録と自動移行: `path`のない登録は「この端末には未登録」、`origin`のない登録は「この端末だけ」と表示される。
  旧形式の端末`config.json`に残る共通値は、次の`atk`実行時に自動で共有設定へ移行する（共有側と競合時は共有側を優先し、不採用の端末値は警告と設定画面に表示。共有側で削除済みの登録は端末からも削除）
- 優先順位: 環境変数と一時指定は保存値より優先する

### 公開前に非公開の語を確かめる

設定画面で `private_terms` を検索し、公開したくない語をJSONの文字列配列で保存する。
CLIの例は `atk config set private_terms '["架空の語","Qz"]'`。
実際の語をシェル履歴に残したくない場合は画面を使う。
一覧はprivate-notesで共有し、環境変数では上書きせず保存値だけを使う。
空の配列に戻すと照合しない。

dotfilesのpre-pushとエージェントのgh投稿前に、大文字と小文字を区別せず部分一致で調べる。
検出したら、表示された場所を直して再実行する。
非公開と確認できた宛先への送信は調べない。
一覧が空か読めなければ未照合と表示し、送信を妨げない。
エージェントのgh投稿前の照合は、Issue・PR・Release・gist・ラベルと、リポジトリの説明の文面を対象にする。
gistは作成と編集の両方を照合する。
BashとPowerShellの両方で働く。
Bashでは、直接書いた文面と`--body-file`などのファイルのほか、同じコマンドで値を入れた変数、`$(cat ファイル)`、ヒアドキュメント、呼び出した関数の中も読む。
PowerShellでは、直接書いた文面と`--body-file`などのファイルを読み、変数と`(Get-Content ファイル)`は読まない。
読めない内容があれば、照合していない箇所をエージェントへ知らせ、送信は妨げない。

既存のpre-pushフックは自動で置き換わらない。
dotfilesのpre-pushで `scripts/check_plugin_version.py --pre-push "$@"` のようにリモート名と送信先URLを渡しているか確認する。
引数がなければ語を照合しない。
prekがある開発端末では、`update-dotfiles`がpyfltr、pytilpack、GLATasks、lc、gv、.githubにも語を照合するpre-pushを入れる。
対象はこの端末で登録した`path`とリポジトリが一致し、既存のpre-pushがない作業ツリーである。
未登録なら`atk config repos set <リポジトリ> --path <パス>`で登録し、再度更新する。
ただし、`core.hooksPath`がGit共通ディレクトリの外を指す場合は、既存のpre-pushがなくても自動では導入しない。
更新時に、pre-pushの場所の確認か既存のpre-pushへの照合の追加を促す案内が出た場合だけ、そのリポジトリの担当へ照合の追加をAWIで依頼する。
自動導入済みで案内が出ない場合は依頼しない。
担当は送信元の作業ツリーで次のコマンドを実行し、失敗したら送信を止める。
既存の検査も標準入力を読む場合は、更新する参照の一覧を一度保存し、両方の検査へ同じ入力を渡す。

```sh
uv run --frozen --project "$HOME/dotfiles" python "$HOME/dotfiles/scripts/check_push_terms.py" "$2" || exit 1
```

`$2`はGitがpre-pushへ渡す送信先URLである。
dotfilesを別の場所に置いた場合は両方のパスを読み替える。

dotfilesを登録した環境でprocess-loopが定期照合するのは、dotfiles、pyfltr、pytilpack、GLATasks、lc、gv、.githubの公開投稿である。
Issue・PR・Releaseの題名と本文、IssueとPRのコメント、PRのレビュー本文とレビューコメントを調べる。
該当する投稿の場所は各リポジトリ宛ての報告UWIで知らせる。
本文や編集履歴は自動で変更しない。
実行前に読めなかった内容や、ブラウザー・`ssh`先・`curl`からの投稿は次の照合まで公開されることがある。
gist、ラベル、リポジトリの説明は、投稿前だけが対象である。
巡回停止中は確認できない。
他者のリポジトリは投稿前だけが対象で、画像や添付の中は調べない。

### 未知の設定キーと重複保存の扱い

廃止キーや未知キーが`config.json`・`atk-config.json`に残っていても、読み込み時に無視する。
共有設定キーがローカル`config.json`にも重複している場合は共有設定の値を使い、ローカル値は[設定の共有](#設定の共有)の自動移行で整理する。
