---
name: design-standards
user-invocable: false
description: >
  設計案を選ぶ・比べる・レビューする時、構成要素・機構・例外・フォールバック・処理を止める判定を足すか変える時、
  計画を起草する時、変更後の設計品質を評価する時、既存の開発運用を見直す時や新しいプロジェクトの進め方を選ぶ時に使う。
  公開契約・認証認可・永続データ・状態と業務ルール、並行処理・非同期ジョブ・再試行・常駐プロセス、
  公開サービスの配置と義務、クラウドのIAM・公開設定、MCPツール、パスキー認証を設計・変更・レビューする時も使う。
---

# 設計の基準

このスキルは、要求を満たす設計案を選び、構成と責務を変更に強い形に保つための判断の基準を示す。
データとインターフェース、実行時の構造、公開サービスの義務、MCPツールなど、主題ごとの設計の決まりも持つ。

## 条件付きで読む資料

次の条件が成り立ったら、判断や操作の前にその資料の全文を読む。

- 設計案を選ぶ・比べる・採否を決める時、構成要素・機構・例外・フォールバック・処理を止める判定を加えるか変える時、修正対象の存在意義や責務の配置を点検する時は、次の2つを読む。
  `agent-basics:design-standards/references/design-heuristics.md` と `agent-basics:design-standards/references/design-evaluation.md` である。
  計画の起草、実装の完了前、実行レビューで変更後の設計品質や累積したファイル構成を評価する時（エージェント向け文書だけの変更を含む）と、外部資料（論文、ベンチマーク、他プロジェクトの事例など）に基づく改善案を提案・評価する時も読む。
- 統合、レビュー、試験などの既存の開発運用を見直す時や、新しいプロジェクトで開発の進め方を選ぶ時は、`agent-basics:design-standards/references/development-practices.md` を読む。
- 次のいずれかの設計・変更・レビューでは、`agent-basics:design-standards/references/design-data-interfaces.md`を読む。
  対象は、公開契約と呼び出し元への出力（API、CLI、設定、Webhookなど）、認証・認可・ファイルの受理、永続データ（DB・外部操作との組合せ・保持・移行・削除）、一時状態を含む状態や業務ルールを持つ機能とその不変条件、部品を結ぶイベントやメッセージである。
  契約や永続データは、対話やWIで案を出す時点から対象になる。
  これらを変えない内部名だけの改名は、計画の有無によらず対象外である。
- 次を設計・変更・レビューする時は、`agent-basics:design-standards/references/design-runtime.md` を読む。
  並行処理と排他、イベントループ上の処理、複数の主体が同じ保存先へ書く構成、非同期ジョブ・再試行（足す・変える時を含む）・定期実行・常駐プロセス、キャッシュ、長時間接続、常駐サービスと配下の停止・再開・切替である。
  負荷制御と外部呼び出し、負荷・データ・外部システムの条件に依存する技術仕様や非機能要件、後の工程が使う前提を変える工程を含む多段の手順も含む。
  インターネットへ公開するサービスの設計・配置（コード変更の有無を問わない）と、公開用の証明書・DNS・リバースプロキシの設定でも読む。
- クラウドのアカウント・IAM・公開設定・監査ログと、それを定義するIaCを新設・変更・レビューする時は、`agent-basics:design-standards/references/cloud-account-baseline.md` を読む。
- ゲームの操作感・リアルタイム描画・音響・同期・LLMシステムで案や考慮漏れを探す時は `agent-basics:design-standards/references/domain-vocabulary.md` を読む。
- MCPサーバーまたはホスト登録ツール（Function hooksなど）の説明、引数、応答を設計・実装・変更・レビューする時は、`agent-basics:design-standards/references/mcp-server-design.md` を読む。
- パスキー（WebAuthn）による認証を設計・実装・レビューする時は、`agent-basics:design-standards/references/webauthn.md` を読む。
- ユーザーが法令上の義務やプライバシーの確認を依頼した時は、`agent-basics:design-standards/references/public-service-obligations.md` を読む。
  不特定のエンドユーザーへ公開・提供するWebサービスやアプリで、第三者サーバーからのリソース読み込みや解析・広告タグ、操作や入力の記録、宣伝メールの一斉送信、定期課金、エンドユーザーの投稿の公開または会員登録を新設・変更する時（その計画・作業項目の起草またはレビューを含む）も読む。
  自分用ツール、社内システム、ユーザーが自分で開く単体HTML成果物は、確認の依頼がある場合と、社外の不特定のエンドユーザーへ公開範囲を広げる変更の場合だけ対象になる。
  外部へ配布する物の公開と大幅な変更でも、第三者との通信の有無によらず読む。

## 問いから詳細を引く

変更に関係する問いだけを選び、答えが決まらなければ右の節を読む（回答は記録しない）。

| 分類 | 問い | 読む節 |
| --- | --- | --- |
| 基本 | 基準のデータの所在、書込者、要る整合性 | `agent-basics:design-standards/references/design-runtime.md`「並行処理・排他制御の設計観点」、`agent-basics:design-standards/references/design-data-interfaces.md`「状態と業務ルールの条件」 |
| 構成 | 確定を同期で返すか受付だけか、複数の所有者の更新、メッセージの種類の定義 | `agent-basics:design-standards/references/design-runtime.md`「応答と書込の保証」、`agent-basics:design-standards/references/design-data-interfaces.md`「複数の所有者にまたがる更新」「部品を結ぶメッセージ」 |
| 故障 | 重複実行、部分失敗・停止・更新の失敗からの回復 | `agent-basics:design-standards/references/design-runtime.md`「非同期ジョブ・リトライ設計」「常駐サービス設計」、`agent-basics:design-standards/references/public-service-obligations.md`「配布物の点検」 |
| 規模 | 読取と書込の伸び、キャッシュと元データの負荷、性能 | `agent-basics:design-standards/references/design-runtime.md`「キャッシュ設計」「負荷制御と外部呼び出しの設計」、`agent-basics:design-standards/references/design-heuristics.md`「設計案の予備選別」 |
| 観測 | 再配布せずに診断できるか、事象の世代・版 | `agent-basics:design-standards/references/design-runtime.md`「常駐サービス設計」「技術仕様と実利用環境の評価」 |

処理量の上限はcoding-standards、画面と一覧・検索の方式はui-ux-standards、検証の手法と網羅範囲はtesting-standardsが扱う。
