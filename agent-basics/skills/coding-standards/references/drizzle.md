# Drizzle ORM／Drizzle Kit

Drizzle（0.x系、[公式資料](https://orm.drizzle.team/docs/overview)）のスキーマ・マイグレーション・クエリで型二重管理・移行履歴欠落・SQLインジェクションを防ぐ基準を示す。

- TypeScriptの型は二重管理を防ぐためスキーマから推論させ、Relational Query API用のリレーションと`drizzle.config.ts`の`schema`・`out`・`dialect`・環境変数経由の`dbCredentials.url`を明示する。

## マイグレーション運用

- 本番は`drizzle-kit generate`と`drizzle-kit migrate`の2段階に分けて生成物（`drizzle/*.sql`と`snapshot.json`）をGitへcommitし、接続先の取り違えを防ぐ構成（必要に応じ`--config`分離）にする。
- `drizzle-kit push`は移行履歴が残らない害があるため、データ再生成が可能で履歴不要な隔離検証環境に限定する。

## クエリ・トランザクション・SQLインジェクション対策

- 条件組立・集計はQuery Builder、リレーション取得はN+1を防ぐためRelational Query APIを使う。
  複数テーブル更新は`db.transaction(async (tx) => ...)`内で全クエリを`tx`経由で実行して個別commitを防ぎ、行ロック対応方言では`.for('update')`や`.skipLocked()`を使う。
- 動的値を含む生SQLは注入を防ぐため文字列結合せず`sql`タグ付きテンプレートで書き、プレースホルダー非対応のテーブル名・カラム名には外部入力を渡さず定義済みオブジェクトを参照する。
