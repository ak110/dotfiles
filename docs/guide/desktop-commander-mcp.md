# 外部のAIクライアントからPCを操作するMCPサーバー

Geminiなどの外部のAIクライアントから、WindowsのPCをMCPで操作するための常駐サービスである。
役割`desktop_commander_mcp`を持つホスト（現在はstheno）にだけ、`update-dotfiles`が自動で導入する。

## 日常の使い方

認可済みのAIクライアントからMCPでPCを操作する。
接続を認可しても、認可プロキシで操作やファイルごとの制限がかかるわけではない。
信頼できるクライアントだけを認可する。
まだ接続していなければ [初回の準備](#初回の準備)、中断が必要なら [緊急時に止める](#緊急時に止める) を参照する。
サービスの停止と発行済みトークンの無効化は別の操作である。

## 初回の準備

役割 `desktop_commander_mcp` が割り当てられたWindowsホストで、先にTailscaleへログインする。
FunnelとAIクライアントの認可はユーザーが行い、Windowsの常駐登録は `update-dotfiles` が行う。
準備が足りない場合は登録せず、足りない設定を警告する。

1. ユーザーが `tailscale funnel --bg 8020` を実行する。
   外部へ公開するのは、認可を受け付ける8020だけにする。
   デスクトップ操作を中継する8010はローカル専用で、公開しない。
2. Funnelで表示されたホスト名（`<マシン名>.<tailnet名>.ts.net`）を `~/.config/mcp-auth-proxy/public_host`、認可画面用のパスワードを `~/.config/mcp-auth-proxy/owner_code` に書く。
   設定と秘密情報はリポジトリに保存しない。
3. `update-dotfiles` を実行する。
   2つの常駐タスクと初回のトークンは [構成](#構成) のとおり自動で用意される。
4. AIクライアントで `https://<public_hostの名前>/mcp` を接続先にし、認可画面で `owner_code` を入力する。
   接続できたら、AIクライアントでDesktop Commanderのツールを選ぶ。

この文書は設定の手順であり、お使いの環境で外部接続が通ることを確認したものではない。
応答しないときは、対象ホストでタスクが動き、Funnelの公開先が8020であることを確かめる。

## 緊急時に止める

外部からの操作を直ちに止めるときは、PowerShellで次を実行する。

```powershell
Stop-ScheduledTask -TaskName McpAuthProxy
Stop-ScheduledTask -TaskName DesktopCommanderBridge
Disable-ScheduledTask -TaskName McpAuthProxy
```

- `Disable-ScheduledTask`で無効にしたタスクはログオンしても起動しない。
  `Stop-ScheduledTask`だけで止めたタスクは次のログオンで再び起動する。
- このホストで発行済みのトークンをまとめて無効にするときは、タスクを止めた状態で`~/.config/mcp-auth-proxy`の`store.json`と`master_bearer`を消す。
  次の起動で`master_bearer`は作り直され、AIクライアントは接続と承認をやり直す。
- 再び使うときは`Enable-ScheduledTask -TaskName McpAuthProxy`の後に、2つのタスクを`Start-ScheduledTask`で起動する。
  無効にしたタスクは、`update-dotfiles`も起動しない。

## 構成

2つのタスクスケジューラーのタスクが、ユーザーのログオン時に起動し、失敗したら1分おきに3回まで再起動する。

| タスク | 待ち受け | 内容 |
| --- | --- | --- |
| `DesktopCommanderBridge` | `127.0.0.1:8010` | supergatewayが`@wonderwhy-er/desktop-commander`をstreamable HTTPで公開する |
| `McpAuthProxy` | `127.0.0.1:8020` | OAuth 2.0の認可とBearerの検証を行い、`/mcp`を8010へ中継する |

- Tailscale Funnelで外部へ公開するのは8020だけである。
  8010はこのPCの外から接続できない。
- `McpAuthProxy`は複数のクライアント接続からの初期化要求を1つの上流セッションへ集約し、同じ`desktop-commander`プロセスを共有する。
- supergatewayとdesktop-commanderは、miseが`~/.config/mise/mise.lock`の版で導入する。
  起動のたびに最新版を取らず、版の更新はmiseの公開待ちを経て`update-dotfiles`で入る。
- 設定と秘密情報は`~/.config/mcp-auth-proxy`に置き、リポジトリには入れない。
  ログ（`bridge.log`、`proxy.log`）も同じ場所にあり、起動時に10MBを超えていたら`.1`へ移す。

## update-dotfiles中も使い続ける

通常の更新では、実行中のコマンドや開いたプロセスを保つため、両方のタスクを止めない。
更新中も同じ会話からツールを使える。
新しい版は次のログオンやタスクの再起動で使い始める。
手動でタスクを再起動すると実行中の処理が失われるため、処理を終えてから再起動する。
30分使わずに時間切れになったセッションは、次の呼び出しでMcpAuthProxyが作り直す。

旧版からの移行時は、先にdotfilesの作業ツリーで追跡先を確認し、`git pull --ff-only`で新版に更新する。
更新に失敗した場合や、次のコマンドで停止処理が見つかった場合は、旧版のままなので`update-dotfiles`を実行しない。

```powershell
Select-String -Path libexec/update_bootstrap.ps1 -Pattern Invoke-UpdateMcpStop
```

停止処理がなくなったことを確認してから`update-dotfiles`を実行する。
旧版のコマンドはソースの更新前にタスクを止めるためである。
従来の環境が使用中でPythonなどの更新が延期されたら、ログオンし直した後の通常更新でやり直せる。

## 別のホストへ移す

1. `.chezmoi-source/.chezmoidata.toml`の`[host_roles]`で、`desktop_commander_mcp`の対象を移し先のホスト名へ変え、developへ反映する。
2. 移し元で`update-dotfiles`を実行する。
   移し元のタスクが止まり、登録が消える。
3. 移し先で「初回の準備」の手順を行う。
   `~/.config/mcp-auth-proxy`を移し元から複製すると、登録済みのAIクライアントとトークンを引き継げる。
   移し元のTailscale Funnelの公開は止める。

## AIエージェントからdotfilesを操作する

Desktop Commander経由で`atk`を実行するときは、シェルで`AI_AGENT=1`と会話ごとに固定した`CLAUDE_CODE_SESSION_ID`を設定する。
この2つを設定しないと人間による直接実行と判定され、WIの着手所有者も呼び出しごとに分断される。
外部AIクライアントのMCP呼び出しは約60秒で時間切れになるため、`start_process`の`timeout_ms`は30000以下を指定する。
`pyfltr`や`pytest`などの長い処理は標準出力・標準エラーと終了コードを管理対象の一時ファイルへ書き出し、完了を短いコマンドで確認する。
