# WI処理の運用概要

WIの利用形態・役割分担・要求登録から公開と振り返りまでの流れを示す。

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

process-loop（`atk wi process-loop run`）でWIが登録から振り返りまで進む段と、その段にあるかを確かめるコマンドを示す。
`<WI>`はWIのファイル名を指す。
対応中のWIは`atk wi list`、採用済みのWIは`atk wi list --state adopted`で探し、`atk wi show <WI>`で本文を読む。

| 段 | 決める人 | 何を見て決めるか | 結果を書く先 | 今の状態を見るコマンド | 手順 |
| --- | --- | --- | --- | --- | --- |
| 1 登録 | ユーザー、対話のセッション | 要望、不具合 | private-notesの`inbox` | `atk wi list` | `agent-toolkit:intake-request`、`agent-toolkit:confirm-with-user`、`agent-toolkit:draft-wi`、`agent-toolkit:manage-wi` |
| 2 起こす | スーパーバイザー | キュー、伝言、定期の期日 | スーパーバイザーの状態 | `atk wi process-loop status` | `agent-toolkit:process-loop` |
| 3 オーケストレーターの起動 | スーパーバイザー | 工程`orchestrate`の候補、利用枠 | 同上 | `atk wi process-loop status` | `agent-toolkit:process-loop` |
| 4 選定 | オーケストレーター | 候補の表 | `judgment selection` | `atk wi process-loop candidates` | `agent-toolkit:process-loop`、`agent-toolkit:process-wi` |
| 5 レーンの作成と着手 | オーケストレーター | レーンの上限、WIの待ち | レーンの割り当て、WIの`processing` | `atk status` | `agent-toolkit:process-wi` |
| 6 担当の起動 | agents_server | 工程別モデルの候補、利用枠 | セッションの登録 | `atk agents list` | `agent-toolkit:delegate` |
| 7 実装とレビュー | レーン担当 | WIの本文、実行レビューの指摘 | commit、レーンの報告 | `atk wi process-loop snapshot` | `agent-toolkit:write-plan`、`agent-toolkit:verify-changes`、`agent-toolkit:exec-review` |
| 8 統合か引き渡し | レーン担当、オーケストレーター | この場所が公開担当か | 統合用の作業ツリー、またはマージ用AWI | `atk wi process-loop snapshot`、`atk wi list` | `agent-toolkit:process-wi` |
| 9 採用 | 統合するレーン担当 | 完成条件 | WIの`adopted`（公開後の確認だけが残るWIは延期`adopt`と反映後の観測の再開記録） | `atk wi show <WI>` | `agent-toolkit:process-wi`、`agent-toolkit:manage-wi` |
| 10 公開 | 公開担当のオーケストレーター | 統合の結果、未処置のWIと未統合の差分がないこと | リモートの対象ブランチ | 公開担当が記録した送信OIDを`git ls-remote <公開先> refs/heads/<対象ブランチ>`の結果と照合し、その送信OIDのCIを確認する（GitHubなら`gh run list --commit <送信OID>`） | `agent-toolkit:publish-changes` |
| 11 反映後の観測 | 延期`adopt`のWIを再開する担当 | 公開した配布物での完成条件 | WIの観測の記録 | `atk wi show <WI>` | `agent-toolkit:process-wi`、`agent-toolkit:report-to-user` |
| 12 振り返り | 定期の起動 | セッションの記録 | 報告用のUWI、AWI | `atk wi list` | `agent-toolkit:review-session`（自動の起動は`atk config`の`session_review_auto_start`・`weekly_*_auto_start`） |
