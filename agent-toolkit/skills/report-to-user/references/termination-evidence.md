# 終了判断を記録するCLI

判断JSONの共通項目は`session_id`、`action`、対象の`work_id`、`reason`である。
操作によって`input_id`、`uwi_file`、`target_session_id`、`call_id`のいずれかが根拠になる。

Claude Codeの`atk run-script termination-evidence -- --context`は、現在の`session_id`と`work_id`を返す。
人間入力があれば直近の`input_id`と原文の`quote`も返し、無ければ両方とも`null`になる。
判断JSONの`quote`は省略でき、指定された場合は取得した実体の全文と照合される。
記録は指定の作業だけに作用する。
完了を自己申告する記録操作はない。
