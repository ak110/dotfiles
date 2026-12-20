# セッション状態ファイルとフラグ：確認・操作スキル系

各状態の共通の設計、生存期間、排他、継承は`docs/development/internals-session-state-common.md`にある。

## 確認・操作スキル系

- `verification_bugfix`: 検証・CIの実失敗を観測した主体ごとに、最後の失敗のtool_use_idと案内待ちの印を保持する。
  PostToolUseが失敗を記録し、次のPreToolUseで案内待ちを排他消費して一度だけ原因分析を促す。
  起動成功、分類、報告書式、読取方式は追跡せず、送達やStopを遮断しない。
- `queued_utterance_notices`: `queued_utterances.py`が、ターンの途中の発話の通知のための記録のパスと読取位置（バイト）を保持する。
  UserPromptSubmitが記録の長さに合わせ、PostToolUseが人の`queued_command`を読んだ位置まで進める（記録の解釈は`queued_utterances.read_queued_commands`が担う）。
  位置がない会話では遡らずに今の長さから始め、記録を読めなければ位置を進めない。
  発話ごとの重複抑止は`notice_fingerprints`の`source_uuid`で行う。
