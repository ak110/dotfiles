# キューの状態と依存の仕様

WIの固定パスは`private-notes/yyyy/MM/<filename>`、種別と保存状態はfrontmatterの`type`と`state`で表す。
状態を遷移してもパス、内部キー、画面のURLは変わらない。
重要フラグ`important: true`は省略がfalseで、フィルターは`all`、`yes`、`no`である。
`atk wi set-priority --reason`は`priority: urgent`と本文の「優先の根拠」を設定する。

## 状態と一覧集合

| 分類 | 値 | 意味 |
| --- | --- | --- |
| 保存状態 | `inbox` | 次の処理主体による取得を待っている。依存が未解決なら`blocked`と判定する |
| 保存状態 | `processing` | `process-wi`などが取得し、処理を進めている |
| 保存状態 | `hold` | ユーザーかエージェントが編集中のため、自動処理の対象から外れている |
| 保存状態 | `adopted` | 採用した要求の実施が完了した |
| 保存状態 | `rejected` | 全ての要求を採用しないことが確定した |
| 導出判定 | `ready` | 全ての依存先が終了し、UWIの回答、metadata、計画が有効で着手できる |
| 導出判定 | `blocked` | 依存の未完了、cooldownの未到来、metadataの不備で着手できない。回答が未保存のUWI自身も`blocked`とする |
| 一覧集合 | `active` | `inbox`、`processing`、`hold`の総称。未終了の項目を一覧する範囲 |
| 一覧集合 | `processable` | `inbox`と`processing`の総称。着手できるか（`ready`）は個別に判定する |

## 依存先の解決

依存先には、`target_repo`が異なるリポジトリの項目も指定できる。
同じファイル名の項目が複数の`target_repo`にある時は、依存元と同じ`target_repo`の項目を依存先とし、それが無ければそのファイル名を持つ全ての項目を依存先とする。
依存は`atk wi set-dependencies <filename> --depends-on <filename>`で、`inbox`、`processing`、`hold`の項目へ登録する。
このコマンドは保存状態を変えないため、保留の間に本文の修正と依存の確定をまとめて行える。
依存による`blocked`はメタデータの依存から導く。
冷却時間など別の着手条件は「状態と一覧集合」のとおり別に判定する。

## 対象と一覧の仕様

重要度のフィルターは一覧、検索、全件表示、Webの一覧にある。
重要フラグは選定、着手順、状態遷移を変えない。
`atk config get private_notes`が返すのはAWI、UWI、処理対象WI一覧を保管するリポジトリで、各WIの`target_repo`ではない。
`atk wi commit`は年月ごとの固定ディレクトリのWIと処理対象WI一覧を含む未コミット差分を確定する。
