# 導入と更新

## 端末に導入する

dotfilesの[インストール](../../README.md#インストール)を行うと、Claude Code・Codex・agent-toolkitがまとめて入る。
続けてagent-toolkitのREADMEの[導入確認](../../agent-toolkit/README.md#導入確認)と[最初の操作](../../agent-toolkit/README.md#最初の操作)を行う。
品質スキルだけを使う時は[agent-basics](../../agent-basics/README.md)を参照する。

## claude.aiとCoworkに追加する

`Customize > Plugins > Add > Add marketplace`で`Add from a repository`を選び、`ak110/dotfiles`を入れて`agent-toolkit`を「Add」する。
組織の制限は[Claudeのプラグイン利用手順](https://support.claude.com/en/articles/13837440-use-plugins-in-claude)を確認する。
ZIPで渡す時は、dotfilesのリポジトリで次を実行する（受付条件は[公式の要件](https://platform.claude.com/docs/en/manage-claude/plugins-api#upload-requirements)）。

```bash
git archive --format=zip --output=agent-toolkit.zip HEAD:agent-toolkit
```

## Claude Codeのクラウドで使う

Claude Code 2.1.280以上を使う。
[クラウド環境の設定](https://code.claude.com/docs/en/cloud-environments)で、ネットワークに`Trusted`など外部へつながる設定を選ぶ。
接続先はGitHub・Pythonのパッケージの配布先・`keyserver.ubuntu.com`・`ppa.launchpad.net`・Ubuntuのパッケージの配布先である。

`Environment variables`欄に次を入れる。

```dotenv
CLAUDE_CODE_PLUGIN_DIRS=/opt/agent-toolkit-src/agent-toolkit
AGENT_TOOLKIT_RUNTIME_DATA=/opt/agent-toolkit-data
```

`Setup script`欄に次を入れる。

```bash
curl -fsSL https://raw.githubusercontent.com/ak110/dotfiles/master/install-claude-cloud.sh | bash
```

保存して新しいセッションを開き、スキル一覧とMCPの接続を確かめる。
失敗した時は出力の末尾に、失敗した段と確かめる事が出る。

置き場所を変える時は、`bash`の直前に絶対パスで`AGENT_TOOLKIT_CLOUD_SRC=<取得先> AGENT_TOOLKIT_RUNTIME_DATA=<依存領域>`を書く。
出力された2行を`Environment variables`欄へ入れる。

## 更新する

`update-dotfiles`を実行する。
開いているセッションは更新前のプラグインで動き続けるため、新しいセッションから新しいバージョンになる。
失敗の原因と次の操作は`update-dotfiles logs`で確かめる。
Codexのセッションの中から実行すると別のジョブになり、結果は`update-dotfiles job`（別の端末からは`update-dotfiles job <UUID>`）で見る。

## 困った時

### `API rate limit exceeded`で失敗する

GitHubのトークンを`GITHUB_TOKEN`に設定する。

1. <https://github.com/settings/personal-access-tokens>で「Generate new token」を押す
2. `Repository access`で`Public Repositories (read-only)`を選んで発行する
3. Linuxは`~/.env`に`export GITHUB_TOKEN=<トークン>`を書く（`~/.bashrc`は更新で上書きされる）
4. WindowsはPowerShellで`[Environment]::SetEnvironmentVariable("GITHUB_TOKEN", "<トークン>", "User")`を実行する
5. 新しい端末で`update-dotfiles`をやり直す

### miseを自動で導入できない

次のコマンドで手動導入してから`update-dotfiles`をやり直す。

- Linux: `curl -fsSL https://mise.run | MISE_INSTALL_PATH="$HOME/.local/bin/mise" sh`
- Windows: `winget install jdx.mise`

### 「時間内に終わらないため更新を見送ったツール」と出る

今のバージョンのまま使え、次の`update-dotfiles`で更新される。

### WindowsでClaude CodeかCodexの更新が延期される

終了してから`update-dotfiles`をやり直す。
延期した起動ファイルの削除コマンドが出たら、使っているプロセスを終えてからPowerShellで実行する。

### npm・pnpmで入れたClaude CodeかCodexが残っていると警告される

自分で置いたり編集したりしたファイルを別の場所へ移し、そのCLIを終了してから、警告に出た削除コマンドを実行する。
削除コマンドが出ない時は、警告が示すnpmか`package.json`を直して`update-dotfiles`をやり直す。

### dotfilesを使わない端末で廃止したスキルが起動する

昔のバージョンが置いた規範を消す。
Linuxでは次を実行し、Windowsでは同じ3つのフォルダーを消す。

```bash
rm -rf ~/.claude/rules/agent-toolkit ~/.claude/rules/agent-basics ~/.claude/rules-stage
```
