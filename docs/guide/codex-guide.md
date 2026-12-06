# Codex利用ガイド

モデルと接続の設定は、`atk serve`の「設定」からも変更できる。

Codexはagent-toolkitの標準構成に含まれる。
ローカル端末ではdotfiles全体（`update-dotfiles`）がCodexプラグインと共有スキルを設定し、単体インストーラーが設定するのはagent-basicsだけである。
概要と導入・初回確認は[agent-toolkitのREADME](../../agent-toolkit/README.md)、共通の詳細操作は[agent-toolkit利用ガイド](claude-code-guide.md)を参照。
本書はCodexに固有の操作と注意をまとめる。

単体インストーラー（agent-basicsだけを導入する）は既存の`~/.codex/AGENTS.md`を保護するため、dotfiles固有のグローバル`AGENTS.md`と共有リンクを配置しない。
dotfilesユーザーは`update-dotfiles`または`chezmoi apply`で、Codex向け`AGENTS.md`（dotfilesの個人用の規範）、スキルのリンク、プラグインをまとめて設定する。
配布される構成と規範の届け方は[architecture-agents-codex.md](../development/architecture-agents-codex.md#codex向けの配布構成)を参照。

## モデル別ランチャー

`astra`、`sol`、`terra`は、ローカルの通常起動で使うCodexからモデル一覧を取得し、対応する系列で利用可能な最新モデルを選ぶ。
`--model VALUE`、`--model=VALUE`、`-m VALUE`でモデルを指定すると、一覧を取得せずに指定をそのまま渡す。
系列のモデルが見つからないか一覧を取得できない場合は起動を中止する。
接続とログインを確認するか、完全なモデルIDを指定する。
ヘルプ、バージョン表示、補完、ログインなどの管理操作にも一覧は不要である。

一覧を取得する時は、指定されたprofile、作業ディレクトリ、設定を使う。
外部接続先の一覧を取得できない場合は、完全なモデルIDを明示する。
OSS providerや`-c model_provider=...`でOpenAI以外のproviderを選んだ場合は、ランチャーからモデルを補わない。

`sol --help`などはランチャー自身のヘルプを表示する。
本体のヘルプは`codex --help`で表示する。
補助入口ではApps、リモートプラグイン、画像生成などの追加機能を停止し、手動導入のプラグインやMCPを保つ。
先頭の`--full`は今回の停止を加えず、普段のCodex設定で起動する。

## daemon再起動後の作業継続

通常の`codex`は公式CLIを起動する。
自動復旧を使う場合は`dotfiles-codex`、`sol`・`astra`・`terra`、または`codex-medium`・`codex-xhigh`から対話を開始する。
これらの入口は、管理daemonの再起動後に同じ端末・会話・作業ディレクトリで進行中の仕事を再開する。
通常終了・Ctrl+C・完了済みの仕事は再実行しない。
権限と承認の方針を保持し、再起動前の承認リクエストへの応答を新しいリクエストへ転用しない。
新しい承認や認証が必要な場合は、Codexの表示に従って操作する。

`atk run-skill`の非対話Codexと`agents_server`の委譲先はdaemonの再起動の後も作業を続ける（仕組みは[Codexの実行基盤の設計](../development/design-hosts-codex-runtime.md)を参照）。
再開した親の委譲先の結果も、元の親へ届く。
自動復旧が失敗した場合は表示された診断を確認し、`codex doctor`で状態を調べてから`codex resume`で元の会話を選ぶ。
明示した`--remote`や`--no-daemon`の接続管理は、その指定に従う。
Windowsで公式CLIを導入した後は、新しい端末を開いて更新されたPATHを使用する。
終わった委譲先はアーカイブに移るため、手で開くときは`codex unarchive <thread ID>`を実行してから`codex resume <thread ID>`で開く。
自分で始めた会話は変わらず、既存の委譲先をまとめて移すこともない。

## プラグイン更新の反映

Codex向けプラグインは`update-dotfiles`または`chezmoi apply`で更新する。
通常利用では正規の`ak110-dotfiles`から導入する。
作業ツリーに表示される`ak110-dotfiles-development`は開発用であり、通常利用のために有効化する必要はない。
dotfiles全体を導入しない環境では、OSに合う単体インストーラー（`install-claude.sh --basics-only`・`install-claude.ps1 -BasicsOnly`）がGitHubから正規配布物のagent-basicsを取得する。
agent-toolkitは単体インストーラーで導入できず、Codexへはdotfilesの通常更新で導入する。
どちらの方法でも明示的に無効にしたプラグインは再有効化しない。
実行中のセッションは更新前のプラグインを使い続ける。
更新したプラグインは新しいセッションで使う。
通常のキャッシュ整理では、導入時刻が新しい3件、現在有効なバージョン、更新先のバージョンを候補から外す。
使用中か使用の可能性が残るキャッシュも保持する（[通常整理の候補選定と参照判定](../development/design-hosts-plugin-lifecycle.md#codexの通常整理)を参照）。
再開した会話の履歴が回収済みのキャッシュを参照している場合は、その中のスキルなどのファイルを読めないため、新しいセッションで続ける。
agent-toolkitの追加・更新後も、実行中の共有daemonは自動では停止・再起動しない。

Codexのコマンド実行から`update-dotfiles`を起動すると、更新を独立したjobへ分離する。
起動元がdaemon再起動で終了しても、jobは更新処理を継続して出力と終了コードを保存する。
再開した同じ会話では次のコマンドで最新の自己jobの結果を確認できる。

```bash
update-dotfiles job
```

別の端末や会話からは、開始時に表示されたUUIDを指定して`update-dotfiles job <UUID>`を実行する。
これらのコマンドは保存済みの出力と終了状態を取得し、更新を再実行しない。
未完了の場合は表示された同じUUIDで後から再取得する。

更新が延期または失敗した場合は、`update-dotfiles logs`で原因と次の操作を確認し、表示された操作（Codexの終了と`update-dotfiles`の再実行など）を行う。

更新後の再起動は、対象daemonの全クライアントを管理できる保守時間に実施する。
新規接続を止め、すべての進行中の作業が終わるまで待つ。
その後に次のコマンドで接続を判定し、接続が無い時だけ再起動する。
LinuxとWindowsで同じコマンドを使い、Windows PowerShell 5.1からも直接実行できる。

```bash
codex-daemon-restart
```

| 判定 | 表示と動作 | 終了コード | 次の操作 |
| --- | --- | --- | --- |
| 接続なし | 再起動し、`codex app-server daemon restart`の終了コード0と`status`の`restarted`を確かめる | 0 | 不要 |
| daemonが停止中 | 再起動しない | 0 | 不要（次に起動するCodexが更新後のプラグインを読む） |
| 実行元以外の接続あり | 接続元のプロセスを示して再起動しない | 2 | 接続元の会話が終了した後に再実行する |
| 接続は実行元だけ | 再起動しない | 2 | Codex以外の実行元（Claude Codeやssh）から再実行するか、実行元の会話の終了後に再実行する |
| 無接続を確定できない | 理由を示して再起動しない | 2 | 理由を解消した後に再実行する |
| 再起動の失敗 | 診断を示す | 1 | 下の失敗時の手順 |

判定だけを行う場合は`codex-daemon-restart --check`を実行する（接続が無ければ終了コード0で、再起動しない）。
判定の手段はOSで異なる。

- Linuxは、daemonが待ち受けるソケットに確立した接続を`/proc/net/unix`で数え、接続相手のプロセスを`ss`で示す。
- WindowsはAF_UNIXの接続をOSから数えられないため、稼働中のCodexのうちdaemonへ接続し得る起動形（引数なしの対話起動、`resume`、`app-server proxy`など）を接続とみなす。
  `exec`、独自のApp Server（`app-server --stdio`など）、`--no-daemon`、`unix:`以外への`--remote`は数えない。
  接続していないCodexを数えることがあり、その場合は延期になる。
- Codexの会話から実行すると、実行元の会話の接続を1件として他の接続と分けて示す（どの接続が実行元かはOSから区別できない）。
- リモート操作が有効なdaemon（起動引数`--remote-control`、`~/.codex/app-server-daemon/settings.json`の設定）では遠隔の接続を手元から数えられないため、無接続を確定できないとして延期する。

`daemon version`と`thread/loaded/list`は接続しているクライアントの一覧ではなく、無接続の確認には使えない（[daemonの再起動の確認](../development/operations-codex.md#daemonの再起動の確認)を参照）。

`codex-daemon-restart`を使わずに再起動する場合は、上と同じ判定で接続が無いことを確かめ、実行直前に`codex app-server daemon version`の応答で稼働中であることを確かめてから実行する。
Bashでは`codex app-server daemon restart`を実行する。
Windows PowerShell 5.1（`ssh-unelevated`で実行する場合を含む）では、次のように実行する（理由は[daemonの再起動の確認](../development/operations-codex.md#daemonの再起動の確認)を参照）。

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

この手順では`$restartExit`が再起動コマンドの終了コードである。
終了コードが0で、JSON応答の`status`が`restarted`なら再起動は成功した。
失敗した場合は診断と対象daemonの状態を確認する。
停止したままで、同じ保守条件が続いている場合に限り、`codex app-server daemon start`で起動する。
Windows PowerShell 5.1で起動し直す場合も、上のブロックの`restart`を`start`に置き換えて使う。
終了コード0とJSONの`status`が`started`であることを確認し、`codex app-server daemon version`で疎通を確かめる。

## フックの信頼確認

`update-dotfiles`は、正規に配布したことを確認できたCodexフックの信頼を登録する。
プラグインのバージョンを更新しない実行でも、導入済みのフックが配布元と同じ内容なら信頼を登録し直す。
この場合、手動操作は不要である。
稼働中のCodexが更新前のプラグインを使っていて回収できない場合は、`/hooks`ではなく延期の案内が出る。
Codexのセッションを全て終了してから`update-dotfiles`を再実行する。
別の経路で変更した定義や、正規配布として確認できなかった定義は自動登録しない。
Codexが未信頼と表示した場合や更新時に信頼の案内が出た場合は、変更内容を確認し、意図した定義だけを次の手順で信頼する。

1. Codexの会話の入力欄に`/hooks`を入力して実行する。
2. agent-toolkitの未信頼・変更済みフックを選び、表示された定義を確認して信頼する。
3. そのセッションを終了し、新しいセッションを開始する。
4. 新しいセッションで「起動時に`atk-mode`の起動を求める通知を受け取ったか確認して」とエージェントへ尋ねる。

`/hooks`はCodex内の操作であり、PowerShellやbashへ入力するコマンドではない。
入口の起動を求めるSessionStartフックはセッション開始時に実行されるため、信頼した後にもう一度新しいセッションを開始する。
daemonへの更新を反映する手順は[プラグイン更新の反映](#プラグイン更新の反映)を参照。

フックの判定内容とClaude Codeとの差は[design-hooks-host-support.md](../development/design-hooks-host-support.md#フックごとの処理とcodexの対応範囲)を参照。

## CodexのサブスクとAPI接続先

`agents_server`のCodex委譲先と、Codexで動くオーケストレーターは、サブスクリプションと従量課金APIを役割ごとの固定の使用順で使い分ける。
Codexではクレジットの接続を自動で使わない。
使用順と設定例は、Claudeと共通の[接続の使い分け](claude-code-connections.md#接続の使い分け)を参照する。
本節はCodex固有のprovider定義だけを扱う。

サブスクリプション（`subscription`）ではCodexへ`codex login`でChatGPTログインし、provider `openai`を使う。
従量課金API（`payg`）ではCodexの`config.toml`に接続先とAPIキーの環境変数名をproviderとして定義し、APIキーをその環境変数へ設定する。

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
```

provider IDは同じprivate-notesを使う端末で共有するため、各端末の`config.toml`に同じIDの定義を置く。
APIキーでCodexへログインしている場合は、`openai`を`codex_payg_provider`へ設定する。
API料金は接続先の課金規則に従い、同じ会話の継続にも発生する。
ChatGPTのtokenをAPIキーとして使わない。
候補が使えない場合は診断を確認し、`config.toml`の接続先定義または認証を修正してから再試行する。
直接起動したCodexと`atk run-skill`の接続先は変えない。

## 利用上限後の再開

`atk run-skill`と`agents_server`の委譲先はCodexの利用上限の解除後に自動で作業を続ける。
待つ範囲は`codex_usage_limit_wait`で選ぶ（[工程別モデル設定](claude-code-models.md#工程別モデル設定)を参照）。

ユーザーが端末で`codex`を実行して開いた対話画面は、利用上限の解除後に自動では再開しない。
解除後に新しい発話を送って続ける。

## 週次枠の取り置き

Codexの週次枠を使い果たすと、ユーザーがChatGPTでチャットできなくなる。
`agents_server`は、週次の使用率が契約プランの閾値（promaxで95%、Pro 200で87.5%、Pro 100で75%、Plus以下と不明なプランは50%）に届いたら、サブスクリプションを使うCodexの委譲を新規に起動せず、既存の会話の新しいturnも開始しない。
法人向けプラン名の末尾が`_promax`・`_pro`・`_prolite`のものも、対応する個人プランと同じ閾値で扱う。
新規の起動はClaudeなど次の候補へ進み、既存の会話への送信は理由と次回のリセット時刻を返す。
実行中のturnは止めない。
閾値と現在のプランは`atk config usage`の「Codex週次の取り置き」で確かめる。
リセット権を自動で使う機能は無い。

## Codex CLI本体

dotfilesユーザーでは、`chezmoi apply`後の処理がCodexの公式インストーラーを非対話で実行し、Codex本体を導入・更新する。
公式インストーラーで導入したCodexに置き換えた後は、miseで導入したCodexを自動で除去する。
認証情報、設定、セッションは除去しない。
Windowsでは、公式インストーラーが導入したCodexが実行中の場合は停止せず、導入、更新、古いパッケージの整理を次回へ延期する（延期の判定は[Codex CLI本体の整理](../development/operations-codex.md#codex-cli本体の古いバージョンの整理)を参照）。
miseで導入した除去対象のCodexを実行中なら、その除去だけを次回へ延期する。
デスクトップアプリ、app-server daemonとその更新処理、npxで起動したCodexは延期の理由にしない。
除去を延期した場合は、除去対象の配置から起動したと確認できたプロセスを終了する。
その後、表示された削除コマンドをPowerShellで実行する。
除去を延期した起動ファイルがPATHで先に見つかる間は、表示された更新済みの起動先（`dotfiles\bin\codex.cmd`）をフルパスで指定する。
npmやpnpmで導入したCodexとその起動ファイルは自動では削除しない。
公式とは別の起動ファイルがPATHで先に見つかる間は、警告に表示された公式の起動先をフルパスで指定する。
npmやpnpmで導入したCodexが不要と確認できた場合だけ、次の順に手動で削除する。

1. npmやpnpmで導入したCodexが実行中なら終了する。
2. パッケージ内や同名の起動ファイルから、自分で配置・編集したファイルを退避する。
3. 警告に表示された削除コマンドを実行する。

削除コマンドが表示されない警告では、警告が示すnpmや`package.json`を直してから`update-dotfiles`を再実行し、削除コマンドが表示された場合だけ実行する。
本体が見つからない起動ファイルは、不要と確認できたものだけ別の場所へ移す。

WindowsではPowerShell 7の利用を推奨する。
Windows PowerShellでは、環境によって公式インストーラーが使う`Get-FileHash`を解決できず、導入に失敗する。

`CODEX_HOME`を設定する場合は、インストーラーの実行前にそのディレクトリを作成しておく。
実行時に`CODEX_HOME`で設定・認証・会話の保存先を切り替えても、導入済みのCodex本体を使用する。
`CODEX_INSTALL_DIR`を設定すると、`codex`コマンドをそのディレクトリへ配置する。

### 完成済みパッケージの整理

次のコマンドで、蓄積したCodex本体とapp-server daemonの旧パッケージを整理できる。

```bash
prune-codex-packages
```

現在の選択先、直前の選択先、稼働中のCodexが使っているパッケージは保持する。
WindowsでCodexのセッションが実行中の場合は、整理を次回へ延期する。
常駐するapp-server daemonと更新処理は延期の理由にせず、使っているパッケージを保持して整理する。
現在と直前の選択先に当たらなくなり、使用も終了したパッケージは、同じコマンドを再実行すると整理できる。
整理はCodex本体の導入後と自動更新の周期にも実行される。
失敗した場合は出力に示された原因を解消して再実行する。
引数は`prune-codex-packages --help`で確認できる。
