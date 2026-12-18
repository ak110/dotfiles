# キューの状態と依存の仕様

WIの固定パスは`private-notes/yyyy/MM/<filename>`であり、状態遷移してもパス・内部キー・画面URLは変わらずfrontmatterの`type`と`state`だけで表す。

## 状態と一覧集合

| 分類 | 値 | 意味 |
| --- | --- | --- |
| 保存状態 | `inbox` | 次の処理主体による取得を待っている（依存未解決時は`blocked`判定） |
| 保存状態 | `processing` | 所有者（`owner`）が処理進行中または押さえている |
| 保存状態 | `hold` | ユーザーが保留し、ユーザーが解くまで自動処理対象から外れている |
| 保存状態 | `adopted` | 採用した要求の実施が完了した |
| 保存状態 | `rejected` | 全要求の不採用が確定した |
| 導出判定 | `ready` | 全依存先が終了し、回答・metadata・計画が有効で着手可能である |
| 導出判定 | `blocked` | 依存未了・冷却期限未到来・metadata不備・未回答UWI自身により着手できない |
| 一覧集合 | `active` | `inbox`・`processing`・`hold`の未終了項目全体 |
| 一覧集合 | `processable` | `inbox`と`processing`の総称（`ready`かは個別判定） |

## 依存先の解決

依存先には異リポジトリ項目も指定でき、同名項目が複数`target_repo`にある場合は同`target_repo`優先・不在時は全一致項目を依存先とする。
`atk wi set-dependencies <filename> --add <filename>`（既存依存保持、`--depends-on`は全置換）は保存状態を変えないため、押さえ中に本文修正と依存確定を一括で行える。

## 対象と一覧の仕様

`atk config get private_notes`はAWI・UWI・処理対象WI一覧の保管リポジトリ（各WIの`target_repo`とは別）を返し、`atk wi commit`は年月階層のWIと一覧を含む未commit差分を確定する。
