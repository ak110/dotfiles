# dotfiles

[![CI][ci-badge]][ci-url]

[ci-badge]: https://github.com/ak110/dotfiles/actions/workflows/ci.yaml/badge.svg
[ci-url]: https://github.com/ak110/dotfiles/actions/workflows/ci.yaml

[chezmoi](https://www.chezmoi.io/)で管理する個人用dotfilesである。

## 特徴

- chezmoi管理によるホーム配下（`~/.*`）の一括デプロイ
- LinuxとWindowsの両対応
- Python製コマンドラインツール群（`pytools`）の同梱
- Agent Plugins、Claude Code、Codexで同じルートを共有するagent-toolkitの配布
- サプライチェーン攻撃対策設定のグローバル適用（uv/npmの公開待機、`pinact`によるGitHub Actionsのコミットハッシュ固定）

agent-toolkitは、Agent Plugins、Claude Code、Codexで共有できるコーディングエージェント向けツールキットである。
単体導入にはClaude Code CLI、Codex CLI、uvを使用する。
dotfiles配布では、`chezmoi apply`後の処理がこれらの導入と更新を担う。
概要と導入は[agent-toolkitのREADME](agent-toolkit/README.md)と[agent-basicsのREADME](agent-basics/README.md)、
詳細な設定・操作は[agent-toolkit利用ガイド](docs/guide/claude-code-guide.md)、
Codex固有の詳細は[Codex利用ガイド](docs/guide/codex-guide.md)を参照する。

## 前提条件

- [Git](https://git-scm.com/install/)
- [uv](https://docs.astral.sh/uv/getting-started/installation/)
- [Node.jsとnpm](https://nodejs.org/ja/download)（fullモードでは後処理でも導入する）
- [PowerShell 7](https://learn.microsoft.com/ja-jp/powershell/scripting/install/installing-powershell-on-windows)（WindowsでのCodex CLI導入に推奨）

Windows PowerShellでは、環境によって公式インストーラーが使用する`Get-FileHash`を解決できず、Codex CLIの導入に失敗する。

agent-toolkitのGit呼び出しはGit 2.34.1以上に対応する。

### 例（Linux）

```bash
sudo apt install git
curl -fsSL https://astral.sh/uv/install.sh | sh
```

### 例（Windows）

```cmd
winget install --id=Git.Git -e --source=winget
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

## インストール

### Linux

```bash
curl -fsSL https://raw.githubusercontent.com/ak110/dotfiles/master/install.sh | bash
```

### Windows（PowerShell）

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://raw.githubusercontent.com/ak110/dotfiles/master/install.ps1 | iex"
```

#### 簡易版

```cmd
winget install twpayne.chezmoi && chezmoi init ak110 --source=%USERPROFILE%\dotfiles --apply && setx PATH "%PATH%;%USERPROFILE%\bin;%USERPROFILE%\.local\bin"
```

## 設定（任意）

任意の設定は[dotfilesの任意設定](docs/guide/dotfiles-settings.md)、miseの導入失敗時は[導入の補足](docs/guide/dotfiles-installation.md)を参照。

## 導入モード

既定の`full`はAIエージェントと開発環境を導入する。
開発しないサーバーには`minimal`を指定できる。
初回導入では、取得した`install.sh`を`bash install.sh --mode minimal`で、Windowsでは`install.ps1 -Mode minimal`で実行する。

| 対象 | full | minimal |
| --- | --- | --- |
| Git・uv・chezmoi・mise、fzf・gh・glab・glow・jq・ripgrep、tmuxプラグイン、pytools | 導入 | 導入 |
| Claude Code・Codex・Antigravity・OpenCode・Gemini CLI・Herdr、プラグイン・MCP・statusline | 導入 | 導入を省く |
| dotnet・node・pnpm・rust・gcloud・aws-cdk、開発用linter・formatter | 導入 | 導入を省く |

Windows x64のfullモードでシンボリックリンクを作る特権がない場合、通常の更新はgcloudの導入・更新だけを見送り、導入済みのgcloudは削除しない。
更新先のgcloudが未導入で`gcloud`が見つからない場合は、`mise ls --installed gcloud`で導入済みのgcloudのバージョンを調べる。
`mise exec gcloud@590.0.0 -- gcloud --version`のようにバージョンを指定して導入済みのgcloudを使える（`590.0.0`は導入済みのgcloudのバージョンに置き換える）。
私用端末では許可されている場合に[Google公式のユーザー単位の導入](https://docs.cloud.google.com/sdk/docs/downloads-interactive)を検討する。
組織管理端末では承認済みの導入経路を利用するか、管理者に相談する。
更新は端末の権限やOS設定を変更しない。

モードはagent-toolkitの設定ファイルの`dotfiles_mode`へ保存され、次回以降の更新にも適用される。
設定だけを変更する場合は、`atk config set dotfiles_mode minimal`を実行する。
`atk config get dotfiles_mode`で現在値を確認できる。
この2コマンドはAI用のPython依存環境が未準備でも使える。

```bash
update-dotfiles --mode minimal
update-dotfiles --mode full
```

どちらのモードでも、通常の`update-dotfiles`の更新のたびに不要なツールと整理可能なキャッシュを削除する。
minimalでは対象外の導入済みツールを削除する。
fullでは他のプロジェクトの設定と稼働中のプロセスが必要とするツールの版を保持する。
minimalでは共有ランタイム領域とAIエージェントの実体も対象となる。
Claude CodeとCodexの設定・会話履歴は保持する。
使用中のエージェントや旧Python環境を検出した場合は保持し、終了後に`update-dotfiles`を再実行すると整理する旨を案内する。
fullの通常更新では共有Python依存環境を保持し、どちらのモードでも使用中の旧環境は削除しない。

miseが導入するコマンドと同じ名前のコマンドをdotfiles外で導入している場合、`update-dotfiles`はmiseが同じ名前のコマンドを解決できる場合に、導入元の手順で削除する。
対象はWinGetのportable導入、npmのグローバル導入、pnpmのstandalone導入（`PNPM_HOME`とその環境変数・PATHの登録）である。
管理者権限が要る導入（Program Filesなど）は削除せず、Windowsでmiseで管理する同名のコマンドより先にPATHにある場合に削除を案内する。

## 使い方

```bash
update-dotfiles
```

更新が失敗したときや、直近の更新で何が実行されたかを確認したいときは、直近1回の実行の保存ログを表示する。

```bash
update-dotfiles logs
```

容量の確認は[開発環境の容量レポート](docs/guide/dotfiles-capacity.md)を参照。

## ドキュメント

- [アクセシビリティ](ACCESSIBILITY.md)
- [貢献案内](https://github.com/ak110/.github/blob/master/CONTRIBUTING.md)
- [脆弱性の報告](https://github.com/ak110/.github/blob/master/SECURITY.md)
- [docs/index.md](docs/index.md): ドキュメントの総合案内
- [docs/guide/index.md](docs/guide/index.md): 利用者向け（Claude Code/Codex設定・SSH・セキュリティ）
- [docs/development/index.md](docs/development/index.md): 開発者向け
