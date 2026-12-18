# 会話の容量と作業の区切り

会話容量の上限到達による文脈喪失や中途半端な自動圧縮を防ぐため、PostToolUseの容量通知を受けたときは実行中の操作を終えた区切りで会話種別に応じた処置を取る（読込契機は`agent-toolkit:atk-mode/SKILL.md`「会話の容量と作業の区切り」）。

- 対話メイン: 操作の区切りで`agent-toolkit:host-claude-code/SKILL.md`「長時間待機前の会話圧縮」または`agent-toolkit:host-codex/SKILL.md`「容量の区切りでの処置」に従い明示圧縮する。
  圧縮前の応答には`agent-toolkit:report-to-user/SKILL.md`「振り返り候補」の未記入分を残す（明示圧縮できない場合は処置済み扱いせず通常待機か安全区切りで続行する）。
- 委譲先: 明示圧縮の予約は対話メイン専用であり自動圧縮は作業区切りを選べないため、`agent-toolkit:delegate/references/subagent.md`「返却と終了」に従って後任へ引き継ぐ。
- `process-loop`のオーケストレーター: `atk wi process-loop handoff`でスーパーバイザーへ世代交代を求める。
