# WI処理の運用概要

作業項目（WI）の利用形態・役割分担・要求登録から公開と振り返りまでの流れを示す。

## 利用形態と起動主体

| 利用形態 | 起動主体 | 処理の責務 |
| --- | --- | --- |
| 対話型 / 即時実装型 | ユーザー依頼、`/atk-mode implement` | メインが要件を固め、隔離worktreeで実装・検証・実行レビュー・公開またはマージ用AWI化まで進める |
| 起票 / コメント整理型 | `/atk-mode add-awi-by-user`、`process-user-comments` | 着手可能なAWIの登録やユーザーコメントの本文統合を行う |
| 自律巡回 / まとめ処理型 | `atk wi process-loop run`、`/atk-mode process-wi` | オーケストレーターが選定・レーン委譲・検収・統合・公開を進める |
| 定期実行型 | `atk run-skill` | 単一スキルを自律モードし、結果を報告用UWI・要判断事項を質問UWIで届ける |

`atk config repos`でリポジトリ別の編集可否（`allow`・`awi`・`deny`）・ローカルパス・`process-loop`対象・対象ブランチを管理する。

## 入口ごとの役割

- `add-awi-by-user`はPdMとして要件と完成条件を固めて登録し、実装は行わない。
- `implement`はPdMと開発者を兼ね、隔離worktreeで実装と独立検収を完遂する。
- `process-wi`と`process-loop`はPdM/EM（オーケストレーター）として配分・検収・公開時機を担い、レーン担当・レビュー担当とコンテキストを分ける。

## 要求の登録から公開・振り返りまでの定義元

- 要求の具体化・登録・状態管理: `agent-toolkit:intake-request`、`agent-toolkit:confirm-with-user`、`agent-toolkit:draft-wi`、`agent-toolkit:manage-wi`
- 計画・実装・検証・実行レビュー: `agent-toolkit:write-plan`、`agent-toolkit:verify-changes`、`agent-toolkit:exec-review`
- レーン統合・公開・CI・完了報告: `agent-toolkit:process-wi`、`agent-toolkit:publish-changes`、`agent-toolkit:report-to-user`
- 完了後の振り返り: `agent-toolkit:review-session`（自動起動は`atk config`の`session_review_auto_start`および`weekly_*_auto_start`に従う）
