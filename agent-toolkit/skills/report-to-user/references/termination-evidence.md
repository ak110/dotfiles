# 終了判断を記録するCLI

判断JSONの共通項目は`session_id`、`action`、対象の`work_id`、`reason`である。
操作によって`input_id`、`uwi_file`、`target_session_id`、`call_id`のいずれかが根拠になる。

Claude CodeとCodexの`atk run-script termination-evidence -- --context`は、現在の`session_id`と`work_id`を返す。
人間入力があれば直近の`input_id`と原文の`quote`も返し、なければ両方とも`null`になる。
判断JSONの`quote`は省略でき、指定された場合は取得した実体の全文と照合される。

## 対話で目的から選ぶ場合

1. `--context`で直近の人間入力と、現在の`work_id`、記録済みなら`selections`の各作業と根拠の位置を照合する。
   明示指定（`explicit`）と目的からの選択（`purpose`）を区別する。
   `reference`は根拠となる人間入力の識別子、`offset`は観測時点の記録のバイト数で、発話の先頭ではない。
   `transcript_path`のその位置までに届いた発話を、入力時に得た`input_id`と`quote`に照らす。
   補足では作業を変えず、独立した依頼がなく質問に答えるだけなら新たな記録は要らない。
2. 独立した依頼には、`session_id`、`input_id`、選んだ理由の`reason`、`action: start`、`entry`を持つJSONを作り、`atk run-script termination-evidence -- --decision-file <絶対パス>`で記録する。
   `entry`は選んだ作業名とし、別の依頼の照会だけに切り替えるときは`answer`とする。
   複数の目的は要求ごとに分け、返った`work_id`で区別する。
3. 元の依頼に戻るときは、現在の人間入力と元の`work_id`で`resume`を記録する。
   再開時は記録にある元の発話と照合し、記録が読めない場合も、操作の認可は原文と現行の契約から判断する。
