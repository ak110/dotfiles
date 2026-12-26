# Desktop Commander

Geminiなどの外部のAIからMCPでWindowsのPCを操作する。
役割`desktop_commander_mcp`を持つホスト（今はstheno）に`update-dotfiles`が導入する。

つないだAIは、このPCのファイルとコマンドを制限なく扱える。
別々に承認したAIどうしも、相手が始めた処理を読んだり止めたりできる。
信頼できるAIだけを承認する。

## 初回の準備

1. Tailscaleにログインする
2. `~/.config/mcp-auth-proxy/public_host`に公開ホスト名（`<マシン名>.<tailnet名>.ts.net`）を書く。
   値は`tailscale status --json`の`Self.DNSName`から末尾の`.`を除いたものにする
3. `~/.config/mcp-auth-proxy/owner_code`に承認画面のパスワードを書く。
   承認画面はインターネットから開けるため、16文字以上のランダムな文字列にする
4. `update-dotfiles`を実行する。
   PowerShellの`Get-ScheduledTask -TaskName McpAuthProxy,DesktopCommanderBridge`で両方が`Running`になったことを確かめる
5. `tailscale funnel --bg 8020`で公開する。
   公開するのは承認を受け付ける8020だけにする（8010は承認なしで操作できる口なので、このPCの中だけで使う）
6. AIで`https://<公開ホスト名>/mcp`につなぎ、承認画面で`owner_code`を入れる

## 緊急に止める

PowerShellで次のコマンドを実行する。

```powershell
Stop-ScheduledTask -TaskName McpAuthProxy
Stop-ScheduledTask -TaskName DesktopCommanderBridge
Disable-ScheduledTask -TaskName McpAuthProxy
```

`Disable-ScheduledTask`まで実行すると、ログオンや`update-dotfiles`の後も止まったままになる。
発行済みの承認も無効にするには、止めた状態で`~/.config/mcp-auth-proxy`の`store.json`と`master_bearer`を消す。
再開する時は、`Enable-ScheduledTask -TaskName McpAuthProxy`の後に、2つのタスクを`Start-ScheduledTask`で始める。

## 別のホストへ移す

1. `.chezmoi-source/.chezmoidata.toml`の`[host_roles]`で`desktop_commander_mcp`の対象を変え、`develop`へ反映する
2. 移す元で`update-dotfiles`を実行してタスクの登録を消し、Tailscale Funnelの公開も止める
3. 承認済みのAIを引き継ぐなら、`~/.config/mcp-auth-proxy`を移す先へ複製し、`public_host`を移す先の名前に書き換える
4. 移す先で「初回の準備」の手順を実行する

## 困った時

### 導入を見送る警告が出る

警告に出た設定を足して`update-dotfiles`をやり直す。

### AIからつながらない

2つのタスクが`Running`で、Funnelの公開先が8020であることを確かめる。

### 更新したバージョンに替わらない

`update-dotfiles`は実行中の処理を保つためタスクを動かし続け、次のログオンで替わる。
すぐ替える時は、処理を終えてから2つのタスクを止めて始める。
