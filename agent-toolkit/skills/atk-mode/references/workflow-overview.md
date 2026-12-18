# WI処理の運用概要

作業項目（WI）を処理する利用形態ごとの起動主体・役割分担・要求登録から公開と振り返りまでの流れ・作業文書の定義元を示す（工程別の入出力は`agent-toolkit:atk-mode/references/workflow-phases.md`）。

## 利用形態と起動主体

| 利用形態 | 起動主体と公開操作 | 処理の責務 |
| --- | --- | --- |
| 対話型 | ユーザーが直接依頼する | メインが依頼を処理する（計画作成条件は`agent-toolkit:write-plan`、確認要否は`agent-toolkit:confirm-with-user`） |
| 即時実装型 | ユーザーの即時実装依頼、`/atk-mode implement`、または対話メインの選択 | 隔離worktreeで実装・検証・実行レビューを完了し、`agent-toolkit:implement`に従い一時ブランチpushとマージ用AWI更新（または手動統合・公開）を行う |
| コメント整理型 | `/atk-mode process-user-comments` | 未処理AWIのユーザーコメントを対話で解消して本文へ統合し、自律処理での質問往復を防ぐ |
| 自律型 | `atk wi process-loop run` | スーパーバイザーがオーケストレーター（`process-loop`）を起動・起床させ、選定・レーン起動と検収・統合と公開・通知を継続判断する |
| まとめ処理型 | `/atk-mode process-wi single-lane`（または停止中の`process-loop`代替） | 蓄積された作業項目を1回の実行でまとめて処理する |
| 定期実行型 | cron等の`atk run-skill` | キュー非経由で単一スキルを自律モードで実行し、結果を報告用UWI、要判断事項を事前承認型UWIで届ける |

- `atk wi process-loop`の主要操作は`run`・`status`・`tell`・`stop`であり、有効対象は`atk wi list --configured-repos`で確認できる。
- `atk config repos`は編集可否（未登録は不可、`allow`は直接編集、`awi`はAWI投入、`deny`は変更必要性の報告）・ローカルパス・`process-loop`対象・検証OS・系統（`--branches`・`--default-branch`・`--merge-from`）を管理する。

## 入口ごとの役割

| 区分 | 兼ねる役割と責任 |
| --- | --- |
| add-awi-by-user | PdMとして要件と優先度を整理し、後続が着手可能なAWIを登録する（この作業自体は実装を行わない） |
| implement | PdMと開発者を兼ね、要件確定の責任を保ったまま隔離worktreeで実装・検収する |
| process-wi | PdMと（レーン割当時は）EMを兼ねて配分・進行・検収を担う（専用ブランチのレーン担当とは別主体） |
| process-loop | オーケストレーターとして選定・検収・続行不能時処置を担い、優先順位と品質を保った完了件数を最大化する |
| 協調モードの通常会話 | 依頼に応じて要件化・調査・設計・実装等を担う（相談のみの依頼は編集・公開の認可を含まない） |

役割を兼務しても編集・公開の認可範囲や独立コンテキストレビューの分離原則は変わらない。

## 要求から公開までの担当

| 工程 | 主な担当 | 運用の定義元 |
| --- | --- | --- |
| 要求の具体化と選定 | メインまたはオーケストレーター | `agent-toolkit:confirm-with-user`、`agent-toolkit:process-wi`、`agent-toolkit:process-loop` |
| 計画・実装・変更範囲の検証 | メインまたはレーン担当 | `agent-toolkit:write-plan`、`agent-toolkit:process-wi` |
| 実行レビュー | 実装者から独立したレビュー担当 | `agent-toolkit:exec-review` |
| 専用ブランチの統合 | レーン担当（複数レーン時の許可はメイン） | `agent-toolkit:process-wi`（`atk lane create`/`integrate`/`delete`/`recover`） |
| 公開・CI・反映の検収 | メインまたは公開担当 | `agent-toolkit:publish-changes`、`agent-toolkit:process-loop` |
| 報告・終了 | 報告を所有するメイン | `agent-toolkit:report-to-user` |

## 要求の登録と判断待ちからの再開

要求は`atk wi add`・`/atk-mode add-awi-by-user`・`/atk-mode implement`・`atk serve`・処理中エージェント・振り返りから登録される。
どの登録元でも`agent-toolkit:add-awi-by-user/SKILL.md`「起草の調査と判断の共通定義」と独立検収を通る。
UWI回答は`atk wi answer`または`atk serve`から入力され、`process-loop`または後続`process-wi`の選定で取り込まれる。
その定義元は`agent-toolkit:confirm-with-user`・`agent-toolkit:draft-wi`・`agent-toolkit:manage-wi`・`agent-toolkit:process-wi`である。

## 完了後の振り返り

最上位セッションと最終検収済み`stop`レーンを振り返り単位とし、`/atk-mode review-session batch`が非活動待ち記録、`review-session meta`がキューと既存報告を分析する。
週次枠はClaude週間上限リセット12時間後に開始し、`add-awi-by-user`相談中は自動起動の対象外とする。

| 設定 | 自動起動の対象 |
| --- | --- |
| `session_review_auto_start` | batchとメタ分析（無効時も待ち記録は保持され手動実行可） |
| `weekly_meta_auto_start` / 他の`weekly_*_auto_start` | 週次メタ分析 / 外部情報調査・設計点検・画面巡回 |

## 作業用の文書と形式の定義元

文書種別の選定は`agent-basics:writing-standards`、AWIと質問UWIの起草・保存は`agent-toolkit:draft-wi`、報告用UWIは`agent-toolkit:report-to-user`が定める。
処理対象WI一覧は`agent-toolkit:write-plan`、レビュー指摘管理表は`agent-basics:review-standards`と`agent-toolkit:exec-review`が定める。
コミットメッセージは`agent-toolkit:commit-changes`、PR/MR/Release投稿前検収は`agent-toolkit:review-external-writes`が定める。
