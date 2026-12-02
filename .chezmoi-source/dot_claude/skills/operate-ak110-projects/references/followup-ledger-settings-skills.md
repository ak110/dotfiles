# 追従台帳：品質基準とスキル

## 共通品質基準の参照をagent-basicsへ移す

- 項目ID: project-quality-references-agent-basics
- 実施日: 2026年10月
- 内容: プロジェクトの品質資料の参照、プラグイン設定、導入案内、読み込み契機をagent-basicsへそろえる
- 理由: 成果物の品質基準を、WIや委譲などの運用から独立して利用できるようにする
- 当てはまる条件: `AGENTS.md`や固有スキルが、agent-toolkitの旧品質資料を参照する
- 適用方法: 作成・設計・テストは`agent-basics:writing-standards`、レビューは`agent-basics:review-standards`へ接続し、各ホストの導入設定と既存の固有資料への参照を確認する
- 参照先: `github.com/ak110/pyfltr`の`AGENTS.md`、`.claude/settings.json`、`.codex/config.toml`、`docs/development/development.md`
- 適用済みの見分け方: 共通品質基準の提供元と導入案内がagent-basicsで一致し、専用担当を含め必要な資料へ到達できる

## 手順スキルを動詞始まりの名前にする

- 項目ID: procedural-skill-leading-verb
- 実施日: 2026年10月〜11月
- 内容: 順序だった作業手順を中心に持つスキルを、動詞で始まる名前へ改める
- 理由: 名前から何をするスキルかを読み取れるようにする
- 当てはまる条件: プロジェクト固有のスキルに、作業手順を中心とするものがある
- 適用方法: 手順を担うスキルを分類し、ディレクトリ名・frontmatter・呼び出し名・参照を一緒に変え、基準や契約を提供するスキルと機械用の別識別子は区別する
- 参照先: `github.com/ak110/pyfltr`の`.claude/skills/add-pyfltr-tool/SKILL.md`と`AGENTS.md`
- 適用済みの見分け方: 手順スキルの名前が動詞で始まり、ディレクトリ・`name`・呼び出し元が一致し、旧名の呼び出しや不要な中継が残らない

## PR・Issue・コミットのテンプレートでタイトルと本文の役割を分ける

- 項目ID: human-review-artifact-title-and-body
- 実施日: 2026年12月
- 内容: コミットの件名とPR・Issueのタイトルから、対象と変更か問題の種類が分かるようにする
- 理由: 背景を知らない読者も、一覧から対象を識別し、本文から理由や再現条件を判断できるようにする
- 当てはまる条件: リポジトリ固有の`.gitmessage`か、PR・Issueの入力テンプレートを持つ
- 適用方法: タイトルと本文の役割をテンプレートの短い案内に示す。
  本文では変更前の問題と変更後を分け、必要な条件・例外・検証を示し、長いログや試験結果の詳細は所在を記す
- 参照先: `github.com/ak110/dotfiles`の`agent-basics/skills/writing-standards/references/writing.md`「人が読む部分」と`.gitmessage`
- 適用済みの見分け方: 変更の対象と種類がタイトルだけで分かり、手段・原因の詳細で埋めていない。
  本文から変更の理由、判断や再現に要る条件、詳しい検証結果の所在が分かる
