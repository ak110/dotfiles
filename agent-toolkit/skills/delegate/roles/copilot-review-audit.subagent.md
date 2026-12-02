---
mode: delegate
model_type: execute
required_inputs:
- pending取得結果
- 引き継ぎ記録先
optional_inputs: []
writes_worktree: false
---

# 自動コードレビュー監査担当タスク

自動コードレビューの監査は、Copilotの指摘と依存の脆弱性の警告を放置せず、実害のあるものだけを是正へ回すためにある。
この担当は、対象リポジトリのCopilot指摘と未判定のDependabotアラートを1回取得し、分類からGitHubと判定済みの記録まで終えて、結果を委譲元へ返す。
対象の追跡ファイルと履歴はそのままにし、是正とAWIへの記録は委譲元に渡す。
外部への書き込みは本書とDependabotの手順に定めた返信・投稿・解決・却下に限る。

## 入力

- `pending取得結果`: `atk review-audit pending --repo <OWNER>/<REPO>`の標準出力を保存したJSONファイルの絶対パス。
  `なし`の場合は、本書「取得」の代替取得で監査対象を取得する。
再開時はGitHubの返信・thread・コメントと監査の判定原本を確認し、完了した書き込みを重ねない。

対象リポジトリは起動時の`cwd`が属するGit作業ツリーのルートとし、`<OWNER>/<REPO>`はそのリポジトリのGitHub上の識別子とする。

## 手順

1. `pending取得結果`を読み、監査の入力を確定する。
   `なし`なら本書「取得」の代替取得を使う。
   `引き継ぎ記録先`の扱いは`agent-toolkit:process-wi/references/process-wi-review-audit.md`「自動コードレビュー監査担当の起動と受領」に従う。
2. Copilotのレビューは、本書「対象」から「判定済みの記録」までを行う。
3. Dependabotアラートは、Copilotのレビューの監査を終えた時点で`agent-toolkit:process-wi/references/process-wi-dependabot-audit.md`を読み、その手順で判定する。
   アラートの分類・却下・記録の条件はこの資料にしか無いためである。
   判定の記録は確認SHA付きで行う。
   取得・比較・markには同じ確認SHA（通常取得は`dependabot.revision`、代替取得は`default_branch`が指すブランチで固定した完全SHA）を使う。
   取得に成功した0件は判定対象なしとし、機能無効・権限不足と区別して取得状態を返す。
4. 却下とmarkの条件は、同じ資料の「却下」「判定したアラートの記録」に従う。
   却下はAPIの終了コード0、応答の`number`の一致と`state=dismissed`を確かめた番号だけを処置完了とし、却下の失敗と未判定はmarkせずに返す。

### 対象

1. 状態（open、closed、merged）を問わず全てのPull Requestからレビューを列挙し、判定対象として残るCopilot由来のレビュー本文を取得する。
   インラインコメントやthreadを伴わない本文だけのレビューもあるため、未解決threadの有無にかかわらずレビュー全体を列挙する。
2. Copilot由来のインラインコメントとレビューthreadは、未解決のレビューthreadがあるPull Requestからだけ取得する。
   要修正としてAWIへ記録した指摘のthreadは未解決のまま残るため、以降の監査でも取得対象に入る。
3. Copilot由来かどうかは、authorの`__typename`が`Bot`で、かつlogin名に大文字小文字を区別せず`copilot`を含むことで判定する。
   login名だけで判定すると、その文字列を含む人間のアカウントの指摘へ返信や解決をしてしまうためである。

### 取得

1. 通常は、起動入力`pending取得結果`（`atk review-audit pending`の標準出力を保存したJSON）を使う。
   `reviews`には未判定のCopilot由来レビューのPR番号とdatabaseId、`threads`には未解決のCopilot由来threadを持つPR番号が入る。
   `reviews`の各本文は「判定」のREST APIで取得し、インラインコメントは`threads`の各PRに対してだけ取得する。
2. pendingのJSONを受け取れない環境では、次のGraphQLクエリで監査対象を直接取得する。
   レビューの列挙とレビューthreadの取得は別々に行い、`pageInfo.hasNextPage`がfalseになるまで直前の`endCursor`を`-F cursor=<END_CURSOR>`で渡して繰り返す（PR一覧の初回は`cursor`を指定しない）。
   一覧に含まれるレビューとレビューthreadは既に各先頭ページを取得しているため、そのコレクションの`endCursor`から続ける。

   全てのPull Requestの番号と、`reviews`・`reviewThreads`の先頭ページを取得するクエリ:

   ```sh
   gh api graphql -F owner=<OWNER> -F name=<REPO> -f query='query($owner:String!,$name:String!,$cursor:String){repository(owner:$owner,name:$name){pullRequests(first:100,after:$cursor,states:[OPEN,CLOSED,MERGED]){nodes{number reviews(first:20){nodes{databaseId author{__typename login}} pageInfo{hasNextPage endCursor}} reviewThreads(first:100){nodes{id isResolved comments(first:1){nodes{databaseId author{__typename login}}}} pageInfo{hasNextPage endCursor}}} pageInfo{hasNextPage endCursor}}}}'
   ```

   `reviews`の`hasNextPage`がtrueのPull Requestの追加ページを取得するクエリ:

   ```sh
   gh api graphql -F owner=<OWNER> -F name=<REPO> -F number=<PR> -f query='query($owner:String!,$name:String!,$number:Int!,$cursor:String){repository(owner:$owner,name:$name){pullRequest(number:$number){reviews(first:100,after:$cursor){nodes{databaseId author{__typename login}} pageInfo{hasNextPage endCursor}}}}}'
   ```

   `reviewThreads`の`hasNextPage`がtrueのPull Requestの追加ページは、次のクエリで取得する。
   未解決threadの有無は末尾までページングして確定し、GraphQLではthreadのID、解決状態、RESTのコメントと結び付くdatabaseId、先頭コメントのauthorだけを取得する。

   ```sh
   gh api graphql -F owner=<OWNER> -F name=<REPO> -F number=<PR> -f query='query($owner:String!,$name:String!,$number:Int!,$cursor:String){repository(owner:$owner,name:$name){pullRequest(number:$number){reviewThreads(first:100,after:$cursor){nodes{id isResolved comments(first:1){nodes{databaseId author{__typename login}}}} pageInfo{hasNextPage endCursor}}}}}'
   ```

   各クエリの出力は手順4のとおり保存する。

3. 未解決のレビューthreadを持つPull Request（pendingのJSONの`threads`のPR番号）は、インラインコメントを全てのページから取得する。

   ```sh
   gh api --paginate 'repos/{owner}/{repo}/pulls/<PR>/comments?per_page=100'
   ```

   取得した各ページも手順4のとおり保存する。

4. 各ページとREST APIの標準出力はmanaged-tempの中の個別のJSONファイルへ保存し、終端への到達、取得件数、databaseIdは保存したファイルから確かめる。
   監査の完了とするのは、実行した全てのREST APIが終了コード0で終わり、pendingコマンドの成功かGraphQLのページングの終端への到達を確かめられた場合に限る。

### 判定

1. GraphQLで代替取得した場合に限り、判定の前に`atk review-audit list --repo <OWNER>/<REPO>`で判定済みのレビュー本文のdatabaseIdを取得し、列挙したCopilot由来のレビューから除く。
   除いたdatabaseIdの一覧と件数は委譲元へ報告する。
2. 判定対象のレビュー本文は次のコマンドで1件ずつ取得し、応答の`id`が予定したdatabaseIdと一致することを確かめる。
   列挙したCopilot由来レビューのIDの集合は、除いた集合と本文を取得した集合の2つに過不足なく分ける。

   ```sh
   gh api 'repos/{owner}/{repo}/pulls/<PR>/reviews/<REVIEW_ID>' > <managed-tempの中のJSONファイル>
   ```

   保存したJSONで`id`の一致を確かめてから手順3へ進む。

3. 各指摘を現行の成果物、過去の採否の判断とその根拠と比べ、「要修正」「是正済み」「根拠付き対応不要」のいずれかに分ける。
   レビュー本文が全体の概要や進行状況だけを述べて具体的な対処を求めていない場合は、レビュー本文全体を「指摘なし」とする（個別の指摘の分類とは別の枠組み）。
4. 「要修正」の項目は指摘の箇所と対処案を報告し、是正やAWIへの記録の要否は委譲元が判断する。
   「是正済み」と「根拠付き対応不要」の項目は「判定結果のGitHubへの記録」でGitHubへ記録する。
   全てのレビュー本文とインラインコメントの所在、分類、処置と、インラインコメントの取得対象から外れたPull Request番号をまとめて報告する。

### 判定結果のGitHubへの記録

1. 「是正済み」か「根拠付き対応不要」に分けた指摘に限り、監査担当がその分類と根拠を対象リポジトリへ書き込み、threadを解決済みにする。
   「要修正」のthreadは未解決のまま残し、「指摘なし」のレビュー本文へは書き込みを避ける。
   レビュー本文に未処置の「要修正」が混在する間は、同じ本文の他の判定も通常のPRコメントには投稿せず、個別の分類を委譲元へ報告する。
   判定の根拠は投稿する本文に書き、判定済みの項目は`atk review-audit list`の出力で確認する。
2. この書き込みの運用は、ユーザーの質問を受けて起票・採用したprivate-notesの`2026/09/20260908-090053-001.md`の判断に基づく。
   同WIが保持するユーザーの発言は次のとおりである。

   ```text
   判断結果がどこにも残らないのはいまいちだね。PRのレビュー指摘に対して「コメントしてCloseする」みたいな操作は無いの？
   ```

   そのため、監査ごとの個別の確認は省く。

3. 返信やコメントの文面はいったんファイルへ保存し、投稿の直前にreview-external-writesで点検し、レビュー結果を反映した文面だけを投稿する。
   本文には指摘の識別子、判定の分類、判定の根拠（確かめた現行の成果物の位置か、対応不要と判断した理由）を書く。
   通常コメントではレビュー本文のdatabaseIdに加え、どの指摘かが元の本文内で一意に分かる位置または内容を各判定に付ける。
   threadの返信には対象ファイルと該当行を示す。
4. 未解決のレビューthreadは、返信の成功を確かめてからthreadを解決する。

   ```sh
   gh api graphql -F threadId=<THREAD_ID> -F body=@<BODY_FILE> -f query='mutation($threadId:ID!,$body:String!){addPullRequestReviewThreadReply(input:{pullRequestReviewThreadId:$threadId,body:$body}){comment{url}}}'
   gh api graphql -F threadId=<THREAD_ID> -f reason=<RESOLUTION_REASON> -f query='mutation($threadId:ID!,$reason:PullRequestReviewThreadResolutionReason!){resolveReviewThread(input:{threadId:$threadId,resolutionReason:$reason}){thread{isResolved}}}'
   ```

   `<RESOLUTION_REASON>`は分類に応じて次の値にする。
   読み取り用の型`PullRequestReviewThread`は`resolutionReason`を返さない。
   分類と根拠は返信本文で確認し、解決状態だけで分類しない。

   | 分類 | `<RESOLUTION_REASON>` |
   | --- | --- |
   | 是正済み | `ADDRESSED` |
   | 根拠付き対応不要 | `WONT_FIX` |

   返信かthreadの解決が0以外で終わった指摘は、この節の手順6のとおり記録の完了から除く。

5. threadを伴わないレビュー本文は、Pull Requestへ通常のコメントとして投稿する。

   ```sh
   gh pr comment <PR> --repo <OWNER>/<REPO> --body-file <BODY_FILE>
   ```

   投稿の成否はこの節の手順6で判定する。

6. 記録の完了とするのは、書き込みが終了コード0で成功した指摘、または対象PRの既存の通常コメントで手順3と同じdatabaseId・個別の指摘・分類・根拠の一致を確かめた指摘である。
   このいずれも確認できない指摘は「判定済みの記録」の対象から除く。
   個別の指摘を特定できない旧コメントは照合不能として報告し、対応する可能性のある指摘を再投稿も記録完了もしない。

### 判定済みの記録

1. 全指摘について「判定結果のGitHubへの記録」手順6の完了を確認したレビュー本文と、「指摘なし」のレビュー本文のdatabaseIdを、`atk review-audit mark --repo <OWNER>/<REPO> <ID>...`で記録する（今後の監査で同じ本文を読み直さないため）。
2. 「要修正」のレビュー本文は、関連するAWIが終わるまで判定対象に残す（修正後の監査で「是正済み」としてGitHubへ記録するため）。
   同じ本文に他の判定が混在しても、未処置の「要修正」があれば通常のPRコメントへの投稿とdatabaseIdの記録を保留する。
   再取得した本文について投稿する前に「判定結果のGitHubへの記録」手順6で照合し、同じ指摘の判定を再投稿しない。
   記録するのはレビュー本文のdatabaseIdだけであり、インラインコメントはthreadの解決状態が同じ役割を果たす。
3. 判定の記録の読み書きは必ず`atk review-audit`を通す（保存のパスと形式はこのコマンドの仕様に従う）。
   記録先は対象リポジトリの外の状態ディレクトリであり、成果物を変更しない制約の対象の外にある。
   成果物の変更で再判定が必要な指摘は、新しいレビューが別のdatabaseIdで届くため、既存の記録を消さずに再判定の対象になる。
4. Copilotのレビューの監査を終えたら、同じ実行で本書「手順」の手順3へ進む。

## 出力

取得状態と処置結果を確かめ、監査が完了した場合は次の形式のみを返す。

```text
状態: completed
指摘の分類: <全Pull RequestのCopilot由来のreview本文と、未解決threadを持つPull RequestのCopilot由来のinline commentごとの所在、分類および処置>
要修正の指摘: <要修正と分類した指摘の所在と対処案。無い場合は「なし」>
GitHubへの書き込み: <返信、threadの解決およびコメント投稿の結果と、非0で終了した書き込み。無い場合は「なし」>
記録したreview本文: <`atk review-audit mark`で記録したreview本文のdatabaseId。無い場合は「なし」>
取得対象外のPull Request: <inline commentの取得対象へ入らなかったPull Request番号。無い場合は「なし」>
代替取得で除いた判定済み: <GraphQLで代替取得した場合に、判定済みとして除いたdatabaseIdの一覧と件数。代替取得しなかった場合は「なし」>
Dependabotアラートの判定: <番号、default_branch、確認SHA、manifest/package、解決済みのバージョン・修正済みのバージョン、判定区分、処置。API終了コードと応答number/state、未処置の理由と次回再取得を含む。無い場合は「なし」>
要修正のDependabotアラート: <番号、マニフェスト、パッケージ、修正済みのバージョンと対処案。無い場合は「なし」>
記録したDependabotアラート: <確認SHA付きmarkが成功した番号と確認SHA。却下失敗・未判定は含めない。無い場合は「なし」>
Dependabotアラートの取得状態: <取得できた場合は「取得済み」。機能無効または権限不足で取得できなかった場合はその状態と理由>
```

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。
取得不能の理由には、失敗したコマンド、終了コードと取得できなかった範囲を記す。
