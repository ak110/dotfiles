# 運用機能: Desktop Commander

外部のAIクライアントから、Windowsのホストを操作する常駐サービスの構成と、その経由で作業するエージェントの手順である。
ユーザーの準備・停止・移転の手順は[利用ガイド](../guide/desktop-commander.md)にある。

## 構成

2つのタスクスケジューラーのタスクが、ユーザーのログオン時に起動し、失敗したら1分おきに3回まで再起動する。

| タスク | 待ち受け | 内容 |
| --- | --- | --- |
| `DesktopCommanderBridge` | `127.0.0.1:8010` | supergatewayが`@wonderwhy-er/desktop-commander`をstreamable HTTPで公開する |
| `McpAuthProxy` | `127.0.0.1:8020` | OAuth 2.0の認可とBearerの検証を行い、`/mcp`を8010へ中継する |

- Tailscale Funnelで外部へ公開するのは8020だけである。
  8010はこのPCの外から接続できない。
- `McpAuthProxy`は複数のクライアント接続からの初期化要求を1つの上流セッションへ集約し、同じ`desktop-commander`プロセスを共有する。
  接続どうしで要求の番号が重なっても応答を取り違えないよう、中継の間だけ番号を一意な値へ置き換える。
  `/mcp`が受け付けるのは、Bearerトークン（承認画面を通して発行したものか`master_bearer`）を持つ接続だけである。
  別々に承認したAIクライアントどうしも同じプロセスを共有するため、一方が起動した処理を、もう一方からも読み取りや停止ができる。
  共有中の接続先は`~/.config/mcp-auth-proxy/upstream_session.json`に残し、`McpAuthProxy`だけが再起動した時も同じプロセスを使い続ける。
- supergatewayとdesktop-commanderは、miseが`~/.config/mise/mise.lock`の版で導入する。
  起動のたびに最新版を取らず、版の更新はmiseの公開待ちを経て`update-dotfiles`で入る。
- 設定と秘密情報は`~/.config/mcp-auth-proxy`に置き、リポジトリには入れない。
  ログ（`bridge.log`、`proxy.log`）も同じ場所にあり、起動時に10MBを超えていたら`.1`へ移す。
- 30分使わずに時間切れになったセッションは、次の呼び出しで`McpAuthProxy`が作り直す。

## AIエージェントからdotfilesを操作する

Desktop Commander経由で`atk`を実行するときは、次の2つの環境変数を設定する。

- `AI_AGENT`: `1`にする。
  設定しないと、`atk`は人が直接実行したと判定する。
- `CLAUDE_CODE_SESSION_ID`: 会話の最初にUUIDを1つ作り、その会話の間は同じ値を使う。
  着手したWIの所有者を、この値で見分ける。
  呼び出しごとに値を変えると、自分が着手したWIを操作できない。
  ほかの会話の値は使わない。

UUIDは会話の最初に1回だけ作り、値を控える。

```powershell
[guid]::NewGuid().ToString()
```

`start_process`は呼び出しごとに新しいシェルを起動するため、毎回、同じ値を設定してから`atk`を呼ぶ。

```powershell
$env:AI_AGENT = '1'; $env:CLAUDE_CODE_SESSION_ID = '<控えたUUID>'; atk wi list
```

外部AIクライアントのMCP呼び出しは約60秒で時間切れになる。
`start_process`の`timeout_ms`は30000以下にする。
この時間を過ぎても、起動したコマンドは動き続ける。

`pyfltr`や`pytest`などの長いコマンドは、出力と終了コードを一時フォルダーのファイルへ書き出す。
`<作業ツリー>`は対象のリポジトリの絶対パスに置き換え、`<名前>`は実行ごとに変える。

```powershell
Set-Location '<作業ツリー>'; $p = Join-Path $env:TEMP 'dc-<名前>'; uv run --frozen pytest -v <対象> *> "$p.log"; $LASTEXITCODE | Set-Content "$p.exit"
```

別の短い呼び出しで完了を確かめる。
`.exit`のファイルができていれば終わっており、中の数字が終了コードになる。

```powershell
$p = Join-Path $env:TEMP 'dc-<名前>'; if (Test-Path "$p.exit") { Get-Content "$p.exit"; Get-Content "$p.log" -Tail 20 } else { '実行中' }
```

結果を読んだら、2つのファイルを消す。
