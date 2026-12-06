# 一次回収から漏れた資源の回収

process-loopのオーケストレーターが、一次回収から漏れた資源を回収の判定と同じ入口から見つけ、利用中の資源を消さずに残りを放置しないための手順である。

- 全所有分は`--session-id`を付けない`lane delete --list`で読み、所有sessionが終了した旧登録（交代前の所有者、撤去した常駐スケジューラーなど）も含める。
  `agent-toolkit:process-loop/SKILL.md`「制約」の`--session-id <スーパーバイザーの会話ID>`付きの一覧は現所有分だけを返す。
- レーンの回収は、終了した作成者の試行（`agent-toolkit:run-commands/references/managed-temp.md`「試行用worktree」）も扱う。
  originの作業branchは、担当の引き継ぎ記録（`agents start`が返す`handoff_record_path`）の予定の行で候補を見つけ、作成済みの行と`agent-toolkit:commit-changes`「作業用ブランチと退避物の扱い」の確認を満たすものだけを消す。
  予定だけ・所有か用途の不明なrefは保持して報告する。
- 残りを利用中・回収可能・判定不能に分け、件数と最古の経過時間で確かめ、回収可能な残りを放置しない。
  通知や棚卸しを回収の代わりにしない。
- 統合済みの旧登録は回収する。
  未統合の旧登録は、そのWIを再開するなら既存の成果を新しいレーンへ引き継ぎ（`lane create --reuse-record`）、再開しないなら不要と確定して退避を作らずに回収する（`lane delete --discard`）。
- 稼働中、別の用途、所有や利用を判定できない資源は消さず、名前や経過時間だけで回収しない。
