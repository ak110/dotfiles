# agent-toolkit導入ガイド（Agent Plugins・Claude Code・Codex）

本書はagent-toolkitの詳細設定・操作とdotfiles固有の運用を扱う。
概要・導入・初回確認は[agent-toolkitのREADME](../../agent-toolkit/README.md)を参照。

## コンセプト

用途、品質基準との責務分担、AWI・UWIの意味は[README](../../agent-toolkit/README.md)を参照。
入口のスキル`atk-mode`と作業ごとのスキル・フック・MCPを併用する構成と、ホストごとの機能範囲は[対応ホストと機能](../../agent-toolkit/README.md#対応ホストと機能)にまとめている。

## 前提条件

単体導入に必要なCLIは[READMEの前提条件](../../agent-toolkit/README.md#前提条件)を参照。
dotfilesユーザーでは、`chezmoi apply`後の処理がAnthropicの公式インストーラーでClaude Codeを導入・更新する。
Codex CLIの導入・更新も同じ処理で行う。
Windowsでは、公式インストーラーで導入したClaude Codeが実行中の場合、その更新を次回へ延期する。
自分で更新し直す場合は、実行中の作業を終えて該当するClaude Codeを終了してから`update-dotfiles`を実行する。
Codexの更新・除去を延期する条件は[Codex利用ガイド](codex-guide.md#codex-cli本体)を参照。
除去を延期した場合は、除去対象の配置から起動したと確認できたプロセスを終了する。
その後、表示された削除コマンドをPowerShellで実行する。
除去を延期した起動ファイルがPATHで先に見つかる間は、表示された更新済みの起動先をフルパスで指定する。
npmやpnpmで導入したClaude Codeとその起動ファイルは自動では削除しない。
公式とは別の起動ファイルがPATHで先に見つかる間は、警告に表示された公式の起動先をフルパスで指定する。
npmやpnpmで導入したClaude Codeが不要と確認できた場合だけ、次の順に手動で削除する。

1. npmやpnpmで導入したClaude Codeが実行中なら終了する。
2. パッケージ内や同名の起動ファイルから、自分で配置・編集したファイルを退避する。
3. 警告に表示された削除コマンドを実行する。

削除コマンドが表示されない警告では、警告が示すnpmや`package.json`を直してから`update-dotfiles`を再実行し、削除コマンドが表示された場合だけ実行する。
本体が見つからない起動ファイルは、不要と確認できたものだけ別の場所へ移す。

## クイックスタート

### ツールキットのインストール

[READMEの導入](../../agent-toolkit/README.md#導入)にある統合インストーラーを実行し、[導入確認](../../agent-toolkit/README.md#導入確認)と[最初の操作](../../agent-toolkit/README.md#最初の操作)へ進む。
dotfilesユーザーは`chezmoi apply`で同じプラグインを設定する。

### Claude Codeのモデル別ランチャー

`opus`、`sonnet`、`fable`、`poteto-mode`は、それぞれ既定のClaudeモデルを選ぶ。
`--model VALUE`または`--model=VALUE`で指定すると、既定のモデルを渡さない。
`fable`のfallbackと`poteto-mode`のプラグイン設定は変わらない。
`opus --help`などはランチャー自身のヘルプを表示する。
本体のヘルプは`claude --help`で表示する。
モデル別ランチャーは、手動で導入した開発機能を保ちながら、claude.aiの自動連携とChrome連携を止める。
引数の先頭に`--full`を置くと、追加で機能を止めずに起動する。

対話端末で `opus`、`sonnet`、`fable` を使い、`/agent-toolkit:atk-mode` の `add-awi-by-user`、`implement`、`process-user-comments` が終わると、完了報告の表示後にClaude Codeが自動で終了する。
端末に完了報告の本文と再開コマンドが残る。
会話を続けるには、表示されたコマンドを実行する。
無効にするには起動前に環境変数 `AGENT_TOOLKIT_KEEP_SESSION` を設定する（値は任意）。

ユーザーの回答・承認を待つ場合や、未回収の作業や別のセッション内cronが残る場合は終了しない。
自動終了の細かな対象は[完了報告の後の自動終了](../development/operations-claude-settings.md#完了報告の後の自動終了の対象)を参照。

## 詳細設定と操作

- [環境別の導入](claude-code-installation.md)
- [設定確認と工程別モデル設定](claude-code-models.md)
- [接続の使い分け](claude-code-connections.md)
- [接続の設定例](claude-code-connection-examples.md)
- [Claude Codeの推奨設定](claude-code-settings.md)
- [推奨ワークフロー](claude-code-workflows.md)
- [WIの登録と回答](claude-code-wi.md)
- [atk serveの画面と選定設定](claude-code-serve.md)

### 委譲先の名前を付ける

`atk agents list`などで委譲先を見分けられるよう、委譲先には名前が付く。
エージェントへ委譲を頼む時に名前（例: `lane-01-exec`、`設計-review`）を伝えると、起動時に付けられる。
名前の形式はエージェントが`agents_server`の`start`の`label`の説明に従って整える。
既に起動した委譲先の名前は変わらない。

## atkコマンドのPATH設定

インストーラーで導入するユーザーは[READMEの導入](../../agent-toolkit/README.md#導入)を参照。
dotfilesユーザーは`chezmoi apply`で`~/dotfiles/agent-toolkit/scripts`がPATHへ追加される。

## 構成と機能

### ModsでClaude Codeを拡張する

Modsは画面やツール呼び出しを拡張するプラグインである。
既存のstatuslineによる状態表示、`atk agents`の委譲操作、[費用集計](claude-code-models.md#費用とレビュー指標の集計)はそのまま使い、独自のペインや操作が必要な場合にModを検討する。
作成は対話セッションで`/plugin-authoring`を起動して希望を伝える。
APIと[公式サンプル](https://code.claude.com/docs/en/plugins/mods/overview#try-a-sample-mod)、保存・再利用の手順は[公式作成ガイド](https://code.claude.com/docs/en/plugins/mods/create)を参照。

試す前にコードを確認する。
Modは実行中のOSアカウントの権限で動くため、信頼できるものだけを読み込む。
読み込み確認・停止・再読み込みは[設定ガイド](claude-code-settings.md#modsの確認と停止)を参照。
対話CLIの画面と、画面を描画しない`claude -p`・Agent SDKでは利用範囲が異なる（[公式の対応範囲](https://code.claude.com/docs/en/plugins/mods/overview#where-mods-run)）。
プラグインを読み込む非対話セッションでもhooksは実行されるが、ペインなどの表示は利用できない。

### 常時有効な仕組み

セッション開始時と会話の圧縮の後は、エージェントが規範を読み直すよう、フックが入口のスキル`atk-mode`の起動を求める1行を通知する。
規範の配置と配送は[入口のスキル](../../agent-toolkit/skills/atk-mode/SKILL.md)と[規範の配送の設計](../development/design-hosts-rules-delivery.md)を参照。
スキル・フック・MCPの役割は[READMEの構成と機能](../../agent-toolkit/README.md#構成と機能)を参照。
各フックの判定条件とCodexでの対応範囲は[design-hooks-host-support.md](../development/design-hooks-host-support.md#フックごとの処理とcodexの対応範囲)、Codexでの信頼操作は[Codex利用ガイド](codex-guide.md#フックの信頼確認)を参照。

作業の途中で伝える報告は会話内modが表示し、最後の回答はClaude Codeの通常のテキストとして表示される。
作業が完了したことは、報告の末尾の「以上で、このセッションの作業は全て終わった」で見分けられる。

会話内の表示を担う `send_to_user` の本文検査が誤検出した時の扱いは[本文送信と再送](../../agent-toolkit/skills/confirm-with-user/references/delivery.md#claude-codeの本文送信と再送)を参照。

### 手動で起動する主なスキル

最初に使う登録・処理の操作は[READMEの最初の操作](../../agent-toolkit/README.md#最初の操作)、運用ごとの例は[推奨ワークフロー](claude-code-workflows.md#推奨ワークフロー)を参照。
Claude Codeでは`/`、Codexでは`$`を付けて起動する。

- `agent-toolkit:atk-mode <作業> [入力]`: 作業の入口。
  作業名と選び方は[入口の場面とスキル](../../agent-toolkit/skills/atk-mode/SKILL.md#場面とスキル)を参照する。
  AWIの登録は`/agent-toolkit:atk-mode add-awi-by-user <要求>`、AWIの処理は`/agent-toolkit:atk-mode process-wi [single-lane|all-repos]`で起動する
- `agent-toolkit:atk-mode review-session`: 現在のセッションを振り返り、原因と恒久対策をAWIとして登録する。
  後ろに着眼点を追加できる
- `agent-toolkit:atk-mode review-session batch`: 振り返り待ちのセッションをまとめて分析する。
  既定で自動起動し、`atk config set session_review_auto_start false`で停止できる
- `agent-toolkit:atk-mode review-session meta`・`research`・`architecture`・`ui-sweep`: 週次のメタ分析、外部情報の調査、設計の点検、画面の巡回。
  Claudeの週間上限が戻ってから12時間後に始まる週枠ごとに1回、`atk serve`の常駐か`atk weekly install`で登録したOSのスケジューラから起動する。
  複数の週枠が過ぎても、最新の到来済みの枠だけを選ぶ。
  未完了ならセッションの開始や終了時にも起動する。
  以前のスケジューラ登録は`atk weekly install`を再実行して更新する。
  利用枠を観測できない時は自動起動を見送る。
  `atk config usage --refresh`で対象の利用枠を取得できる。
  取り逃した回と旧記録の扱いは[週枠による週次の起動](../development/design-session-review-startup.md#週枠による週次の起動)を参照する。
  ホストごとに`weekly_meta_auto_start`（初期値true。`session_review_auto_start`がfalseでも止まる）でメタ分析を切り替える。
  外部情報の調査は `weekly_research_auto_start`、設計の点検は `weekly_architecture_auto_start`、画面の巡回は `weekly_ui_sweep_auto_start` で切り替える（いずれも初期値false）。
  自動起動は、同じキューを使うホストが複数あれば1台を残して止める。
  外部情報の調査は `atk config repos` の登録先を対象とする。
  起動するホストでは、そのうち1件以上に実在するGit作業ツリーを登録する。
  Xの購読はWIを保存するprivate-notesの `research-subscriptions.json` にあり、同じキューを使うホスト間で同期する。
  結果UWIの回答で変更できる。
  直接追加するには `atk run-script research-sources -- --add-account=<アカウント>` または `--add-query=<検索語>` を使う。
  削除には `--remove-account` または `--remove-query` を使う。
  X APIは `weekly_research_x_api` を `true` にし、担当ホストに週次専用の承認残額を登録するまで呼ばない。
  最低取得枠が上限に収まる場合は全購読を毎週読み、超える場合は週ごとに対象を入れ替える。
  Xの検索は直近7日が対象のため、輪番で読まなかった週の投稿は取得できないことがある。
  `X_BEARER_TOKEN=値`は、週次調査を実行する端末の設定画面で`weekly_research_x_env`へ入力する。
  `atk config set weekly_research_x_env <KEY=VALUEの複数行文字列>`でも保存でき、確認時は秘密値を伏せる。
  保存先と秘密値の保持・削除は[接続設定](claude-code-connections.md#認証の用意)と同じである。
  1回の上限は100投稿・20ユーザー
- `agent-toolkit:atk-mode export-session`: Claude CodeとCodexのセッション記録をMarkdownへ出力する

### 週次Xの承認残額を登録する

週次の設定担当が行う。
すでに利用開始を設定していても、その設定から残額は引き継がない。
件数・レート制限・請求周期の金額上限は、週次の承認残額に代えられない。
Xだけが未設定・残額不足の場合も、他の情報源の調査は続く。

1. 残額を調べる前に、週次調査を起動できる端末で `atk config set weekly_research_x_api false` を実行し、環境変数で上書きしている場合も無効にする。
   `atk config set weekly_research_auto_start false`で、OSスケジューラ・`atk serve`・セッション開始時と終了時からの週次調査の自動起動を止める。
   環境変数での上書きも取り除き、手動でも起動しない。
   更新前の週次調査は取得の開始時に設定を読むため、個々のHTTPリクエストが終わっても、取得の実行全体が終了するまで残額の確認に進まない。
   端末ごとに `atk config get state_dir` 配下の `session-review/launches/` で週次調査の起動記録を確認する。
   開始済みの実行は、記録のプロセスIDと起動時刻、または手動・常駐・OSスケジューラの起動元から、週次調査の子プロセスまで終了したことをOSのプロセス一覧で確かめる。
   Linuxでは `ps -eo pid,ppid,lstart,comm`、Windowsでは `Get-CimInstance Win32_Process` のプロセスID・親ID・起動時刻で対応をたどれる。
   Linuxの `atk serve` が起動する `atk-serve-weekly.service` は常駐の子ではなく、定時用の `atk-weekly.service` とも別である。
   `systemctl --user show atk-serve-weekly.service -p LoadState -p ActiveState -p MainPID -p ControlGroup` でunitの終了を調べる。
   制御グループが残っている場合は `systemd-cgls --user-unit atk-serve-weekly.service` で配下のプロセスも確認し、残っていれば待つ。
   起動記録の受付や有料のHTTP応答の終了だけでは、週次調査の終了とみなさない。
   更新前の週次調査を起動できる端末と起動元をたどれない場合や、開始済みの実行全体の終了を確認できない場合は、有料送信を停止したままにする。
2. 有料送信を止めた状態で、必要な値を確かめる。
   認可された読み取り手段で、[X Developer Consoleの課金](https://docs.x.com/x-api/getting-started/pricing#spending-limits)から設定中のアプリの現行請求周期・上限・確定消費、ユーザーと投稿の読取単価を確かめる。
   承認のうち週次に配分された額と、そのうちすでに使った額を確かめる。
   共通上限がある場合は手動と週次を事前に配分し、合計を上限内に収める。
   既送信・進行中・課金不明のうち確定消費に含まれると確かめられない最大費用を控除に含める。
3. 承認で指定された1台の同じOSユーザー・状態領域で、確認できた値をJSONオブジェクトへ書く。
   `host`は実行ホストの`socket.gethostname()`の値、`billing_start`・`billing_end`・`expires_at`は時差付き日時（終了時刻は枠に含まない）。
   `approval_id`には、承認の記録を一意に示す英数字の識別子（記号は `_`、`-`、`.`）を指定し、同じ承認には同じ値を使う。
   金額には週次配分（`weekly_cap`）、その確定消費（`weekly_spent`）、請求枠（`billing_cap`）、その確定消費（`billing_spent`）、未確定分（`unconfirmed`）を指定する。
   同じ請求周期に承認を更新する場合は、それまでの週次配分・消費を含む累計を使う。
   `post_price`・`user_price`は承認期間を通じたリソースごとの上限単価。
   金額の単位は100万分の1米ドルとし、消費額と単価は端数を切り上げ、上限は切り捨てる。
   `uncertain_slot`には移行時に課金不明の要求がある週の回識別子を、起動時の `AGENT_TOOLKIT_WEEKLY_SLOT` や週次の記録からそのまま写す。
   `research@2026-11-29` と `research@u2026-12-01` のどちらの形式も使う。
   該当する回がないと確認できた場合だけ `null` を指定する。
   回を特定できない場合や課金不明な回が複数ある場合は、有料送信を停止したままにする。
   JSONに資格情報は書かない。
4. 有料送信を止めたまま、`atk run-script research-sources -- --preview-x-approval <JSONファイル>`で残額を確かめる。
   事前照合は登録と同じ計算を使い、同じ請求周期では既存の最大引当を差し引く。
   承認IDの消費・状態の変更・通信は行わない。
   以前の枠を更新するのに `x_approval.has_previous_approval` が `false` の場合や、既存状態を読めない場合は登録しない。
   実行担当の端末・OSユーザー・状態領域を確かめ、有料送信は止めたままにする。
   `atk run-script research-sources -- --install-x-approval <JSONファイル> --expected-x-remaining <事前照合の残額>`で登録する。
   同じ値にならなければ書き換えずに止まる。
   登録時の `x_approval.remaining_microusd` が事前照合と一致することを確かめる。
5. 有料送信を止めたまま、端末ごとの起動元が指す配布先を確認する。
   セッション開始・終了のフックは、更新前のフックを使っているセッションを終了し、新しいセッションで配布先を確認する。
   常駐プロセスは [公開単位ごとの反映の確認](../development/operations-services.md#公開単位ごとの反映と稼働中のバージョンの確認) の `atk serve versions` で公開OIDとの一致を確かめる。
   配布先のファイルだけが更新され、更新前の配布物で起動したプロセスが稼働している場合は有料送信を再開しない。
   OSスケジューラはLinuxなら `systemctl --user cat atk-weekly.service` の `ExecStart`、Windowsなら `(Get-ScheduledTask -TaskName agent-toolkit-weekly).Actions` の実行ファイルを調べる。
   常駐以外は手動を含む各入口と同じ起動先の `atk info` で `plugin root` を照合し、残額の事前照合に対応するバージョンだけを使う。
   更新されていない入口が残るかバージョンを照合できなければ、有料送信を停止したままにする。
   全入口を確認し、残額が一致し、未確定の送信を計算に含めた場合だけ、指定ホストの `weekly_research_x_api` を `true` に戻す。
   更新済みの配布物を使う入口で週次の自動起動の設定を戻す。
   他の情報源の調査は有料送信の有無にかかわらず再開できる。
   同じ承認は上書きできない。
   別の承認は旧承認の期限後に登録でき、同じ請求周期なら確保済みの最大費用を差し引いた残額を超えて戻さない。
   状態は`atk config get state_dir`配下の`session-review/weekly/research-x-approval.sqlite3`にあり、削除、複製、バックアップからの巻き戻しで残額を補充しない。
   枠からは送信前に最大費用を確保し、成功・通信切断でも返さない。
   課金の有無が不明な同じ情報源は同じ回に自動で送らない。
   移行時に回全体を止めた場合は、新しい承認に替えても旧回を送らない。
   次の請求周期でも各値を確かめてから登録する。
   残額・認可・適用単価が不明になった場合は`weekly_research_x_api`を`false`にして有料分だけを止め、確認項目を週次結果に残す。
   アカウントへの認証操作が必要な場合だけユーザーに確認し、資格情報や新しい支出を求めない。

## 更新と削除

一般の更新・削除は[READMEの更新と削除](../../agent-toolkit/README.md#更新と削除)を参照。
dotfiles管理下のマシンでは`chezmoi apply`でも更新できる。
ここでは既存環境の移行時に必要な補足を扱う。

AWIの登録は`/agent-toolkit:atk-mode add-awi-by-user`で起動する（Codexでは`$atk-mode add-awi-by-user`）。
振り返りとセッション記録の出力も、同じく`review-session`・`export-session`を作業として名指しして起動する。
同名のスキル（`/agent-toolkit:add-awi-by-user`など）として直接起動しても動き、定期実行の`atk run-skill agent-toolkit:review-session --args batch`もそのまま使える。
廃止・移設したスキルの経緯は[配布の構成](../development/architecture-distribution.md#スキルの廃止と移設)を参照。
プラグインとして導入した環境と`update-dotfiles`で更新する環境では、更新時に古いスキルのディレクトリも置き換わる。
スキルのディレクトリを手作業で複製した環境では、古いスキルのディレクトリを削除する。
削除の対象は`wi-standards`と`user-confirmation-and-report`である。
`add-awi-by-user`など再び独立した5つのスキルは、更新した配布物から複製し直す。

接続単位の管理から共有管理サービスへ初めて移行する場合、起動中のClaude Code・Codexの会話は終了まで既存の接続を使う。
会話を強制終了せず、次の通常起動から共有管理サービスを使う（理由は[寿命と初回移行の境界](../development/design-agents-server-service.md#寿命と初回移行の境界)を参照）。
この制約は初回の移行に限られる。
共有管理サービス導入後の更新では、進行中のターンが終了した後、その会話の次の入力を更新したサービスが処理する。
切替のための入力や追加のモデル呼び出しは行わない。

`agents_server`のClaude委譲先は、プラグインと設定ファイルの更新を、進行中のturnが終わった後の次の入力から反映する（仕組みは[プラグイン再読込の設計](../development/design-agents-server-plugin-reload.md)を参照）。
再読み込みに失敗した場合は診断ログを確認し、表示されたプラグインや設定の問題を解消する。
この自動反映は`agents_server`のClaude委譲先が対象で、ユーザーが直接起動したClaude Codeの会話は含まない。

Codexの会話から実行する`update-dotfiles`は更新処理を独立したjobとして実行する。
更新後の結果取得とdaemonの反映条件は[Codex利用ガイド](codex-guide.md#プラグイン更新の反映)を参照。

過去の手順で登録したUser scopeのMCP定義`codex`（`codex mcp-server`）は、インストーラーと`chezmoi apply`が自動で除去する。
自動で除去できなかった場合は、次のコマンドで定義を確認し、旧`codex mcp-server`定義だけを削除する。
独自に追加した定義は内容を確認してから削除する。

```bash
claude mcp get codex
claude mcp remove --scope user codex
```

Codex単独セッションとdotfiles固有の配布内容については[Codex利用ガイド](codex-guide.md)を参照。

## 品質基準だけを導入する

品質スキルの単独導入と適用条件は[agent-basicsのREADME](../../agent-basics/README.md)を参照。
