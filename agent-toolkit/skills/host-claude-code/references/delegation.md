# Claude Codeでの委譲の通知と出力

- `agents_server`が起動したClaudeの委譲先は起動本文で、`Agent`ツールの委譲先はSubagentStartの通知で、委譲先の入口を受け取る。
- 同期起動の結果はツールの戻り値、背景起動の直接の子の結果は完了通知（task-notification）に届く。
  完了通知はターンが終わったことを示すだけで、`idle_notification(available)`は待機可能な状態を示す。

`Agent`ツールの`output_file`はセッションのJSONLへのシンボリックリンクの場合がある。
リンク先の更新時刻は`stat -L -c %Y -- <output_file>`（macOSは`stat -L -f %m -- <output_file>`）、行数は`wc -l -- <output_file>`で取得できる。
