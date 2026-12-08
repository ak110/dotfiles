# 非同期振り返りの状態仕様

状態の保存先はOSアカウント共通の`{state_dir}/session-review/`（`_common/session_review_storage.py`）である。
各ファイルの構成と保持・回収の条件は`docs/development/design-session-review-startup.md`「batchの共有状態」にある。
走査索引（`record-index/`）の仕様は本書が正本である。

## 状態定義

batchの状態（待ち、処理済みの範囲、実行ごとのmanifest、排他、失敗の記録）は`_common/session_review.py`がOSアカウント共通で管理し、batchセッションが書くのは`finish`による分析完了の記録だけである。
待ちの登録、対象の選定と固定、アカウント共通の排他、報告の同期の検収、処理済みの確定、失敗報告AWIの重複確認、AWIが未完了の間の自動抑止、状態の回収は、起動元（run-skillとhook）が所有する。

- カタログ走査は、記録ごとの本文なしの値を`record-index/<runtime>-<走査rootのハッシュ>.json`（`_common/record_metadata_index.py`）へ保存する。
  記録の識別（inode・更新時刻・大きさ）と値を計算するコードのバージョンが同じ記録は解析し直さず、全記録の列挙とstatは照会のたびに行う。
  読み取れない索引と別のコードの索引は、解析し直した値で置き換える。
