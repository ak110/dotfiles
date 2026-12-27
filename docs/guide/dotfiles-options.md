# dotfilesの任意設定

## SSHの設定を分けて管理する

`update-ssh-config`が、分けた設定から`~/.ssh/config`と`~/.ssh/authorized_keys`を作る。
`chezmoi apply`で配布元が変わると自動で動く。

- この端末だけの設定は`~/.ssh/localconfig`、この端末だけの公開鍵は`~/.ssh/local_authorized_keys`に書き、`update-ssh-config`を実行する
- 全端末で共有する分は`~/.ssh/conf.d/`にchezmoiが配る
- `~/.ssh/config`は毎回作り直すため、変更は`localconfig`に書く。
  最初の1回だけ、前の内容を`config.bk`に残す

### 公開鍵を削除する

`update-ssh-config`は不足した鍵を追加するだけである。
次の更新で鍵が戻らないように、登録した場所すべてから対象の鍵を消してから、反映済みの鍵も消す。

1. 端末固有の鍵は、その端末の`~/.ssh/local_authorized_keys`から消す。
2. 共有の鍵は、dotfilesの配布元`.chezmoi-source/private_dot_ssh/conf.d/private_authorized_keys`から消す。
   この変更は配布先の全端末に及ぶ。
   各端末で変更を取り込み、`chezmoi apply`で`~/.ssh/conf.d/authorized_keys`に反映する。
3. 鍵を反映した各端末で、`~/.ssh/authorized_keys`からも対象の鍵の行をすべて消す。

## 公開直後のパッケージを避ける

乗っ取られたバージョンを入れるのを防ぐため、uv・npm・pnpm・miseは、公開から1日たったバージョンだけを入れる。

すぐに要る時は、その1回だけ外して実行する。

```bash
uv pip install --exclude-newer=0seconds <package>
npm install --min-release-age=0 <package>
pnpm install --config.minimum-release-age=0 <package>
```

## Antigravity CLI

`update-dotfiles`が`agy`を入れる。
最初に`agy`を起動してブラウザーで認証すると、工程別モデルの候補として使える。

- statuslineをClaude Codeとそろえるには、statuslineのコマンドに`claude-statusline agy-statusline`を設定する
- Gemini APIを使う時は[Gemini APIを使う](connections.md#gemini-apiを使う)を参照する

## OpenCode

`update-dotfiles`が入れ、対話でもagent-toolkitのスキルを使える。

### 委譲先として使う

`opencode.json`に接続先を書く（[OpenCodeのプロバイダー設定](https://opencode.ai/docs/providers/#custom-provider)）。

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

依頼の中で`opencode:local/qwen3.8-27b`のように指定するか、工程別モデルの候補に入れる（`orchestrate_models`のほかで使える）。

## 自分用のファイルを足す

dotfilesの`plugins/<名前>/`に置く（Gitの管理から外れている）。
`update-dotfiles`のたびに、`.chezmoi-source/`の中身をホームへ配り、`post_apply.py`を実行する。
どちらも任意で、本体と同じファイルはこちらが使われる。

`.git/`があれば上流も取り込む。
失敗したら、手元の変更をコミットしてプッシュし、やり直す。

### エージェントの規範とスキルを足す

次の場所（Windowsも同じ）に置いて`update-dotfiles`を実行すると、次の会話からClaude Code・Codex・Antigravity CLI・OpenCodeに届く（直した時と消した時も同じ）。

- いつも守らせる規範: `~/.config/agent-toolkit/rules/<名前>.md`（下のフォルダーは対象外）
- スキル: `~/.agents/skills/<名前>/SKILL.md`

複数の端末で使うなら、`plugins/<名前>/.chezmoi-source/`の`dot_config/agent-toolkit/rules/`と`dot_agents/skills/`に置く。
直す時も`plugins/`の側を直し、消す時は各端末のホームのファイルも消す。
自分か環境に固有のものだけを置き、汎用のものはagent-toolkitかagent-basicsに入れる。

- Antigravity CLIに届くのは、1ファイルの先頭24,000バイトまで
- 規範の`paths`での絞り込みは、Claude Codeでだけ働く

## 端末ごとの切り替え

- SSHでログインした時にtmuxを自動で開くかは、`autotmux on`・`autotmux off`・`autotmux status`で切り替える
- Windowsの高速スタートアップとUSBの省電力を無効にするには、`optimize-power-settings`を実行する（管理者の確認が出る）
