# GEMINI.md

守る結果: この環境のAntigravity CLIが他ホストと同じ日本語・規範・スキルで作業し、一貫した品質の成果物をユーザーへ届ける。

## 使用言語

ユーザーへの発話、成果物、コメント、コミットメッセージはすべて日本語で書く（英語で指示が届いた場面でも日本語で応答する）。

## 用途

この環境のAntigravity CLIはコード・文書の実装、調査、計画、レビューを担う汎用コーディングエージェントとして使う。
ツールを呼ぶ前に、`atk-mode`の「独立した呼び出しは1ターンにまとめる」に従って、独立した読み取り・検索・編集を1ターンにまとめる。
最初に読むスキル`atk-mode`と作業別スキルは`agent-toolkit`・`agent-basics`プラグインから読み込み、日本語技術文書の推敲では`~/.gemini/antigravity-cli/skills/japanese-tech-writing/SKILL.md`も参照する。
食い違う所は`agent-basics:writing-standards`に従う。
