# agent-toolkitの環境別導入

マーケットプレイス・ZIPアップロード・Claude Codeクラウド環境へのagent-toolkit導入手順と、旧環境に残る常時規範ファイルの回収手順をまとめる。
環境ごとの対応機能は[READMEの対応ホストと機能](../../agent-toolkit/README.md#対応ホストと機能)を参照。

## Claudeの各環境への導入

### マーケットプレイスからの追加

`Customize > Plugins > Add > Add marketplace`で`Add from a repository`を選び、`ak110/dotfiles`を入力して`agent-toolkit`を`Add`する。
同期範囲と組織による制限は[Claudeのプラグイン利用手順](https://support.claude.com/en/articles/13837440-use-plugins-in-claude)を参照。

### アップロード用ZIPの作成

dotfilesリポジトリで、公開済みcommitのプラグインだけ（Git追跡対象のみ）をZIP化する。

```bash
git archive --format=zip --output=agent-toolkit.zip HEAD:agent-toolkit
```

展開後容量200 MB・5,000ファイル以内などの受付条件は[公式のプラグインアップロード要件](https://platform.claude.com/docs/en/manage-claude/plugins-api#upload-requirements)を参照。

### Claude Codeクラウドの環境設定

Claude Code 2.1.280以上のクラウド環境で、設定画面の2つの欄へ次を保存する。
ネットワークは、GitHub、Pythonパッケージの配布先、Gitの更新に使う`keyserver.ubuntu.com`・`ppa.launchpad.net`とUbuntuのパッケージの配布先へ接続できるもの（`Trusted`など）にする。
制限時間やネットワークの設定は[クラウド環境の設定](https://code.claude.com/docs/en/cloud-environments)にある。

1. `Environment variables`欄へ次を保存する（セットアップ内の`export`は後続セッションへ引き継がれない）

   ```dotenv
   CLAUDE_CODE_PLUGIN_DIRS=/opt/agent-toolkit-src/agent-toolkit
   AGENT_TOOLKIT_RUNTIME_DATA=/opt/agent-toolkit-data
   ```

2. `Setup script`欄へ次を保存する

   ```bash
   curl -fsSL https://raw.githubusercontent.com/ak110/dotfiles/master/install-claude-cloud.sh | bash
   ```

3. 保存後に新しいセッションを開き、スキル一覧とMCP接続を確認する（失敗時は出力末尾に失敗段と確認事項が出る）

取得先や依存領域を変えたい場合は、環境変数（`AGENT_TOOLKIT_CLOUD_SRC`・`AGENT_TOOLKIT_RUNTIME_DATA`、いずれも絶対パス）をパイプ右側の`bash`直前へ置き（行頭だと`curl`だけに渡る）、出力された2行を`Environment variables`欄へ保存する。

```bash
curl -fsSL https://raw.githubusercontent.com/ak110/dotfiles/master/install-claude-cloud.sh | AGENT_TOOLKIT_CLOUD_SRC=<取得先> AGENT_TOOLKIT_RUNTIME_DATA=<依存領域> bash
```

## 旧い常時規範の回収

以前のagent-toolkitがホームへ配置していた常時規範が残ると、廃止スキルの起動指示が読まれ続けるため回収する（現行配置は[規範の配送の設計](../development/design-hosts.md#ルールの配置と配送)）。

- dotfilesユーザー: `update-dotfiles`の後処理が`~/.claude/rules/agent-toolkit/`と`~/.codex/agent-toolkit/rules/`を自動削除する。
  Codex向け`AGENTS.md`・Antigravityプラグイン・OpenCodeの`agent-toolkit.md`も同じ実行で置き換わる
- それ以外の環境（プラグインのみ導入、`--basics-only`導入、旧インストーラーで導入した環境）: 自動回収されないため手動で削除し、新しいセッションで`atk-mode`が起動することを確認する

```bash
rm -rf ~/.claude/rules/agent-toolkit ~/.claude/rules/agent-basics ~/.claude/rules-stage
```

```powershell
Remove-Item -LiteralPath "$HOME\.claude\rules\agent-toolkit", "$HOME\.claude\rules\agent-basics", "$HOME\.claude\rules-stage" -Recurse -Force -ErrorAction SilentlyContinue
```
