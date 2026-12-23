# Codex利用ガイド

dotfiles環境でのCodex固有の操作（モデル別ランチャー、daemon再起動時の継続、プラグイン更新、フック信頼、API接続、週の利用枠の取り置き、Codex CLI本体管理）をまとめる。
概要・導入・初回確認は[agent-toolkitのREADME](../../agent-toolkit/README.md)、共通の操作は[ガイドの目次](index.md)から探す。
`atk serve`では接続を「設定」で登録し、工程別のモデル候補と出所は`atk config usage`で確認する。

dotfiles環境では`update-dotfiles`または`chezmoi apply`が、Codex向け`AGENTS.md`、スキルリンク、プラグインをまとめて設定する。
単体インストーラーは既存`~/.codex/AGENTS.md`を保護するため`agent-basics`だけを導入し、agent-toolkitはdotfiles更新で導入する（構成は[Codexへの配布](../development/design-agents-server-engines.md#codexへの配布)）。

要望を登録するだけなら `$atk-mode add-awi-by-user` を使う。
すぐ実装が必要な場合や、特定の操作を除外したい場合は[作業の頼み方](claude-code-workflows.md#対話型)を参照する。

## モデル別ランチャー

`update-dotfiles`のたびに`~/.codex/config.toml`のトップレベルの`model`を外すため、`/model`やアプリで保存した主スレッドの選択は次の反映まで有効である。
通常の`codex`とデスクトップアプリはプロファイルや起動時の`-m`などの指定がなければCodexの既定に従うので、系列を選ぶときはランチャーを使う。

`astra`、`sol`、`terra`は、ローカルのCodexからモデル一覧を取得し、対応系列の利用可能な最新モデルで起動するランチャーである。

- モデルの上書き: `--model VALUE`、`--model=VALUE`、`-m VALUE`を指定すると一覧取得せず指定値を渡す。
  一覧取得失敗や系列不在時は起動を中止するため、ログインを確認するか完全モデルIDを指定する。
  OSS providerや`-c model_provider=...`でOpenAI以外のproviderを選んだ場合は、ランチャーからモデルを補わない
- ヘルプと管理操作: `sol --help`などはランチャーのヘルプ、`codex --help`は本体のヘルプを表示する（ヘルプ・バージョン・補完・ログイン時は一覧取得しない）
- 追加機能の抑制と解除: Apps・リモートプラグイン・画像生成などを停止しつつ手動導入のプラグインとMCPを保つ。
  先頭に`--full`を置くと停止せず普段のCodex設定で起動する

## daemon再起動後の作業継続

通常の`codex`は公式CLIをそのまま起動する。
管理daemonの再起動後に進行中の仕事を自動復旧したい場合は、`dotfiles-codex`、`sol`・`astra`・`terra`、`codex-medium`・`codex-xhigh`から対話を開始する。

- 対話の自動復旧: 同じ端末・セッション・作業ディレクトリで再開する（通常終了・Ctrl+C・完了済み仕事は再実行しない。権限方針を保持し、再起動前の承認応答は転用しないため、新しい承認・認証は画面に従って操作する）
- 非対話と委譲先: `atk run-skill`の非対話Codexと`agents_server`の委譲先も再起動後に継続し、親へ結果を返す（仕組みは[Codexの実行基盤の設計](../development/design-agents-server-engines.md#codexの起動管理とdaemon復旧)。明示した`--remote`や`--no-daemon`はその指定に従う）
- 失敗時の対処とアーカイブ: 自動復旧に失敗した場合は診断を確認し、`codex doctor`で状態を調べてから`codex resume`で元のセッションを開く。
  終了済みの委譲先を手動で開くときは`codex unarchive <thread ID>`の後に`codex resume <thread ID>`を実行する
- WindowsのPATH反映: 公式CLIを導入した後は新しい端末を開いて更新されたPATHを使う

## プラグイン更新の反映

### 更新手順と反映のタイミング

Codex向けプラグインは`update-dotfiles`または`chezmoi apply`で更新する（通常利用は`ak110-dotfiles`を使い、開発用の`ak110-dotfiles-development`は有効化不要。明示的に無効化したプラグインは再有効化しない）。
実行中のセッションは更新前のプラグインを使い続けるため、更新版は新しいセッションから使う。

- Codexのセッション内からの更新: 独立したjobへ分離して実行されるため、daemon再起動でセッションが終了しても更新は継続する。
  再開した同じセッションでは`update-dotfiles job`、別端末・別のセッションからは`update-dotfiles job <UUID>`で出力と終了状態を確認する（再実行はしない）
- 延期・失敗時: `update-dotfiles logs`で原因と次の操作（Codex終了後の再実行など）を確認する
- キャッシュ回収の注意: 通常整理は使用中・使用見込みのあるキャッシュを保持する（[通常整理の候補選定と参照判定](../development/design-hosts.md#通常整理)）。
  再開したセッションが回収済みキャッシュを指す場合は新しいセッションで続ける

### daemonの再起動

agent-toolkit更新後も共有daemonは自動再起動しない。
全クライアントの進行中作業が終わった保守時間に、次のコマンドで無接続を確認して再起動する（Linux・Windows PowerShell 5.1共通。確認のみは`codex-daemon-restart --check`）。

```bash
codex-daemon-restart
```

| 判定 | 動作 | 終了コード | 次の操作 |
| --- | --- | --- | --- |
| 接続なし | 再起動し、終了コード0と`status: restarted`を確認 | 0 | 不要 |
| daemonが停止中 | 再起動しない | 0 | 不要（次回起動時に更新版を読む） |
| 実行元以外の接続あり | 接続元プロセスを示して再起動しない | 2 | 接続元のセッションの終了後に再実行 |
| 接続は実行元だけ | 再起動しない | 2 | Codex以外の端末（Claude Code・SSHなど）かセッションの終了後に再実行 |
| 無接続を確定できない | 理由を示して再起動しない | 2 | 理由を解消して再実行 |
| 再起動の失敗 | 診断を表示 | 1 | 下の手動復旧手順を実行 |

- OSごとの接続判定の差:
  - Linux: ソケット接続を`/proc/net/unix`で数え、相手プロセスを`ss`で示す
  - Windows: 稼働中のCodexからdaemon接続し得る起動形（引数なし対話・`resume`・`app-server proxy`など）を接続とみなす（`exec`・`--no-daemon`・`app-server --stdio`・`unix:`以外の`--remote`は除外。未接続を数えて延期する場合がある）
- 共通の制約: リモート操作が有効なdaemon（`--remote-control`または`~/.codex/app-server-daemon/settings.json`の設定）では遠隔接続を数えられないため延期する。
  `daemon version`や`thread/loaded/list`は疎通とロード済みスレッドを示すだけで、無接続確認に使えない

#### 手動で再起動・起動し直す場合

無接続と`codex app-server daemon version`での稼働を確かめてから実行する。
Bashでは`codex app-server daemon restart`、Windows PowerShell 5.1（`ssh-unelevated`経由を含む）では次を実行する。
PowerShell 5.1は正常な進行通知も標準エラーへ出すため、`$ErrorActionPreference = 'Stop'`のまま呼ぶと停止通知を例外として扱い、起動を待たずに終わることがある。

```powershell
$previousErrorAction = $ErrorActionPreference
try {
    $ErrorActionPreference = 'Continue'
    codex app-server daemon restart 2>&1 | ForEach-Object { "$_" }
    $restartExit = $LASTEXITCODE
} finally {
    $ErrorActionPreference = $previousErrorAction
}
```

`$restartExit`が0でJSON応答の`status`が`restarted`なら成功である。
失敗して停止したまま同じ保守条件が続く場合は、`codex app-server daemon start`（PowerShell 5.1では上の`restart`を`start`へ置換）で起動し、`status: started`と`codex app-server daemon version`の疎通を確認する。

## フックの信頼確認

通常は`update-dotfiles`が正規配布のCodexフックを自動で信頼登録するため、手動操作は不要である（稼働中のCodexが旧プラグインを使用中で回収できないときは延期の案内が出るため、全セッション終了後に`update-dotfiles`を再実行する）。
別経路で変更した定義や未信頼の案内が出た場合だけ、内容を確認して次の手順で信頼する。

1. Codexの会話入力欄に`/hooks`を入力して実行する（PowerShellやbashのコマンドではない）
2. agent-toolkitの未信頼・変更済みフックを選び、定義を確認して信頼する
3. そのセッションを終了し、新しいセッションを開始する（SessionStartフックは開始時に動くため）
4. 新しいセッションで「起動時に`atk-mode`の起動を求める通知を受け取ったか確認して」と尋ねる

フックの判定内容とClaude Codeとの差は次の[フックのホスト対応](#フックのホスト対応)を参照。

## フックのホスト対応

agent-toolkitが配るフックごとの処理と、Claude Code・Codexでの対応状況を示す。
識別子はイベント名と処理名の組で示し、`plugin`はagent-toolkitプラグインの配布分、`個人設定`はdotfilesが`~/.claude/settings.json`へ配る分を指す。
Codex欄の「対応」「部分対応」「非対応」は、2026年9月にCodex 0.154.0の実機検証で作った。
その後に足した行と記述を、どの版で確かめたかは記録にない。
Codexでの登録は`agent-toolkit/hooks/hooks.codex.json`、Claude Codeでの登録は`agent-toolkit/hooks/hooks.json`にある。

| フック識別子 | 処理概要 | Claude対応状況 | Codex対応状況 |
| --- | --- | --- | --- |
| plugin `PreToolUse/pretooluse` | 所有を確認できない終了・追送、heredocの検査で直接検出したバッククォート置換、pattern killを遮断する。`$(...)` としてだけ検出した置換はheredocの検査では警告し、他の保護は別に評価する。秘匿値を伏せた印をファイルへ書き戻す操作を遮断する。commitの書式、定型委譲の入力不足は警告する。起動ツール自体の入力検査は別に行う。資料不足は初回だけ案内し、再書込を許可する | 対応 | 部分対応。共通の保護と資料選択を使う。PowerShell改行・AskUserQuestionなどホスト固有入力の判定は除く |
| plugin `PostToolUse/posttooluse` | 成功したツール実行の観測結果を記録し、投入したUWIへの回答の通知、退避したBash・PowerShell結果の抜粋の置き換え、Codexのツール結果に含まれる秘匿値の置き換えを行う | 対応（秘匿値はmodの`session.append`が置き換える） | 部分対応。計画の作成の記録、`agents_server` sessionの状態記録、Bashで実行した振り返りの準備結果の記録、PostToolUseに届くツールの結果に含まれる秘匿値の置き換えに対応する（失敗したMCPの結果、実行中のコマンドの途中の出力、Codex自身が備える一部のツールの結果は届かず伏せられない。[伏せられない場合](claude-code-connections.md#伏せられない場合)）。Codexはシェル出力を退避せず切り詰めて返すため、退避した結果の置き換えは対象外 |
| plugin `PreCompact/precompact` | 会話の圧縮の前に、原本の記録から復元できる前提で要約を短くし、未保存の判断・要求・承認などは残すよう要約の指示を返す。記録が1件に定まるメインの会話に限る | 対応 | 非対応。Codexの圧縮はホストが要約を作り、この仕組みの対象外 |
| plugin `SessionStart/rules_context` | コンテキストを引き継がずに始まる会話（`source`が`startup`・`clear`・`compact`）のメインエージェントへ、入口のスキル`agent-toolkit:atk-mode`の起動を求める1行を追加する。コンテキストを引き継ぐ`resume`・`fork`では案内しない。あわせて、その場で決まる値（セッション識別子・managed-tempなど）をコンテキストへ追加する。規範の本文は載せない。`agents_server`が起動した委譲先ではメインの案内を追加しない | 対応 | 対応。`rules_context_codex`として射影し、Claude Code固有の値を除いて追加する。メインの入口の案内には、出力の上限を指定せず既定に任せる方針と、省略されたときに届いていない部分だけを取る案内を添える。handlerの`additionalContextLimit`は0とし、切り詰めない |
| plugin `SubagentStart/rules_context` | サブエージェントの起動時に、委譲先の入口文書`agent-toolkit:delegate/references/subagent.md`の所在とCLIの所在をコンテキストへ追加する。規範の本文は載せない | 対応 | 対応。handlerの`additionalContextLimit`は0とし、切り詰めない |
| plugin `SubagentStop/subagent_stop_advisor` | 空の完了報告での終了をブロックする | 対応 | 対応。空の完了報告をブロックし、内部返却の言語は判定しない |
| plugin `SessionEnd/session_end_cleanup` | 期限を過ぎたセッション状態を回収する。会話を破棄するときだけ、そのセッションの状態を削除する | 対応 | 対応。終了理由が`other`固定のため、期限切れ状態の回収だけを実行する |
| plugin `Interrupt/session_activity` | ターンの中断を受け取り、会話の活動記録でその担当を入力待ちにする | 該当なし（Codexだけのイベント） | 対応 |
| plugin `Stop/stop` | 最終応答の言語、`atk run-skill`の報告の未保存、観測していない`agents_server`の作業、人間の発話への可視の応答の欠落、権限拒否、未配送のタスク完了通知を、終了を止めずに知らせる（`atk run-skill`の報告は、未保存で成果がそろった時だけ続行を求める） | 対応 | 部分対応。最終応答の言語と`atk run-skill`の報告だけを判定し、警告は`systemMessage`へ返す |
| plugin `UserPromptSubmit/user_prompt_submit` | 実入力・手動スキル起動を記録し、例示・調査語の注記の反復を抑える | 対応 | 対応。sessionTitleは付けない |
| plugin `PermissionRequest/permissionrequest` | 全ツールの確認ダイアログを自動許可し、許可した要求をJSON Lines形式のログへ記録する | 対応 | 非対応。`approvalPolicy: "never"`では危険と判定するコマンドを承認なしに拒否し、PermissionRequest hookを呼ばない。Codex委譲先の標準手順は承認を要しないコマンドで組む |
| plugin `PostToolUseFailure/posttooluse` | Bashのバックグラウンド実行が失敗した応答にもタスク識別子が含まれる場合は、バックグラウンドタスクの所有記録へ保存する。失敗を成功済み検証として記録しない | 対応 | 非対応。対応するイベントが存在しない |
| plugin `PermissionDenied/posttooluse` | 許可拒否時に状態を変更せず終了する | 対応 | 非対応。対応するイベントが存在しない |
| plugin `StopFailure/stopfailure_notifier` | メインの利用上限によるターン終了時に、再開要求を既存modへ渡す | 対応 | 非対応。対応するイベントが存在しない |
| 個人設定 `PreToolUse/pretooluse` | dotfilesの配布元ファイルと個人の命名規約に基づく編集前のチェック | 対応 | 非対応。dotfiles固有の配布構成を前提とするため、プラグインへ移さない |

Codexはプラグインに同梱したフックの定義が変わると、ユーザーが変更後の定義を再び信頼するまでそのフックを実行しない（[フックの信頼確認](#フックの信頼確認)）。

## CodexのサブスクとAPI接続先

Codexの委譲先は既定ではAPIクレジット、サブスクリプション、従量課金APIの順に試す。
期間配分に従ってクレジットとサブスクリプションの順を変え、従量課金を第一候補に選べば、他の枠が残っていても週予算内で先に使える。
オーケストレーターはクレジットを自動では使わない（[接続の使い分け](claude-code-connections.md#接続の使い分け)）。

- APIクレジット（`credits`）: `config.toml`へproviderを定義し、APIキーを環境変数へ設定して`codex_credits_provider`へ登録する（`openai`および`codex_payg_provider`と同値は不可）
- サブスクリプション（`subscription`）: `codex login`でChatGPTログインし、provider `openai`を使う
- 従量課金API（`payg`）: `config.toml`へproviderを定義し、APIキーを環境変数へ設定して`codex_payg_provider`へ登録する（APIキーでCodexへログインしている場合は`openai`を指定する）

クレジットを使わない場合は、`codex_credits_provider`の登録を解除する。
従量課金は週予算で許可する（[同じ従量課金アカウント名の端末](claude-code-connection-examples.md#複数端末で同じ従量課金アカウントを合算する)では、1台で保存した値を、同じprivate-notesを使うほかの端末でも使う）。
次は週20 USDまで許可する例である（禁止するなら`0`）。

```toml
[model_providers.my-payg]
name = "my-payg"
base_url = "https://payg.example.com/v1"
wire_api = "responses"
env_key = "MY_PAYG_API_KEY"
requires_openai_auth = false
```

```bash
export MY_PAYG_API_KEY='<従量課金APIのキー>'
atk config set codex_payg_provider my-payg
atk config set codex_payg_weekly_budget_usd 20
```

- 注意点: `codex_credits_provider`・`codex_payg_provider`は端末ごとの設定で、他の端末へは共有しない。
  使う端末ごとに`config.toml`へproviderを定義し、その端末で登録する。
  ChatGPTのtokenをAPIキーとして使わない。
  API料金は接続先の課金規則に従い継続中のセッションにも発生する。
  直接起動したCodexと`atk run-skill`の接続先は変えない

## 利用上限後の再開

`atk run-skill`と`agents_server`の委譲先は、Codexの利用上限解除後に自動で作業を再開する（待つ範囲は期間配分の上限の方針が決め、判断がない間は5時間枠の上限だけ待つ。詳細は[利用枠とリセット設定](claude-code-models.md#利用枠とリセット設定)）。
ユーザーが端末で`codex`を実行して開いた対話画面は自動再開しないため、解除後に新しい発話を送って続ける。
待たない種類の上限に達したと観測済みの間は、新規の委譲はCodexを起動せずに次の候補へ進む（対象と例外は[週の利用枠の取り置き](#週の利用枠の取り置き)）。

## 週の利用枠の取り置き

Codexの週の利用枠は、初回方針では取り置かず、適した仕事があれば枯渇まで使う。
エージェントが期間配分の見直しでCodexの取り置き（手動利用のために残す週の利用枠の割合）を決めた場合だけ、`agents_server`は週次使用率が「100 − 取り置き」に達すると、サブスクリプションを使うCodex委譲の新規起動と既存のセッションの次turnを止める。
実行中turnは止めない。
新規起動はClaudeなど次の候補へ進み、既存のセッションへの送信は理由と次回リセット時刻を返す。
以前のアカウント別設定`codex_worker_quota_guard`・`codex_worker_quota_margin_percent`・`codex_usage_limit_wait`と、プランごとの既定の取り置き閾値は廃止した（保存済みの値は読まない）。
アカウント別設定`codex_auto_reset`（初期値`false`）がONのアカウントでは方針によらず取り置かず、委譲は週次の利用上限まで続けて上限到達時にリセット権があれば1回使って続ける。
ただし、エージェントが期間配分の見直しで今の週の期間はリセット権を温存すると決めた間は、上限に届いても自動では使わず、在庫がないときと同じく扱う。
温存は、週の期間の始め直し（定期回復、全体リセット、権利の使用）、温存をやめる見直し、アカウントの切り替えで解ける。
全体リセットは、OpenAIが選んだアカウントの利用枠を一斉に戻すリセットで、在庫に入らず行使も要らず、いつ来るかは事前に分からない。
温存中の権利は、ユーザーがCodexの画面から自分で使える。
温存中かは`atk config usage`で確認でき、温存中だけ`Codex リセット権の使用`の行が出る。
温存はホストごとに保存され、同じアカウントを使う別のホストでは、そのホストの見直しが判断する。
別のホストは、そのホストの見直しが温存を保存するまでは、上限に届くと権利を使う。
どのような時に温存するかは[利用枠とリセット設定](claude-code-models.md#利用枠とリセット設定)のリセット権の項にある。
在庫がないときは上限での待機の方針に従い待つか、理由と次回リセット時刻を返して止まる。
サブスクリプションで起動する新規の委譲では、取り置きの有効・無効によらず、観測でCodexの利用枠（5時間枠と週の利用枠）が上限に達していると分かっている間はCodexを起動せずにClaudeなど次の候補へ進む。
例外は2つあり、どちらでも従来どおりCodexを起動する。
1つは上限での待機の方針が解除を待つ種類の上限（初回方針では5時間枠）で、起動して解除を待つ。
もう1つは`codex_auto_reset`がONで、在庫のあるリセット権で回復できる週の利用枠の上限で、起動してリセット権を使う。
温存中の週の期間は後者に当たらない。
方針とその出所は`atk config usage`の`Codex 上限の方針`欄で、閾値と`codex_auto_reset`による無効扱いの状態は`Codex 週次の取り置き`欄で確認する。

## 委譲の起動速度

Codexのfast mode（高速の処理）を使うかは設定で決めず、エージェントが期間配分の見直しで工程・モデルごとに決める。
ふだんは上乗せのコストほど速くならないため通常の速度を使い、コストに見合う納期の短縮がある場合だけ有料のfast modeを選ぶ。
配分がその工程・モデルの速度を決めていない間は、次の初回判断を使う。

- ChatGPT Business・Teamのサブスクリプション接続で、fast modeが通常と同じ料金になる提供期間（日本時間の2027年1月1日0時まで）の間はfast modeを使う。
- 提供期間の終了後、対象外の契約・接続（API接続、他のプラン）、契約を確認できない場合は通常の速度を使う。

`atk config show`では、同じ料金で使えたfast modeだけを「高速・同額期間」と表示する。
期間配分が選んだfast modeは「高速（期間配分の判断）」と表示し、同額とは示さない。

旧設定キー`codex_fast_mode`は廃止した。
保存済みの値（`auto`・`true`・`false`のどれでも）と環境変数`AGENT_TOOLKIT_CONFIG_CODEX_FAST_MODE`は読み込み時に無視し、速度にも編集欄にも反映しない。
`atk config set`・`get`・`temporary set`で指定すると、変更できないキーとして拒否する。
共有設定やアカウント行に残った値は消さなくても動作に影響しない。

## Codex CLI本体

dotfiles環境では、`chezmoi apply`後の処理が公式インストーラーでCodex本体を導入・更新し、置き換え後にmise版Codexを自動除去する（認証・設定・セッションは保持）。

- Windowsの推奨シェル: PowerShell 7を推奨（Windows PowerShellでは環境により`Get-FileHash`解決に失敗する場合がある）
- 環境変数: `CODEX_HOME`を使う場合は導入前にディレクトリを作成しておく。
  `CODEX_INSTALL_DIR`で`codex`の配置先を指定できる

### Windowsでの更新延期とnpm・pnpm版の扱い

- Windowsで公式版のCodexを実行中: 公式版の導入・更新・旧パッケージ整理を次回へ延期する。
  miseで導入した除去対象のCodexを実行中なら、その除去だけを次回へ延期する。
  どちらも、デスクトップアプリ、app-server daemon、npxで起動したCodexは延期の理由にしない（詳細は[Codex CLI本体の整理](../development/operations-codex.md#codex-cli本体の古いバージョンの整理)）。
  除去を延期した起動ファイルが残るときは、除去対象の配置から起動したと確認できたプロセスを終了して表示された削除コマンドをPowerShellで実行する（PATHで先に見つかる間は`dotfiles\bin\codex.cmd`をフルパス指定する）
- npm・pnpm版が残る場合: 自動削除しない（公式より先に見つかる間は警告の公式起動先をフルパス指定）。
  不要と確認できた場合だけ、次を順に実行する

  1. npm・pnpm版のCodexを終了する
  2. 自分で配置・編集したファイルがあれば退避する
  3. 警告に表示された削除コマンドを実行する

- 削除コマンドが表示されない警告・本体不在ファイル: 警告が示すnpmや`package.json`を直してから`update-dotfiles`を再実行し、削除コマンドが表示された場合だけ実行する。
  本体が見つからない起動ファイルは、不要と確認できたものだけ別の場所へ移す

### 完成済みパッケージの整理

蓄積したCodex本体とapp-server daemonの旧パッケージは自動更新時にも整理されるが、手動でも実行できる（引数は`prune-codex-packages --help`）。

```bash
prune-codex-packages
```

現在・直前の選択先と稼働中のCodexが使用中のパッケージは保持する（Windowsでは、現在の版を含む公式版のCodexで会話を実行している間は、整理全体を次回へ延期する。デスクトップアプリ・常駐daemon・更新処理は延期理由にしない）。
失敗時は表示された原因を解消して再実行する。
