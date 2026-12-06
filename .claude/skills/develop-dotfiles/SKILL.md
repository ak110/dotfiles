---
name: develop-dotfiles
user-invocable: false
description: >
  dotfilesの環境・専用worktree・一時複製・mise状態の準備、変更したatkの起動、依存更新、検証の選定・実行・判定、
  テストの配置・新設・編集・レビュー、テストとCIの所要、統合・公開・push前検証に使う。
  makeのupdate・test・format・setup-browser・setup-pwsh・test-browser、pyfltr・pytestの直接起動、画面の実描画も含む。
  commit type・メッセージ方針・.gitmessageの編集、Claude Code・Codex本体のバイナリ調査、review-sessionの固有資料の特定、
  dotfilesを含むprocess-wi（all-reposのオーケストレーターを含む）の所要目標と完了条件の適用時にも使う。
---

# dotfilesの開発手順

環境準備・検証・commitを行う担当は、これから行う操作に当たる行を選び、判断や実行の前に該当資料を全文読む。
これにより、dotfiles固有の環境・検証・commitの決まりを外さずに、変更を壊さず統合・公開できる。
リリース運用は`release-dotfiles`、配布元と配布先の対応は`dotfiles-repo-layout`が扱う。

## 作業と資料

| 作業・条件 | 読む資料 |
| --- | --- |
| 専用worktree・回収予定の検証用複製・miseの状態ディレクトリを準備する、専用worktreeの変更を`atk`で動かす | `.claude/skills/develop-dotfiles/references/worktree.md` |
| `make update`・`make update-actions`を実行の候補にする | `.claude/skills/develop-dotfiles/references/dependency-update.md`、更新後の検証は`.claude/skills/develop-dotfiles/references/verification.md`「変更範囲の検証の値」 |
| テストを追加・変更・レビューする | `.claude/skills/develop-dotfiles/references/verification.md`「テスト配置」、`.claude/skills/develop-dotfiles/references/verification-execution.md`「テストとCIの所要基準」 |
| 変更を検証する（対象の選定、pyfltr・pytest・`make test`・`make format`の実行） | `.claude/skills/develop-dotfiles/references/verification.md`「変更範囲の検証の値」、`.claude/skills/develop-dotfiles/references/verification-execution.md`「検証コマンドの実行」 |
| 統合準備完了を返すか受理する | `.claude/skills/develop-dotfiles/references/verification-publishing.md`「統合準備での行数検査」 |
| 統合の最終検証（変更ファイルのlintと直接importする試験）、公開前・push前の検証、ローカルの`make test`が実行しないCIジョブの確認、Windowsの更新を最後まで試す | `.claude/skills/develop-dotfiles/references/verification-publishing.md`（全節） |
| テストやCIの結果を成功時も含めて判定する | `.claude/skills/develop-dotfiles/references/verification-execution.md`「テストとCIの所要基準」 |
| `agent-doc-tone`の報告へ対処する | `.claude/skills/develop-dotfiles/references/verification-values-tone.md` |
| 画面を実描画で確認する、ブラウザーUI・ブラウザー経由のサーバー処理・静的ファイル・実ブラウザーテストを変える、ブラウザーとPowerShellの初期環境を準備する | `.claude/skills/develop-dotfiles/references/browser.md` |
| `atk`のCLIの変更を、commit前に実プロセスで動かして確かめる | `.claude/skills/verify/SKILL.md` |
| Claude Code・Codex本体のバイナリを検索する | `.claude/skills/develop-dotfiles/references/host-binaries.md` |
| コミットメッセージ方針や`.gitmessage`を編集する | `.claude/skills/develop-dotfiles/references/commit-message.md` |
| commitのtypeを判定する | `docs/development/commit-types.md`（判定例） |
| 本リポジトリを対象に含む`agent-toolkit:atk-mode`の作業`process-wi`（all-reposのオーケストレーターを含む）の所要時間目標と完了条件を適用する、選定の完了を判定する | `.claude/skills/develop-dotfiles/references/process-wi-duration.md` |
| `/atk-mode review-session`で本リポジトリ固有の振り返りの参照文書（所要時間の目標と振り返りの観点）を読む | Claude Codeでは`~/.claude/docs/session-review-dotfiles.md`、Codexでは`~/.codex/docs/session-review-dotfiles.md`（原本は`.chezmoi-source/dot_claude/docs/session-review-dotfiles.md`） |

## 読込表

| 時点または条件 | 全文読む資料 |
| --- | --- |
| 不変条件のテストの検証対象を探索する時 | `agent-basics:check-execution/references/verification-scope.md` |
