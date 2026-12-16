# 外部のAIクライアントからPCを操作するMCPサーバー

Geminiなどの外部のAIクライアントから、WindowsのPCをMCPで操作するための常駐サービスである。
役割`desktop_commander_mcp`を持つホスト（現在はstheno）にだけ、`update-dotfiles`が自動で導入する。

## 構成

2つのタスクスケジューラーのタスクが、ユーザーのログオン時に起動し、失敗したら1分おきに3回まで再起動する。

| タスク | 待ち受け | 内容 |
| --- | --- | --- |
| `DesktopCommanderBridge` | `127.0.0.1:8010` | supergatewayが`@wonderwhy-er/desktop-commander`をstreamable HTTPで公開する |
| `McpAuthProxy` | `127.0.0.1:8020` | OAuth 2.0の認可とBearerの検証を行い、`/mcp`を8010へ中継する |

- Tailscale Funnelで外部へ公開するのは8020だけである。
  8010はこのPCの外から接続できない。
- supergatewayとdesktop-commanderは、miseが`~/.config/mise/mise.lock`の版で導入する。
  起動のたびに最新版を取らず、版の更新はmiseの公開待ちを経て`update-dotfiles`で入る。
- 設定と秘密情報は`~/.config/mcp-auth-proxy`に置き、リポジトリには入れない。
  ログ（`bridge.log`、`proxy.log`）も同じ場所にあり、起動時に10MBを超えていたら`.1`へ移す。

## 初回の準備

次の操作はユーザーにしかできない。
未準備のホストでは、`update-dotfiles`が導入を見送り、足りない設定を警告する。

1. Tailscaleにログインし、`tailscale funnel --bg 8020`で8020を公開する。
2. 公開されたホスト名（`<マシン名>.<tailnet名>.ts.net`）を`~/.config/mcp-auth-proxy/public_host`へ書く。
3. 承認画面で入力するパスワードを`~/.config/mcp-auth-proxy/owner_code`へ書く。
4. `update-dotfiles`を実行する。
   タスクが登録・起動され、`master_bearer`などのトークン類は初回の起動で同じディレクトリに生成される。
5. AIクライアントの接続先に`https://<public_hostの名前>/mcp`を指定し、承認画面で`owner_code`を入力する。

## update-dotfilesの間の停止と再開

`update-dotfiles`は最初の更新の前に2つのタスクとその子のプロセスを止め、更新の後に再開する。
これらのプロセスが管理Python、pytools、miseの実行ファイルを掴むと、更新がアクセス拒否で失敗するためである。
更新の途中で失敗した場合やCtrl+Cで中断した場合も、その回の`update-dotfiles`が終わるまでに再開する。
再起動でDesktop Commanderのセッションは失われるが、AIクライアントの次のツール呼び出しで`McpAuthProxy`が作り直すため、同じ会話を続けられる。
30分使わずに時間切れになったセッションも同じように作り直す。
再起動の時に実行中だったコマンドと、Desktop Commanderで開いていたプロセスは失われる。
更新の間に止まるもの全般の扱いと、再開されない場合は[README](../../README.md)の「更新の間に止める常駐」を参照する。

## 緊急時に止める

外部からの操作を直ちに止めるときは、PowerShellで次を実行する。

```powershell
Stop-ScheduledTask -TaskName McpAuthProxy
Stop-ScheduledTask -TaskName DesktopCommanderBridge
Disable-ScheduledTask -TaskName McpAuthProxy
```

- `Disable-ScheduledTask`で無効にしたタスクはログオンしても起動しない。
  `Stop-ScheduledTask`だけで止めたタスクは次のログオンで再び起動する。
- 発行済みのトークンを無効にするときは、タスクを止めた状態で`~/.config/mcp-auth-proxy`の`store.json`と`master_bearer`を消す。
  次の起動で`master_bearer`は作り直され、AIクライアントは接続と承認をやり直す。
- 再び使うときは`Enable-ScheduledTask -TaskName McpAuthProxy`の後に、2つのタスクを`Start-ScheduledTask`で起動する。
  無効にしたタスクは、`update-dotfiles`も起動しない。

## 別のホストへ移す

1. `.chezmoi-source/.chezmoidata.toml`の`[host_roles]`で、`desktop_commander_mcp`の対象を移し先のホスト名へ変え、developへ反映する。
2. 移し元で`update-dotfiles`を実行する。
   移し元のタスクが止まり、登録が消える。
3. 移し先で「初回の準備」の手順を行う。
   `~/.config/mcp-auth-proxy`を移し元から複製すると、登録済みのAIクライアントとトークンを引き継げる。
   移し元のTailscale Funnelの公開は止める。
