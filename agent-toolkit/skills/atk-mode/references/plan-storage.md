# 処理対象WI一覧の保存と参照

計画を保存する担当が規定の名前と場所に置き、後続のセッションと担当が計画と付属ファイルを確実に見つけて作業を引き継げるようにするための定義である。
処理対象WI一覧と付属記録の名前、置き場所、参照の書き方、保存の契機を定める。
名前と置き場所は`atk run-script wi-processing-list-create`、`atk run-script wi-processing-list-check`、`atk wi-processing-lists commit`が受理条件を検査し、外れた値は診断が直し方を示す。

## 計画ファイルの保存と参照

stemは次の形にする（`dd`は作成日、`HHmm`は作成時刻）。

| `起動経路` | stem |
| --- | --- |
| `agent-toolkit:atk-mode`の作業`process-wi`のレーン | `dd-HHmm_process-wi_レーンNN` |
| メインによる起動 | `dd-HHmm_<日本語の簡潔な名詞>` |

1. 処理対象WI一覧は、`atk run-script wi-processing-list-create --`で`$CLAUDE_CONFIG_DIR/wi-processing-lists`直下に`<stem>.md`として作る（既定の基点は`~/.claude`）。
   レーンは`--lane lane-NN`（2桁のレーン番号）を渡し、日時（実行環境のローカルタイムゾーン）、接頭辞、番号は作成処理が組み立てる。
   メインは`--name <名称>`を渡し、日時の接頭辞が無い名称にはUTCの日時が付き、`dd-HHmm_`で始まる完全なstemはそのまま使われる。
   同じstemがあれば、作成処理が末尾へ`-<小文字16進数4桁>`を付けて作り直す。
   保存先の正準形`dd-<名称>-<小文字16進数4桁>.md`は保存の時に作られるため、作成の時は上の表の形を使う。
2. 新しい計画は本文を持たず、付属ファイルとは同じstemで結び付く。
   本文の節を持つ保存済みの計画は、付属ファイルを固定の接頭辞`~/.claude/plans/`に続く1つのファイル名で指し、参照は接頭辞を展開せず、計画ファイルと同じディレクトリにファイル名を結合して解決する。
3. 一覧と付属記録の構成は`agent-toolkit:atk-mode/references/plan-format.md`の呼称の表にある。
   同じstemの既知の一時ファイル（`.lock`、`.bak`、`.tmp`）は作業環境が回収し、それ以外の同じstemのファイルは保存も削除もされずに残る。
   計画に属さない作業ファイルは、別の名前にしてmanaged-tempへ置く。
4. 自分が所有する一覧だけを更新する。
   所有セッションと最終更新時刻は`atk wi-processing-lists list`で確かめ、private-notesの中の一覧は同じコマンド群の取得と保存で更新する。
   計画の節を差し替える時は、行頭から完全に一致する見出し行など一意に特定できる境界を選び、各境界の一致が1件であることを確かめてから置き換える。
5. 新規の一覧は、実行レビューが収束するまで作業先で更新し、収束したら`atk wi-processing-lists commit <作業ファイルのパス>`で`private-notes/wi-processing-lists/yyyy/MM/`へ保存する。
   計画ファイルと付属ファイルは同じcommitで保存される。
   - `agent-toolkit:atk-mode`の作業`process-wi`のレーンが実行レビューの収束の前に終わる場合も、`agent-toolkit:atk-mode/references/lane-integration-format.md`「計画最終化」に従い、統合の記録を追記した後に1回保存する。
   - 実行レビューを行わない計画（観測だけの再開で取得した計画、「マージなし」の計画）も保存し、観測の完了と`計画検査完了`の通知は保存の契機から外す。
   - 保存済みの計画は完了した作業の記録として扱い、後のセッションで実装する時は新しい計画ファイルを作る（中断したレーンの再開は`agent-toolkit:atk-mode/playbooks/process-wi.md`に従う）。
   - 保存済みの計画をcheckoutして履歴の書き換えに追従させた主体は、その工程の最後に、更新した全ての計画バンドルを`atk wi-processing-lists commit`で保存し直す。
     未完了のWIと延期（adopt）を含む計画も対象にし、終了コード0と、未適用・未完了の警告が無いことを確かめる。

旧作業先は `$CLAUDE_CONFIG_DIR/plans`（既定は `~/.claude/plans`）、旧保存先はprivate-notes直下の `plans/` である。
private-notesの場所は `atk config get private_notes` で確認できる。
旧作業先の中断記録と旧保存先の記録は元の場所で扱う。
保存済みの記録は取得して更新したら、取得元へ保存し直す。
新旧に同じ相対名がある場合は絶対パスで取得元を指定する。
CI対応レビュー指摘管理表は一覧とは別の種類で、各保存先の`ci/`に保存する。
