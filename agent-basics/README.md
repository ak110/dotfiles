# agent-basics

コード・設計・テスト・レビュー・文章の品質基準を、作業に応じて読むスキルとして提供する。
分野やプロジェクトの種類を問わずに使える。
ふだんはエージェントが作業に合うスキルを選んで読むため、ユーザーは作業をそのまま頼めばよい。

| 作業 | 使うスキル |
| --- | --- |
| どの作業でも最初に読む | `agent-basics:quality-principles` |
| 文章を書く（命名、文章チェック、出力メッセージ、ADRなどを含む） | `agent-basics:writing-standards` |
| 成果物を見直す（複数のモデルに、変更の不具合を探させるレビューを含む） | `agent-basics:review-standards` |
| 受けた指摘の採否を決める | `agent-basics:reviewee-standards` |
| 事実の主張を調べて裏付ける | `agent-basics:evidence-standards` |
| 外部の資料を取得する | `agent-basics:fetch-sources` |
| コードや文書を検索する | `agent-basics:search` |
| コードを書く、依存パッケージとバージョン番号を管理する | `agent-basics:coding-standards` |
| 設計を選び、判断の根拠を示す | `agent-basics:design-standards` |
| テストを設計する | `agent-basics:testing-standards` |
| 検証を実行して合否を判定する | `agent-basics:check-execution` |
| 画面を設計し、操作を確かめる | `agent-basics:ui-ux-standards` |
| 原因を分析し、再発を防ぐ | `agent-basics:bugfix` |
| 仕組みと経緯を説明する | `agent-basics:explain` |
| エージェント向け文書を構成する | `agent-basics:agent-document-standards` |
| フックを設計する | `agent-basics:agent-hook-design` |
| アプリを操作して確かめる手順のスキルを作る | `agent-basics:verify-skill` |
| 形式検証のスキルを作る | `agent-basics:formal-verification` |
| 過去の修正や指摘から、繰り返している誤りを洗い出し、設計や自動チェックで防ぐ | `agent-basics:harden-from-history` |
| 重要な操作の流れを一覧にし、CIで固定する | `agent-basics:lock-golden-paths` |
| エージェントが誤りを入れにくく、入れてもすぐ気付けるプロジェクトかを点検・改善する | `agent-basics:improve-agent-readiness` |
| 動画を作る | `agent-basics:video-production` |

## 導入先を選ぶ

Gitを用意し、agent-basicsを使う環境に合わせて次のいずれかの手順を選ぶ。

- [Codexだけ](#codexへの導入)
- [Claude Codeだけ](#claude-codeへの導入)
- [Claude CodeとCodexの両方](#claude-codeとcodexの両方への導入)

### Codexへの導入

Codex CLIでマーケットプレイスを登録し、agent-basicsをインストールする。
最後の一覧で`agent-basics@ak110-dotfiles`の状態が`installed, enabled`なら導入は完了である。

```sh
codex plugin marketplace add ak110/dotfiles --sparse .claude-plugin --sparse agent-toolkit --sparse agent-basics
codex plugin add agent-basics@ak110-dotfiles
codex plugin list --marketplace ak110-dotfiles
```

`--sparse`はGitで取得する範囲を指定する。
この例でインストールするのはagent-basicsだけである。
agent-toolkitも併用する場合は、Codexでは両プラグインを個別に導入・更新する。

### Claude Codeへの導入

```sh
claude plugin marketplace add ak110/dotfiles
claude plugin install agent-basics@ak110-dotfiles
```

プロジェクトの`.claude/settings.json`で`enabledPlugins`の`agent-basics@ak110-dotfiles`を`true`にする。
プロジェクト規範では、作成・修正時にwriting-standards、レビュー時にreview-standards、受けた指摘の採否を決める時にreviewee-standardsを起動する条件を明示する。
agent-toolkitを導入すると、同じマーケットプレイスのagent-basicsも依存として導入される。

### Claude CodeとCodexの両方への導入

先にClaude Code（`claude`）とCodex CLI（`codex`）を用意し、使うシェルの例だけを実行する。
どちらのスクリプトもagent-basicsだけを導入し、既存のagent-toolkitの運用規範・MCP設定・atkラッパーを保持する。

#### Bash

`curl`とPython 3（`python3`）も用意する。

```sh
curl -fsSL https://raw.githubusercontent.com/ak110/dotfiles/master/install-claude.sh | bash -s -- --basics-only
```

#### Windows PowerShell

`powershell`を起動し、`install-claude.ps1`と同名のファイルがないディレクトリで実行する。

```powershell
Invoke-WebRequest https://raw.githubusercontent.com/ak110/dotfiles/master/install-claude.ps1 -OutFile install-claude.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File ./install-claude.ps1 -BasicsOnly
```

## Agent Plugins 1.0.0

`agent-basics/plugin.json`と同じディレクトリの`skills/`を、Agent Plugins対応ホストへ渡す。
独立パッケージとして利用できる。

## 適用範囲

このプラグインが配るのはスキルと参照資料であり、常時フック・MCP・ホームへの運用規範の配送は含まない。
認可・WI・委譲・セッション管理・完了報告には利用プロジェクトの手順を適用する。
agent-toolkitはこれらの運用を提供し、品質判断でagent-basicsを参照する。
併用時の導入と最初の操作は[agent-toolkitのREADME](https://github.com/ak110/dotfiles/tree/master/agent-toolkit)を参照。

## 動画制作

短編や長編の動画を作るときは [video-production](skills/video-production/SKILL.md) を使う。
手元素材で全編を試写してから、有料生成が必要なカットと費用を確かめる。

- Claude Codeは `/agent-basics:video-production` を起動する。
- Codexはagent-basicsを有効にし、スキルの選択欄から `video-production` を選ぶ。
- Agent Plugins対応ホストは、プラグインの `video-production` を選ぶ。
  スキルを選べないホストでは、上のリンクから手順を開く。

所定の動画生成サービスや有料契約は必須ではなく、試写と差し替えには手元の編集環境を使う。

## Web実装の追加ガイド

Web技術の選択基準は本プラグイン単独で利用できる。
詳細ガイドの検索、Baselineによる互換性判断、実験的機能の保護、古い実装パターンの走査を補う場合は、[GoogleChrome Modern Web Guidance](https://github.com/GoogleChrome/modern-web-guidance)を任意で追加できる。
導入方法と無効化は同プロジェクトと利用ホストの案内を参照。

## ライセンス

[MIT License](LICENSE)。
取り込んだ第三者素材の許諾条件と改変表示は[第三者表示](THIRD-PARTY-NOTICES.md)を参照。
