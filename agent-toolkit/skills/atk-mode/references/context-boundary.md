# 会話の容量と作業の区切り

会話の容量の区切りで作業の文脈を失わずに続けるため、容量を確かめる時機と、区切りに達した時の処置を入口ごとに定める。
読む契機は`agent-toolkit:atk-mode/SKILL.md`「会話の容量と作業の区切り」にある。

- 対話メインと`agents_server`の委譲先は、大きな読取りの後に次の長い操作を始める前と、背景待機を起動する直前にも`atk run-script context-boundary -- --engine <claude|codex> --session-id <現在の会話ID>`で確かめる。
  会話IDは当該ホストの起動通知か会話のメタデータ（委譲先はシェルの`CLAUDE_CODE_SESSION_ID`か`CODEX_THREAD_ID`）から得て、別の会話・委譲元のIDで代用しない。
  `boundary_due: null`は未計測であり、到達とも未到達とも判定しない。
- 対話メインは、`boundary_due: true`なら操作を終えた区切りで、host-claude-codeの「長時間待機前の会話圧縮」かhost-codexの「容量の区切りでの処置」で明示圧縮する。
  どちらもできなければ処置済みとせず、通常どおり待機するか安全な区切りから作業を続ける。
  Claude Codeのメイン会話の圧縮は要約モデルを呼ばず、費用は復元で読み直す分だけが残る。
- 委譲先は自分で圧縮を予約できない（予約は対話メイン専用で、ホストの自動圧縮は作業の区切りを選ばない）ため、`agent-toolkit:delegate/references/subagent.md`「返却と終了」に従って後任へ渡す。
- process-loopのオーケストレーターは起動依頼のとおり`atk wi process-loop handoff`で交代を求める。
