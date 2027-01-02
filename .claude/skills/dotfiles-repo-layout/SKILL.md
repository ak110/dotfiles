---
name: dotfiles-repo-layout
user-invocable: false
description: >
  dotfilesリポジトリで`.chezmoi-source/`配下と配布先（`~/.claude/`、`~/.agents/`、`~/.codex/`、`~/.gemini/`、`~/.config/`、`~/.ssh/`）の
  対応関係を判定するとき、ファイルの削除や改名に伴い`pytools/_internal/removed_paths.py`の`_REMOVED_PATHS_IF_CONTENT`・`_REMOVED_PATHS`や
  `setup_codex_links.py`の`_LINKS`を更新するとき、共有のSSH公開鍵を`private_authorized_keys`から外すとき、
  および対象ファイルがどのロール向けのものかを判定するときに起動する。
---

# dotfilesのロールとファイル配置

守る結果: 配布元と配布先の対応および対象ロールを確かめてから配布元のファイルを直し、ユーザー環境への意図しない配布や旧ファイルの残留を防ぐ。
エージェント向け規範をどの層・スキルへ置くかは`.claude/skills/edit-dotfiles-norms/references/norm-layer-map.md`が扱う。

## ロールとファイル群の対応

編集するファイルの読み手のロールに合わせて書く。
ロールはいずれもエンドユーザーの一部で、エージェントへ指示するユーザーを兼ねる場合がある。

- dotfilesユーザー: chezmoiのソース、`bin`、`pytools`などを自分の環境へ導入して使う。
- agent-toolkitユーザー: マーケットプレイスから`agent-toolkit`を導入して使う（dotfilesユーザーを含む）。
  agent-toolkitのスキルとフックの導入を前提にする案内は、このロール向けに限る。
- agent-basicsユーザー: `agent-basics`の品質スキルを使う（上の2ロールを含む）。
- 全プロジェクト編集者: 配布された設定（`agent-toolkit`本体と`~/.agents/rules/`の規範）を読んで様々なプロジェクトを編集するコーディングエージェント。
- dotfiles編集者: 本リポジトリと`agent-toolkit`本体を変えるコーディングエージェント。
  全プロジェクト編集者の設定に加えて、リポジトリ直下の`.claude/`と`AGENTS.md`を読む。
  Claude Codeは`CLAUDE.md`と`CLAUDE.local.md`がないプロジェクトでは`AGENTS.md`を直接読む。
  観測記録は`docs/development/audit-records-project-instructions.md`「プロジェクト指示のCLAUDE.mdアダプター：2026年9月26日」にある。

| ファイル群 | 対象読者 | 役割 |
| --- | --- | --- |
| `agent-basics/skills/`配下 | 品質スキルを適用する全プロジェクト編集者 | 成果物の品質基準 |
| `agent-toolkit/skills/`配下 | 全プロジェクト編集者 | スキルの指示本体 |
| `agent-basics/README.md` | agent-basicsユーザー | 品質スキルの単独導入と併用の案内 |
| `agent-toolkit/README.md` | agent-toolkitユーザー | ツールキットの概要・導入・初回操作の案内 |
| `.chezmoi-source/dot_agents/rules/`配下 | 全プロジェクト編集者・dotfilesユーザー | 全部のCLIへ届ける個人の常時規範 |
| `.chezmoi-source/dot_agents/skills/`配下 | 全プロジェクト編集者・dotfilesユーザー | 全部のCLIへ届ける個人のスキルと参照資料 |
| `.chezmoi-source/dot_claude/`配下 | 全プロジェクト編集者・dotfilesユーザー | `~/.claude/`へ配る振り返りの資料とClaude Codeの設定 |
| `.chezmoi-source/dot_codex/`配下 | 全プロジェクト編集者 | Codex向けのユーザー設定 |
| `docs/guide/`配下 | agent-toolkitユーザー・dotfilesユーザー | 画面と`--help`だけでは分からない手順と選び方の案内 |
| `.claude/`（リポジトリ直下） | dotfiles編集者 | 本リポジトリ開発時のみ参照されるClaude Codeプロジェクト設定 |
| `AGENTS.md`（リポジトリ直下） | dotfiles編集者 | 本リポジトリの案内 |
| `pytools/`・`bin/`・`scripts/` | dotfilesユーザー・dotfiles編集者 | コマンドラインツールと開発スクリプト |

## ディレクトリ構造に関する注意点

Claude CodeとCodexの設定ディレクトリは複数あり、取り違えると影響範囲の違う不具合になるため、変更の指示がどのディレクトリを指すかを先に確かめる。
成果物はLinuxとWindowsの複数の環境へ配る。
`chezmoi apply`による上書き消失を防ぐため配布先のファイルは直接編集せず、配布元のファイル（chezmoiのソース、`share/`配下の`*_managed*.json`、agent-toolkitプラグインなど）を編集する。
ユーザーが単一の環境向けと明示した場合と、既存の規範が環境を限定している成果物（Linux前提の開発・CI用`scripts/`。`docs/development/architecture.md`）は例外とする。
`libexec/`配下はchezmoiで配らず、`~/dotfiles`の作業ツリーからエンドユーザーの環境で直接実行するため、LinuxとWindowsの両方で動くように書く。

- `.chezmoi-source/dot_claude/`: `~/.claude/`への配布元。
  「`~/.claude`の設定を変えて」はここの編集を指す。
- `.claude/`（リポジトリ直下）: 本リポジトリ自身のClaude Codeのプロジェクト設定で、配布しない。
  Codexにも同じスキルを見せるときは`.agents/skills`から`.claude/skills`へのシンボリックリンクを作る。
- `.chezmoi-source/dot_codex/`: `~/.codex/`への配布元。
  - `~/.codex/AGENTS.md`はここから配らず、下の`connect_personal_norms.py`が標識の区間だけを書き換える。
  - `setup_codex_links.py`は`~/.codex/docs`から`.chezmoi-source/dot_claude/docs`へのリンクを作る。
    LinuxとmacOSはシンボリックリンク、Windowsはディレクトリジャンクションにする（chezmoiの`symlink_`はWindowsで特権不足により失敗するため）。
- `.chezmoi-source/dot_agents/rules/`と`.chezmoi-source/dot_agents/skills/`: 個人の規範とスキルの配布元。
  全プロジェクトへの誤読込を防ぐため全体で使うものだけを置き、リポジトリ固有のスキルは各リポジトリの`.claude/skills/`へ置く。
  配った後、`pytools/_internal/connect_personal_norms.py`が、Claude Codeへのリンク、Codexの`AGENTS.md`の区間、Antigravity CLIとOpenCodeの規範のファイルを作る。
  この工程は`plugins/`の反映の後に動くため、`plugins/`が配る規範とスキルも同じ更新でつながる。
  各CLIの読み方の観測は`docs/development/audit-records-project-instructions.md`「個人の規範とスキルの共通の置き場所：2026年12月27日」「個人の規範の置き場所の移動とサブディレクトリ：2026年12月28日」にある。
- `.chezmoi-source/dot_gemini/`: Antigravity CLI向けに`~/.gemini/`へ配るファイル群（`GEMINI.md`、`antigravity-cli/skills/`など）。
  共有プラグインは`agent-toolkit/`から`agent-toolkit-agy/`へ、`agent-basics/`から`agent-basics-agy/`へ独立して生成し、`post_apply`が`~/.gemini/config/plugins.json`の登録へ加える。
- `.chezmoi-source/dot_config/`: XDGに従う各種ツール設定（`git`、`uv`、`pyfltr`など）の配布元。
  「`~/.config/<tool>`の設定を変えて」は`.chezmoi-source/dot_config/<tool>/`の編集を指す。
- `.chezmoi-source/AppData/`: Windowsの`%APPDATA%`（`~/AppData/Roaming`）配下への配布元で、`.chezmoiignore`がWindows以外では除外する。
  LinuxとmacOSで`~/.config`、Windowsで`%APPDATA%`を読むツール（herdrなど）は、`dot_config/<tool>/`と`AppData/Roaming/<tool>/`の両方へ同じ本文を置き、Windowsでは`.config/<tool>`を除外する。
- `.chezmoi-source/`配下のファイルを削除・改名しても、chezmoiは配布先に残った古いファイルを自動では削除しない。
  旧パスを`pytools/_internal/removed_paths.py`の配布先（`~/.claude`など）に登録日とともに足す。
  同名の自作ファイルを残すため、状態ファイルを含むファイルは`_REMOVED_PATHS_IF_CONTENT`に旧配布物のSHA-256かバイト列を登録し、一致した時だけ削除する。
  ディレクトリは`_REMOVED_PATHS`に`empty_dir_only=True`で登録する。
  Codex側のリンクも`~/.codex`の項目に同じ指定で足す。
  配布元を指すと確認できたリンクは、リンク先の中身にかかわらずリンクだけを削除する。
  改名では`setup_codex_links.py`の`_LINKS`も新しい名前に直す。
  個人の規範とスキルは`~/.agents`の項目へ足す（各CLI向けのリンク・区間・写しは、元がなくなれば更新で消える）。
  共有のSSH公開鍵を`private_authorized_keys`から外す時は、同じ変更で`pytools/update_ssh_config.py`の`_REMOVED_AUTHORIZED_KEYS`へ鍵本体と登録日を足す。
  登録した鍵は`update-ssh-config`が各端末の`~/.ssh/authorized_keys`から消す。
  登録日から6か月を過ぎた項目は一覧から削除する（運用は`pytools/_internal/removal_registry.py`）。
- `AGENTS.md`（リポジトリ直下）: dotfiles編集者向けの案内で、Claude CodeとCodexの両方が読む。
  指示の二重管理を防ぐため本リポジトリには`CLAUDE.md`を置かず、ホスト共通で`AGENTS.md`に従う。
  ローカル用の`CLAUDE.local.md`を置く場合は、`atk setup-project`でGit追跡外のアダプターを置く。
