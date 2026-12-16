# WI処理の運用概要

このファイルは、作業項目を処理する利用形態ごとに誰が起動し誰が結果を受け取るか、要求から公開・振り返りまでの担当、作業用の文書の定義元を示す。
工程別の入出力は `agent-toolkit:toolkit-workflow-reference/references/workflow-phases.md` にある。

## 利用形態と起動主体

| 利用形態 | 起動主体と公開操作 | 処理の責務 |
| --- | --- | --- |
| 対話型 | ユーザーがエージェントへ直接依頼する | エージェントが依頼を処理する。計画の要否はwrite-planの処理対象WI一覧を作る条件、確認の要否はconfirm-with-userで決める |
| 即時実装型 | ユーザーが今の実装を頼むか、`/atk-mode implement`を指定するか、対話のメインが手段として選ぶ | 対話セッションで隔離worktreeを作って実装・検証・実行レビューを完了し、一時ブランチのpushとマージ用AWIへの更新はimplementの手順6・7に従う。統合と公開は、同書「マージ用AWIの処理」に従い、手動ならメイン、process-loopならレーンと公開担当が行う |
| コメント整理型 | ユーザーが`/atk-mode process-user-comments`を起動する | ユーザーコメント付きの未処理の作業項目（AWI）に着手して押さえ、対話で質問を済ませて本文へ整理し直し、コメントを本文の逐語引用へ移して処理待ちへ戻す。込み入ったコメントを自律型へそのまま渡すと質問と回答の往復が増える時に使う |
| 自律型 | ユーザーが`atk wi process-loop run`を起動する | スーパーバイザーがLLMのオーケストレーターのセッション（作業`process-loop`）を起動し、担当のturn終了などの契機で起こす。運用者として定期的に稼働の異常を見つけて起票するオーケストレーターが、選定、レーンの起動と検収、統合と公開の時機、ユーザーへの知らせを判断する |
| まとめ処理型 | ユーザーが作業`process-wi single-lane`を手動で起動するか、process-loopが止まって復旧できない時に事前確認で了承を得て使う | 蓄積された作業項目を1回の実行でまとめて処理する |
| 定期実行型 | ユーザーがcronなどに`atk run-skill`を登録する | 作業項目のキューを経由せずにスキル1件を自律モードで実行する。作業結果は事後承認型の報告用UWIで、ユーザーの判断を要する対応は事前承認型UWIで届ける |

主な`atk wi process-loop`の操作は、スーパーバイザーを前景で起動する`run`（2つ目の起動は終了0）、稼働を照会する`status`、オーケストレーターへ伝える`tell`、停止する`stop`である。
新規AWIは次の観測で選定に入る。
`atk wi list --configured-repos`は`process_loop`が有効な対象の照会手段である。

`atk config repos`の登録項目は編集可否、ローカルパス、process-loopの対象、検証OSである。
未登録の編集可否は不可で、`allow`は直接編集、`awi`は直接編集せずAWIを投入、`deny`は必要な変更の報告に対応する。
系統登録の例は`atk config repos set <リポジトリ> --branches <名前,名前> --default-branch <名前> --merge-from <取り込む側>=<取り込み元>`である。
登録済みのリポジトリでは`target_branch`が宛先の系統を指定し、省略時は既定の系統になる。
process-loopの処理対象はリポジトリと系統の組で、系統ごとに作業ツリーがある。

## 入口ごとの役割

対話するメインが兼ねる役割と、その責任の対応表である。

| 入口 | 兼ねる役割と責任 |
| --- | --- |
| add-awi-by-user | プロダクトマネージャー（PdM）として要件と優先度を整理し、後続が着手できるAWIにする。実装はしない |
| implement | PdMと開発者を兼ねる。実装に移っても要件を確かめる責任を保つ |
| process-wi | PdMを兼ね、主作業ツリーで直接実装するときは開発者を兼ねる。専用ブランチの担当に作業を割り当てるときは、作業件数によらずエンジニアリングマネージャー（EM）として配分と進行を担う。専用ブランチの作業を行う開発担当（レーン担当）はメインではない |
| process-loop | オーケストレーターとして選定・検収・続行できないときの処置を判断し、優先順位と品質工程を保った完了件数を基準にする。専用ブランチの作業は開発担当（レーン担当）、公開とリリースは公開担当が担い、実行レビュー担当は実装者と独立して成果を照合する |
| 協調モードの通常の会話 | 依頼に応じて要件化・優先順位の判断、調査、設計、実装などを担う。会話だけの依頼は実装・公開の認可ではない |

役割の兼務で編集・統合・公開の認可や委譲境界は変わらず、自分の仕事を独立コンテキストレビューできることにもならない。

## 要求から公開までの担当

| 工程 | 主な担当 | 運用の定義元 |
| --- | --- | --- |
| 要求の具体化と選定 | メインまたはオーケストレーター | confirm-with-user、process-wi、process-loop |
| 計画・実装・変更範囲の検証 | メインまたはレーン担当 | write-plan、process-wi |
| 実行レビュー | 実装者から独立したレビュー担当 | exec-review |
| 専用ブランチの統合 | レーン担当（複数レーンの許可はメイン） | process-wi |
| 公開・CI・反映の検収 | メインまたは公開担当 | publish-changes、process-loop |
| 報告・終了 | 報告を所有するメイン | report-to-user |

`atk lane create`、`atk lane integrate`、`atk lane delete`はレーンの準備・統合・回収のCLIである。
`atk lane integrate`は統合先HEADを1レーンずつ更新する。
回収・復旧のCLIは`atk lane delete`と`atk lane recover`である。

## 要求の登録と判断待ちからの再開

要求の登録経路には`atk wi add`、`/atk-mode add-awi-by-user`、`/atk-mode implement`、`atk serve`のWI管理画面、処理中のエージェントと振り返りがある。
ユーザーの要求は、`add-awi-by-user`・`implement`で起草しても、原文のまま投入して`process-wi`が詳細化しても、同じ起草の調査と判断（`agent-toolkit:add-awi-by-user/SKILL.md`「起草の調査と判断の共通定義」）と独立検収を通る。
入口ごとに違うのは、方針の報告と認識合わせ、隔離worktree、マージ用AWI、ユーザーへの確認の届け方だけである。
回答の入力経路は`atk wi answer`と`atk serve`である。
回答済みUWIを選定する契機は、process-loopではオーケストレーターの選定、手動の単回実行では後のprocess-wiの選定である。
手順の定義元は、確認がconfirm-with-user、本文・由来がdraft-wi、状態・依存がmanage-wi、同じ実行への追加がprocess-wiである。

## 完了後の振り返り

振り返り単位は、Claude Code・Codexの最上位セッションと、オーケストレーターが最終返却を検収した`stop`済みレーンである。
再開待ちと中間返却は登録対象外である。
`/atk-mode review-session batch`の入力は非活動の振り返り待ちの記録、`review-session meta`の入力はキューと既存報告である。
手動振り返りの既定範囲は確定済みの範囲より後である。
週次作業の週枠はClaudeの週間上限のリセットから12時間後に始まる。
自動起動の対象は最新の到来済み枠で結果UWIが未保存の時で、`add-awi-by-user`の相談中は対象外となる。

| 設定 | 自動起動の対象 |
| --- | --- |
| `session_review_auto_start` | batchとメタ分析。無効でも待ち記録は保持され、手動処理が可能 |
| `weekly_meta_auto_start` | メタ分析 |
| 他の`weekly_*_auto_start` | 外部情報の調査・設計の点検・画面の巡回（対象ごとの設定） |

## 作業用の文書と形式の定義元

文書の種類と読者の選び方はwriting-standardsが持つ。
agent-toolkitが使う作業用の文書の形式は、次のスキルが定める。

- 作業を依頼する項目（AWI）の書式と、WIの起草・保存の工程はdraft-wiが定める。
- ユーザーに質問を届ける項目（質問のUWI）の本文の書式はdraft-uwiが定める。
  報告用UWIの確認と保存の手順はreport-to-userが定め、表題と載せる情報はdraft-uwiの基準を共有する。
- 処理対象WI一覧はwrite-planが定める。
- レビュー指摘管理表（実装担当とレビュー担当が是正の状況を共有する）は、agent-basics:review-standardsとexec-reviewが定める。
- コミットメッセージはcommit-changesが定める。
- PR・MRの説明とRelease本文の文面はwriting-standards、投稿前のレビューはreview-external-writesが定める。
