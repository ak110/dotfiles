# Claude Codeでの委譲の通知と出力

- `agents_server`起動のClaude委譲先は起動本文、`Agent`ツール委譲先はSubagentStart通知と依頼文で委譲先入口を受け取る。
- 同期起動結果はツール戻り値、背景起動の直接の子の結果は完了通知（task-notification）に届き、`idle_notification(available)`は完了でなく待機可能状態を示す。
- `Agent`の`output_file`はJSONLへのシンボリックリンクの場合があるため、更新時刻は`stat -L -c %Y -- <output_file>`（macOSは`stat -L -f %m -- <output_file>`）、行数は`wc -l -- <output_file>`で観測する。
