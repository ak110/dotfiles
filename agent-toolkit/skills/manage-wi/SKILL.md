---
name: manage-wi
user-invocable: false
description: >
  WIを取得・押さえ・待たせる・移管・終了する時、状態と依存を確かめる時、回答済みUWIを扱う時に使う。
---

# WIの状態遷移と本文取得

## 目的

WIの所有押さえ・待機・回答取り込み・終了を`atk wi`経由で一貫して管理し、並行作業の競合やprivate-notes破損を防ぐ。
待ちとfrontmatterの詳細は`agent-toolkit:manage-wi/references/wi-fields.md`を参照する。
UWI回答処理は`agent-toolkit:manage-wi/references/records.md`と`agent-toolkit:manage-wi/references/answer-transitions.md`を参照する。

## 主な手順

- **押さえと解放**: 着手・本文更新・マージ用更新時は`atk wi start-processing`（新規は`atk wi add --start-processing`）で所有を押さえ、中断や待機設定後は`atk wi return-to-inbox`で戻す。
  ユーザーの保留（`hold`）はユーザー明示指示時の`--user-instruction`を除きエージェント側で設定・解除しない。
- **承認型UWIと元項目**:
  - 事後承認型UWIは元項目を留めずに終了させる（肯定単独回答は自動`adopted`、是正回答はそのUWI自体を作業要求として処理する）。
  - 事前承認型UWIは`atk wi set-dependencies <元項目> --add <UWI>`と再開条件の追記を両方保存してから元項目を`return-to-inbox`する。
- **回答後の状態遷移**: UWI回答の取り込み・方針保存判定（`--answer-dispositions`）・元項目再開は`agent-toolkit:manage-wi/references/records.md`「回答後の状態遷移」に従う。
  `atk run-skill`の再実行時の引き取りも同資料「`atk run-skill`の過去の実行のUWI」に従う。
- **終了と統合引き継ぎ**: 採用要求をすべて満たしたAWIは`atk wi adopt`（実装commitは`--commit`）、全要求不採用が承認済みで確定した場合だけ`atk wi reject`で閉じる。
  別AWIへ統合した元項目は統合先を`depends_on`に置いて完了後に`rm`（未参照時）または`adopt`する。

## 注意点

### 対象リポジトリとprivate-notesの区別

対象リポジトリとWI/計画を保管するprivate-notesリポジトリを混同しない。
競合や履歴破損を防ぐため、private-notesの読み書きは直接編集や手作業Git操作をせず`atk wi`・`atk wi-processing-lists`経由で実行する（未push時は`atk wi commit`で同期する）。
WI本文を更新する時は`agent-toolkit:draft-wi/SKILL.md`に従い現行結論だけを簡潔に保ち、時系列の作業履歴を追記して肥大化させない。
競合解消やCI修正など作業で解ける課題に`cooldown_until`を付けて放置しない。
