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
- サプライチェーン攻撃対策設定のグローバル適用（uv・npm・pnpm・miseの公開待機。[詳細](docs/guide/security.md)）

agent-toolkitは、Agent Plugins、Claude Code、Codexで共有できるコーディングエージェント向けツールキットである。
dotfilesでは、`chezmoi apply`後の処理がagent-toolkitと、使うClaude Code CLI・Codex CLI・uvの導入と更新を担う。
Claude Codeのクラウドでは、`install-claude-cloud.sh`がagent-toolkitを用意する。
概要と導入は[agent-toolkitのREADME](agent-toolkit/README.md)と[agent-basicsのREADME](agent-basics/README.md)、
詳細な設定・操作は[agent-toolkit利用ガイド](docs/guide/claude-code-guide.md)、
Codex固有の詳細は[Codex利用ガイド](docs/guide/codex-guide.md)を参照する。

## 前提条件

- [Git](https://git-scm.com/install/)
- [uv](https://docs.astral.sh/uv/getting-started/installation/)
- [Node.jsとnpm](https://nodejs.org/ja/download)（fullモードでは後処理でも導入する）
- [PowerShell 7](https://learn.microsoft.com/ja-jp/powershell/scripting/install/installing-powershell-on-windows)（WindowsでのCodex CLI導入に推奨）

Windows PowerShellでは、環境によって公式インストーラーが使用する`Get-FileHash`を解決できず、Codex CLIの導入に失敗する。

agent-toolkitはGit 2.47以上で使う。
`install.sh`と`update-dotfiles`は、Ubuntu 22.04のGit 2.34.1でも動く。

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
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://raw.githubusercontent.com/ak110/dotfiles/master/install.ps1 -OutFile install.ps1; ./install.ps1"
```

#### 簡易版

```cmd
winget install twpayne.chezmoi && chezmoi init ak110 --source=%USERPROFILE%\dotfiles --apply && setx PATH "%PATH%;%USERPROFILE%\bin;%USERPROFILE%\.local\bin"
```

## 設定（任意）

任意の設定は[dotfilesの任意設定](docs/guide/dotfiles-settings.md)、miseの導入失敗時は[導入の補足](docs/guide/dotfiles-installation.md)を参照する。

WindowsでDesktop Commander MCPを利用中の場合、旧版の更新コマンドは実行中の処理を止める。
旧版からの移行時は、先に[ソースの更新手順](docs/guide/desktop-commander-mcp.md#update-dotfiles中も使い続ける)を確認する。

## 導入モード

既定の`full`はAIエージェントと開発環境を導入する。
開発しないサーバーには`minimal`を指定できる。
初回導入では、取得した`install.sh`を`bash install.sh --mode minimal`で、Windowsでは`install.ps1 -Mode minimal`で実行する。

| 対象 | full | minimal |
| --- | --- | --- |
| Git・uv・chezmoi・mise、fzf・gh・glab・glow・jq・ripgrep、tmuxプラグイン、pytools | 導入 | 導入 |
| Claude Code・Codex・Antigravity・OpenCode・Gemini CLI・Herdr、プラグイン・MCP・statusline | 導入 | 導入を省く |
| dotnet・node・pnpm・rust・gcloud・aws-cdk、開発用linter・formatter | 導入 | 導入を省く |

Windows x64のfullモードでシンボリックリンクを作る特権がない場合、通常の更新はgcloudの導入・更新だけを見送り、使えるgcloudが導入済みなら残す。
`gcloud`が見つからない場合は、`update-dotfiles`の案内に従う（使えるバージョンがあれば、そのバージョンを指定した`mise exec`を示す）。
開発者モードなどでシンボリックリンクを作れるようにすると、その後の`update-dotfiles`がgcloudを導入する。
mise以外で導入したgcloudが使える端末では、そのまま使い続けられる。
私用端末では許可されている場合に[Google公式のユーザー単位の導入](https://docs.cloud.google.com/sdk/docs/downloads-interactive)を検討する。
組織管理端末では承認済みの導入経路を利用するか、管理者に相談する。
更新は端末の権限やOS設定を変更しない。

Linuxでは、Gitが2.47未満なら`update-dotfiles`が最後に知らせる。
Ubuntuでは、示されたコマンドを1回実行する。
Windowsでは、WinGetで入れたGitを`update-dotfiles`が更新し、管理者の確認の画面が出ることがある。

モードはagent-toolkitの設定ファイルの`dotfiles_mode`へ保存され、次回以降の更新にも引き継がれる。
設定だけを変更するには`atk config set dotfiles_mode minimal`を実行し、現在値は`atk config get dotfiles_mode`で確認できる。
この2コマンドはAI用のPython依存環境が未準備でも動く。

```bash
update-dotfiles --mode minimal
update-dotfiles --mode full
```

どちらのモードでも、通常の`update-dotfiles`のたびに不要なツールと整理可能なキャッシュを削除する。
fullでは共有Python依存環境と、他プロジェクトの設定や稼働中プロセスが必要とするツールのバージョンを保持する。
minimalでは対象外の導入済みツールに加え、共有ランタイム領域とAIエージェントの実体も削除対象になる。
どちらのモードでもClaude CodeとCodexの設定・会話履歴は保持し、使用中のエージェントや旧Python環境は削除しない（検出時は終了後に`update-dotfiles`を再実行すると整理する旨を案内する）。

dotfiles外で導入したコマンドと同名のコマンドをmiseが解決できる場合、`update-dotfiles`は導入元の手順で削除する。
対象はWinGetのportable導入、npmのグローバル導入、pnpmのstandalone導入（`PNPM_HOME`とその環境変数・PATHの登録）である。
管理者権限が要る導入（Program Filesなど）は削除せず、Windowsでmise管理の同名コマンドより先にPATHにある場合に削除を案内する。

## 使い方

```bash
update-dotfiles
```

更新が失敗したときや直近の実行内容を確認したいときは、直近1回の保存ログを表示する。

```bash
update-dotfiles logs
```

容量の確認は[開発環境の容量レポート](docs/guide/dotfiles-capacity.md)を参照する。

### 更新の間に止める常駐

Windowsの`update-dotfiles`は[Desktop Commander MCP](docs/guide/desktop-commander-mcp.md)を止めずに更新する。
メディアリモコンが更新対象を使用中の場合だけ、一時的に止める。
止めたものは、更新が成功・失敗・Ctrl+Cでの中断のどれで終わっても、その回の`update-dotfiles`が終わるまでに再開する。
ただし、`update-dotfiles`のプロセスごと強制終了された場合や、停電などでPCが止まった場合は再開されない。
その場合は、次に`update-dotfiles`を実行するか、Windowsへログオンし直すと戻る。

## ドキュメント

- [アクセシビリティ](ACCESSIBILITY.md)
- [貢献案内](https://github.com/ak110/.github/blob/master/CONTRIBUTING.md)
- [脆弱性の報告](https://github.com/ak110/.github/blob/master/SECURITY.md)
- [docs/index.md](docs/index.md): ドキュメントの総合案内
- [docs/guide/index.md](docs/guide/index.md): 利用者向け（Claude Code/Codex設定・SSH・セキュリティ）
- [docs/development/index.md](docs/development/index.md): 開発者向け
