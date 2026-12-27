# Codex

作業の頼み方はClaude Codeと同じ（[作業の頼み方と回答](requests.md)）で、スキルは`$atk-mode add-awi-by-user <要求>`のように`$`で始める。
フックごとのCodexの対応は開発文書[フックのホスト対応](../development/design-hooks-hosts.md#フックのホスト対応)にある。

## ランチャーで起動する

`astra`・`sol`・`terra`を使うと、各系列の最新のモデルでCodexを起動できる。
`/model`で選んだモデルは次の`update-dotfiles`で外れるため、系列を決めて使う時はランチャーを使う。

- モデルを替える時は`--model <名前>`か`-m <名前>`を付ける
- 先頭に`--full`を付けると、止めているApps・リモートプラグイン・画像生成などを有効にして起動する
- ランチャーと`codex-medium`・`codex-xhigh`・`dotfiles-codex`で始めた会話は、Codexのデーモンが再起動しても続きから再開する（`--worktree`か`--cloud`を付けた会話を除く）

起動ごとの接続の選び方は[起動ごとに接続を選ぶ](connections.md#起動ごとに接続を選ぶ)にある。

## API接続を登録する

`~/.codex/config.toml`に接続先を書く。

```toml
[model_providers.my-payg]
name = "my-payg"
base_url = "https://payg.example.com/v1"
wire_api = "responses"
env_key = "MY_PAYG_API_KEY"
requires_openai_auth = false
```

使う端末ごとに、キーを環境変数に入れる。

- Linux: `~/.env`に`export MY_PAYG_API_KEY=<キー>`を書く（引用符を付けると、引用符も値に入る）
- Windows: PowerShellで`[Environment]::SetEnvironmentVariable("MY_PAYG_API_KEY", "<キー>", "User")`を実行する

新しい端末を開いて登録する。

```bash
atk config set codex_payg_provider my-payg
atk config set codex_payg_weekly_budget_usd 20
```

APIクレジットを使う時は、最後の2行の代わりに`atk config set codex_credits_provider <ID>`を実行する。
クレジット用と従量課金用には別のIDを使う。
process-loopが動いていれば、[止めて再開する](process-loop.md#止める)と新しいキーを使う（端末で動かす時は、新しい端末で始める）。

## 更新を反映する

`update-dotfiles`を実行した後、新しいセッションを開く。
古いプラグインを使うデーモンは、Codexの会話と作業がない時に`update-dotfiles`が再起動する。
すぐ切り替えたい時は、Codexの会話を終えてからCodex以外の端末で`codex-daemon-restart`を実行する。
会話か作業が残っていると、相手を示して見送る。

## 困った時

### `codex-daemon-restart`が失敗してデーモンが止まった

`codex app-server daemon start`で起動し、`codex app-server daemon version`で動いていることを確かめる。

### フックが未信頼と出る

会話の入力欄で`/hooks`を実行し、agent-toolkitのフックの中身を確かめて信頼した後に新しいセッションを開く。
先にCodexを全部閉じてから`update-dotfiles`をやり直すと、自動で信頼されることがある。

### サンドボックスの中で`atk`が動かない

Codex 0.180.0以降、承認の審査役を指定していない`workspace-write`の会話は、条件を満たすと自動の審査が既定になり、ユーザーが応じる操作はない。
審査役を手動に指定した`workspace-write`の会話では、Codexが求める承認に応じると、`atk`がサンドボックスの外で動く。
承認を求めない設定（`approval_policy = "never"`）でも、担当への委譲だけは使える。
ほかの`atk`も使うなら、承認を求める設定に変える。
`danger-full-access`でも動くが、Codexの全部のコマンドが制限なしになる。

### 会話が途中で止まった

`codex doctor`で状態を見て、`codex resume`で開く。
終わった委譲先は`codex unarchive <thread ID>`の後に`codex resume <thread ID>`で開く。

### Windowsで`codex`が見つからない

導入の後に新しい端末を開く。

### 導入がWindows PowerShellの`Get-FileHash`で失敗する

PowerShell 7で実行する。

### 古いCodex本体で容量が減る

`prune-codex-packages`を実行する。
使用中のものは残る。
