# agent-basics

コード・設計・テスト・レビュー・文章の品質基準を、作業に応じて読むスキルとして提供する。
分野やプロジェクトの種類を限らずに使える汎用の品質基準である。
基本の起動スキルは`agent-basics:writing-standards`と`agent-basics:review-standards`である。
文章の基準のうち、事実の主張の調査と検証は`agent-basics:evidence-standards`、文章チェックは`agent-basics:text-checks`が扱う。
依存の追加・更新・整理とバージョン番号は`agent-basics:dependency-standards`が扱う。
命名は`agent-basics:naming-standards`、出力メッセージ・ADR・スライドなど特定の成果物は`agent-basics:artifact-writing`が扱う。
原因分析は`agent-basics:bugfix`、検証の品質基準は`agent-basics:check-execution`、外部資料の取得手順は`agent-basics:fetch-sources`が扱う。
変更を複数のモデルに壊させる敵対的レビューは`agent-basics:adversarial-review`、仕組みと経緯の説明は`agent-basics:explain`が扱う。
アプリを操作して確かめる手順のスキルの生成は`agent-basics:verify-skill`、形式検証のスキルの生成は`agent-basics:formal-verification`が扱う。
履歴から繰り返す誤りを洗い出して構造や検査で無くす作業は`agent-basics:harden-from-history`が扱う。
重要な利用経路を一覧にまとめ、経路を壊す変更がCIで失敗するよう固定する作業は`agent-basics:lock-golden-paths`が扱う。
プロジェクト全体がエージェントにとって誤りを入れにくい状態かを層ごとに点検し、不足を改善する作業は`agent-basics:improve-agent-readiness`が扱う。

## Claude Codeへの導入

```sh
claude plugin marketplace add ak110/dotfiles
claude plugin install agent-basics@ak110-dotfiles
```

プロジェクトの`.claude/settings.json`で`enabledPlugins`の`agent-basics@ak110-dotfiles`を`true`にする。
プロジェクト規範では、作成・修正時にwriting-standards、レビュー・指摘採否時にreview-standardsを起動する条件を明示する。
agent-toolkitを導入すると、同じマーケットプレイスのagent-basicsも依存として導入される。

## Codexへの導入

Codexのプラグイン画面で`ak110-dotfiles`マーケットプレイスの`agent-basics`を選び、プロジェクトで有効にする。
基本の起動スキルと読込表はClaude Codeと共通である。
agent-toolkitと併用する場合は、Codexでは両プラグインを明示的に導入・更新する。

## Agent Plugins 1.0.0

`agent-basics/plugin.json`と同じディレクトリの`skills/`を、Agent Plugins対応ホストへ渡す。
独立パッケージとして利用できる。

## 単独導入のbootstrap

dotfilesリポジトリの[導入スクリプト](https://github.com/ak110/dotfiles/blob/master/install-claude.sh)は、Claude CodeとCodexへagent-basicsだけを導入できる。
既存のtoolkit運用規範、MCP設定とatkラッパーを保持する。

```sh
curl -fsSL https://raw.githubusercontent.com/ak110/dotfiles/master/install-claude.sh | bash -s -- --basics-only
```

```powershell
# install-claude.ps1を取得してから実行する。
Invoke-WebRequest https://raw.githubusercontent.com/ak110/dotfiles/master/install-claude.ps1 -OutFile install-claude.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File ./install-claude.ps1 -BasicsOnly
```

Bash版の単独導入はPython 3を前提とする。
単体インストーラーが導入するのはagent-basicsだけで、agent-toolkitは導入しない。

## 適用範囲

このプラグインが配るのはスキルと参照資料である。
常時フック、MCP、ホームへの運用規範の配送は含まない。
認可・WI・委譲・セッション管理・完了報告には、利用するプロジェクトの手順を適用する。
agent-toolkitはこれらの運用を提供し、品質判断でagent-basicsを参照する。
併用時の導入と最初の操作は[agent-toolkitのREADME](https://github.com/ak110/dotfiles/tree/master/agent-toolkit)を参照。

## 動画制作

短編や長編の動画を作るときは [video-production](skills/video-production/SKILL.md) を使う。
手元素材で全編を試写してから、有料生成が必要なカットと費用を確かめる。

- Claude Codeは `/agent-basics:video-production` を起動する。
- Codexはagent-basicsを有効にし、スキルの選択欄から `video-production` を選ぶ。
- Agent Plugins対応ホストは、プラグインの `video-production` を選ぶ。
  スキルを選べないホストでは、上のリンクから手順を開く。

所定の動画生成サービスや有料契約は不要で、試写と差し替えには手元の編集環境を使う。

## Web実装の追加ガイド

Web技術の選択基準は本プラグインだけで利用でき、Nodeやagent-toolkitは必須ではない。
詳細ガイドの検索、Baselineによる互換性判断、実験的機能の保護、古い実装パターンの走査を補う場合は、[GoogleChrome Modern Web Guidance](https://github.com/GoogleChrome/modern-web-guidance)を任意で追加できる。
導入方法と無効化は同プロジェクトと利用ホストの案内を参照。

## ライセンス

[MIT License](LICENSE)。
取り込んだ第三者素材の許諾条件と改変表示は[第三者表示](THIRD-PARTY-NOTICES.md)を参照。
