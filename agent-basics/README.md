# agent-basics

コード・設計・テスト・レビュー・文章の品質基準を、作業に応じて読むスキルとして提供する。
分野やプロジェクトの種類を問わず使える汎用の品質基準である。
最初に`agent-basics:quality-principles`を読み、文章を書く時は`agent-basics:writing-standards`、見直す時は`agent-basics:review-standards`を使う。
事実の主張の調査と検証は`agent-basics:evidence-standards`が扱い、命名・文章チェック・出力メッセージやADRなどの成果物別基準は`agent-basics:writing-standards`の参照資料に統合されている。
コードと依存パッケージ管理・バージョン番号は`agent-basics:coding-standards`、設計と判断根拠は`agent-basics:design-standards`、テスト設計は`agent-basics:testing-standards`が扱う。
画面の設計と操作の検証は`agent-basics:ui-ux-standards`、コードや文書の検索は`agent-basics:search`が扱う。
エージェント向け文書の構成は`agent-basics:agent-document-standards`、フックの設計は`agent-basics:agent-hook-design`が扱う。
原因分析と再発防止は`agent-basics:bugfix`、検証の実行と合否判定は`agent-basics:check-execution`、外部資料の取得手順は`agent-basics:fetch-sources`が扱う。
変更を複数モデルに壊させる敵対的レビューは`agent-basics:review-standards`、指摘の採否は`agent-basics:reviewee-standards`、仕組みと経緯の説明は`agent-basics:explain`が扱う。
アプリを操作して確かめる手順のスキル生成は`agent-basics:verify-skill`、形式検証のスキル生成は`agent-basics:formal-verification`が扱う。
履歴から繰り返す誤りを型にまとめて構造や自動チェックで防ぐ作業は`agent-basics:harden-from-history`が扱う。
重要な操作の流れを一覧化してCIで固定する作業は`agent-basics:lock-golden-paths`が扱う。
プロジェクト全体でエージェントが誤りを入れにくい状態かを層ごとに点検・改善する作業は`agent-basics:improve-agent-readiness`が扱う。

## Claude Codeへの導入

```sh
claude plugin marketplace add ak110/dotfiles
claude plugin install agent-basics@ak110-dotfiles
```

プロジェクトの`.claude/settings.json`で`enabledPlugins`の`agent-basics@ak110-dotfiles`を`true`にする。
プロジェクト規範では、作成・修正時にwriting-standards、レビュー時にreview-standards、受けた指摘の採否を決める時にreviewee-standardsを起動する条件を明示する。
agent-toolkitを導入すると、同じマーケットプレイスのagent-basicsも依存として導入される。

## Codexへの導入

Codexのプラグイン画面で`ak110-dotfiles`マーケットプレイスの`agent-basics`を選び、プロジェクトで有効にする。
基本の起動スキルと読込表はClaude Codeと共通である。
agent-toolkitと併用する場合は、Codexでは両プラグインを明示的に導入・更新する。

## Agent Plugins 1.0.0

`agent-basics/plugin.json`と同じディレクトリの`skills/`を、Agent Plugins対応ホストへ渡す。
独立パッケージとして利用できる。

## 単独導入のブートストラップ

dotfilesリポジトリの[導入スクリプト](https://github.com/ak110/dotfiles/blob/master/install-claude.sh)は、Claude CodeとCodexへagent-basicsを単独導入でき、既存のtoolkit運用規範・MCP設定・atkラッパーを保持する。

```sh
curl -fsSL https://raw.githubusercontent.com/ak110/dotfiles/master/install-claude.sh | bash -s -- --basics-only
```

```powershell
# install-claude.ps1を取得してから実行する。
Invoke-WebRequest https://raw.githubusercontent.com/ak110/dotfiles/master/install-claude.ps1 -OutFile install-claude.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File ./install-claude.ps1 -BasicsOnly
```

Bashの単独導入はPython 3を前提とし、agent-basicsを導入する。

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
