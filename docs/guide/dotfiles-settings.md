# dotfilesの任意設定

dotfiles環境の任意設定（GitHubトークン、回線が遅い時のツールの更新、Antigravity CLI、OpenCode委譲先、ホスト単位の切り替え、個人用dotfilesプラグイン）をまとめる。
`atk config`と共通の設定は`atk serve`の「設定」画面からも確認・変更できる。

## GitHubトークンの設定（任意）

mise経由で導入される一部ツール（`jq`・`actionlint`・`pinact`など）は、aquaがGitHub artifact attestationsを検証するためにGitHub API（`api.github.com`）へアクセスする。
未認証（1時間60リクエストのIP制限）では`update-dotfiles`実行時に`API rate limit exceeded`で失敗することがある。
個人アクセストークンを発行してユーザー環境変数`GITHUB_TOKEN`へ設定すると回避できる。

1. <https://github.com/settings/personal-access-tokens> を開く
2. `Generate new token`をクリックする
3. `Repository access`で`Public Repositories (read-only)`を選ぶ（追加スコープ不要）
4. `Generate token`をクリックしてトークンを発行しコピーする
5. ユーザー環境変数へ登録する

   Linuxでは`~/.env`へ追記する（`~/.bashrc`はchezmoi管理対象で上書きされるため使わない）。

   ```bash
   export GITHUB_TOKEN=<コピーしたトークン>
   ```

   Windows（PowerShell）では次を実行する。

   ```powershell
   [Environment]::SetEnvironmentVariable("GITHUB_TOKEN", "<コピーしたトークン>", "User")
   ```

6. 新しいターミナルを開き直して`update-dotfiles`を再実行する

## 回線が遅い時のツールの更新

`update-dotfiles`は、プラグインと設定を反映した後に導入済みのツール（Codex・Claude Code・HerdrのCLI、miseとmiseが管理するツール。WindowsではAntigravity CLIとGit for Windowsも）を更新する。
時間内に終わらない更新は途中で止め、最後に「時間内に終わらないため更新を見送ったツール」として名前を示す。
見送ったツールは今の版のまま使え、次回の`update-dotfiles`で更新する（見送りだけなら成功で終わる）。
dotfilesの作業ツリーの中でmiseから使う開発用のツールだけは、新しい版を導入するまで起動しないことがあり、その時は名前を示す。

## Antigravity CLI

`update-dotfiles`はAntigravity CLI（`agy`）も導入する。
Windowsでは導入済みの`agy`も`update-dotfiles`が更新する（atkから起動する`agy`は自動更新を止めている）。
工程別モデルの候補や[日本語の文章を書く`write_models`の候補](claude-code-models.md#工程別モデル)（公開コメントは自動利用の対象外）として使え、委譲先へ実行中に追送すると先行turnを中断して同じセッションで新しい指示を実行する。

初回はブラウザー認証が必要なため、`agy`を対話起動して認証を済ませる（認証まで`agents_server`からは使えない）。

```bash
agy
```

指定できるモデルスラッグの確認:

```bash
agy models
```

statuslineをClaude Codeと同じ体裁で表示する場合は、Antigravity CLIのstatuslineコマンドへ`claude-statusline agy-statusline`を設定する。

## OpenCodeの委譲先

`update-dotfiles`は未導入のOpenCode 1を`npm install --global opencode-ai`で導入する（失敗時は警告の原因を解消して再実行し、`opencode --version`で確認）。
OpenCodeは`agents_server`の委譲先として使い、作業全体を統括する`orchestrate_model`には使わない。

### 1. OpenCode側でproviderを定義する

Qwen3.8-27BなどのOpenAI互換エンドポイントは、`opencode.json`の[OpenCodeのprovider設定](https://opencode.ai/docs/providers/#custom-provider)へ定義する（URL・モデルID・認証は実際の接続先へ合わせる）。

```json
{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "local": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "ローカルのQwen",
      "options": {"baseURL": "http://127.0.0.1:8000/v1"},
      "models": {"qwen3.8-27b": {"name": "Qwen3.8-27B"}}
    }
  }
}
```

### 2. agent-toolkitの工程で使う

工程ごとのモデルは`atk config set`で期間配分の判断を上書きできる（[工程別モデル](claude-code-models.md#工程別モデル)）。
OpenCodeのモデルを使わせるときは、委譲の依頼で`opencode:<provider>/<model>[@<effort>]`の形式のモデルを指定する（例: `opencode:local/qwen3.8-27b`。モデルIDに`/`を含む場合もそのまま書き、推論の深さは`@`の後ろへ付ける）。

### 対話ホストとしてOpenCodeを使う場合

`update-dotfiles`の後処理が、agent-toolkit・agent-basicsのスキルと、最初に読むスキルの起動を求める案内を導入する（配置先は`OPENCODE_CONFIG_DIR`＞`$XDG_CONFIG_HOME/opencode/`＞`~/.config/opencode/`）。
既存の接続設定・権限・規範は保持し、MCPサーバーとClaude Code用hookは登録しない。
反映は`update-dotfiles`後の新しいOpenCodeセッションで確認する（導入範囲の理由は[OpenCodeの対話ホストへの導入](../development/architecture-distribution.md#opencodeの対話ホストへの導入)、検出仕様は[OpenCodeのskills仕様](https://opencode.ai/docs/skills/)）。

## ホスト単位の切り替え

- SSH対話ログイン時の`tmux`への自動アタッチは、`autotmux on`・`autotmux off`・`autotmux status`でホストごとに切り替える（`~/.config/dotfiles/tmux-auto-attach`の有無で決まる）。
- Windowsでは`optimize-power-settings`で、高速スタートアップとUSB selective suspendをまとめて無効にできる（管理者権限が必要で、未昇格ならUACの確認が出る）。

## dotfilesプラグイン

リポジトリ直下の`plugins/<名前>/`へ自分用の配布物と後処理を追加できる（`plugins/`配下はGit追跡対象外）。

```text
plugins/
  my-settings/
    .chezmoi-source/
    post_apply.py
    .git/
```

各ファイル・ディレクトリは任意で、本体の適用と後処理の後にプラグイン名の昇順で次を実行する。

1. `.chezmoi-source/`があればホームへ適用する
2. `post_apply.py`があればプラグインディレクトリで`uv run --no-project --script post_apply.py`を実行する

- 上書きと制約: 本体と配布先が重なるファイルはプラグイン側で上書きして警告し、プラグイン同士は名前順で後のものが優先する（本体の`.chezmoidata.toml`は参照不可）
- Git更新と失敗時: `.git`を持つプラグインも`update-dotfiles`が上流を取り込む（取り込むcommitと未commit変更が両方あるときは作業ツリーを変えず失敗報告するため、commit・push後に再実行する）。
  apply失敗時はそのプラグインの`post_apply.py`を実行せず、他プラグインの処理は継続する（失敗時の回復は[dotfilesプラグインの適用と更新](../development/operations-update.md#dotfilesプラグインの適用と更新)）
