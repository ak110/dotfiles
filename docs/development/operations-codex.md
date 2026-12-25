# 運用機能: Codexの古いバージョン・文脈

## Codex CLI本体の古いバージョンの整理

保持と延期の判定の理由は`pytools/_internal/prune_codex_packages.py`と`setup_cli_common.find_windows_cli_processes`のコメントにある。
次は公式インストーラーの観測で、延期と整理の判断に使う。

- 公式インストーラーは競合する別の導入先を検出すると削除の可否を対話で確認し、非対話実行では削除しない側を選ぶ。
  その実行ではシェルの起動ファイルへPATH設定が追記される場合があるが、起動ファイルはchezmoiの配布対象のため、次回の`chezmoi apply`で配布内容へ戻る。
- 公式インストーラーは、導入するバージョンの配置が不完全な場合に該当の導入物を削除して入れ直すため、実行中のファイルと衝突し得る。
  Windowsで書き換え対象の配置から動くプロセスがある間、導入と除去を延期するのはこのためである。

### npmやpnpmで導入したCodex・Claude Code

更新処理はnpmやpnpmで導入したCodex・Claude Codeに対して`npm uninstall`を実行せず、起動ファイルも削除しない。
削除してよいと確認できない対象は警告して残すため、次の手順で人が整理する。

1. 別の起動ファイルがPATHで先に見つかる間は、警告に表示された公式の起動先をフルパスで指定する。
2. 警告が削除コマンドを表示しない場合（npmの導入先を照会できない、`package.json`を読めないなど）は、警告が示す照会コマンドや対象のファイルと診断に従ってnpmや`package.json`を直し、`update-dotfiles`を再実行して削除コマンドが表示されてから判断する。
3. 不要と確認できたnpm・pnpmのパッケージは、使用中のプロセスを終了してから、表示された削除コマンドを手動で実行する。
   npmはパッケージ内のファイルに加え、同名の起動ファイル（Windowsでは拡張子なし・`.cmd`・`.ps1`）も削除するため、先に自分で置いたファイルや編集したラッパーを別の場所へ移す。
4. パッケージがない配置の起動ファイルは、不要と確認できたものだけ手動で退避する。
5. 不要と確認できた項目を整理してから`update-dotfiles`を再実行すると、確認できた対象を削除する。

公式のCodexを使う場合はfullモードで導入する。

## 共有daemonの再起動

`codex-daemon-restart`は、接続も実行中の作業もない時だけ共有daemonを再起動する。
終了コードは、再起動したか再起動が要らない時が0、見送りが2、失敗が1である。

- OSごとの接続判定の差:
  - Linux: ソケット接続を`/proc/net/unix`で数え、相手プロセスを`ss`で示す
  - Windows: 稼働中のCodexからdaemon接続し得る起動形（引数なし対話・`resume`・`app-server proxy`など）を接続とみなす（`exec`・`--no-daemon`・`app-server --stdio`・`unix:`以外の`--remote`は除く）。
    このため、実際には接続していないCodexがあるだけでも延期する場合がある
- 共通の制約: リモート操作が有効なdaemon（`--remote-control`または`~/.codex/app-server-daemon/settings.json`の設定）では遠隔接続を数えられないため延期する。
  `daemon version`や`thread/loaded/list`は疎通とロード済みスレッドを示すだけで、無接続確認に使えない
- 実行中の作業の判定: 接続を数えた後にdaemonへ問い合わせ、読み込まれた会話ごとの状態を確かめる

### 手動で再起動・起動し直す

`codex-daemon-restart --check`で接続も実行中の作業もないことを、`codex app-server daemon version`で稼働を確かめてから実行する。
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
失敗して停止したままの場合は、`codex app-server daemon start`（PowerShell 5.1では上の`restart`を`start`へ置換）で起動し、`status: started`と`codex app-server daemon version`の疎通を確認する。

## Codexの実験的コンテキスト管理

`features.context_management.experimental_mode`は`false`にする。
この機能は、保存の成否と独立に要約なしで会話文脈を破棄する操作をエージェントへ公開する。
2026年10月31日のCodex記録では、作業状態の保存がbackendエラーで失敗した直後に要約なしの切替が2回実行され、受信した依頼が失われた。
保全を担当者の判断に依存させないため、通常の会話圧縮と既存の作業記録を使う。

`agents_server`のCodex委譲先は、threadの開始・再開時に同設定を明示的に`false`で上書きし、ホスト内部の設定継承に依存しない。
Codex組み込みの委譲（`spawn_agent`）の子threadへの継承はホスト内部の動作であり、未確認である。
