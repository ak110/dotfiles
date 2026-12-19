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
- supergatewayとdesktop-commanderは、miseが`~/.config/mise/mise.lock`の版で導入する。
  起動のたびに最新版を取らず、版の更新はmiseの公開待ちを経て`update-dotfiles`で入る。
- 設定と秘密情報は`~/.config/mcp-auth-proxy`に置き、リポジトリには入れない。
  ログ（`bridge.log`、`proxy.log`）も同じ場所にあり、起動時に10MBを超えていたら`.1`へ移す。

## update-dotfilesの間の停止と再開

`update-dotfiles`は最初の更新の前に2つのタスクとその子のプロセスを止め、更新の後に再開する。
これらのプロセスが管理Python、pytools、miseの実行ファイルを掴むと、更新がアクセス拒否で失敗するためである。
更新の途中で失敗した場合やCtrl+Cで中断した場合も、その回の`update-dotfiles`が終わるまでに再開する。
再起動でDesktop Commanderのセッションは失われるが、AIクライアントの次のツール呼び出しで`McpAuthProxy`が作り直すため、同じ会話を続けられる。
30分使わずに時間切れになったセッションも同じように作り直す。
再起動の時に実行中だったコマンドと、Desktop Commanderで開いていたプロセスは失われる。
更新の間に止まるもの全般の扱いと、再開されない場合は[README](../../README.md)の「更新の間に止める常駐」を参照する。

## 別のホストへ移す

1. `.chezmoi-source/.chezmoidata.toml`の`[host_roles]`で、`desktop_commander_mcp`の対象を移し先のホスト名へ変え、developへ反映する。
2. 移し元で`update-dotfiles`を実行する。
   移し元のタスクが止まり、登録が消える。
3. 移し先で「初回の準備」の手順を行う。
   `~/.config/mcp-auth-proxy`を移し元から複製すると、登録済みのAIクライアントとトークンを引き継げる。
   移し元のTailscale Funnelの公開は止める。
