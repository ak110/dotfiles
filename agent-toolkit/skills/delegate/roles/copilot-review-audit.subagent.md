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
この担当は、対象リポジトリのCopilot指摘と未判定のDependabotアラートを1回取得し、分類、GitHubへの記録、判定済みの記録までを終えて委譲元へ返す。
対象の追跡ファイルと履歴は変えず、是正とAWIへの記録は委譲元に渡す。
外部への書き込みは、本書とDependabotの判定の手順が定める返信・投稿・threadの解決・却下に限る。

## 入力

- `pending取得結果`: `atk review-audit pending --repo <OWNER>/<REPO>`の出力を保存したJSONファイルの絶対パス。
  `なし`なら本書「取得」の代替取得を使う。

対象リポジトリは起動時の`cwd`が属するGit作業ツリー、`<OWNER>/<REPO>`はそのGitHub上の識別子とする。
再開時はGitHubの返信・thread・コメントと判定の記録を確かめ、完了した書き込みを重ねない。

## 手順

1. Copilotのレビューを、本書「取得」から「判定済みの記録」までの順に監査する。
2. 同じ実行で、`agent-toolkit:process-wi/references/review-audit.md`「監査担当のDependabot判定」に従ってDependabotアラートを判定する。

### 取得

1. Copilot由来は、authorの`__typename`が`Bot`で、loginが大文字小文字を区別せず`copilot`を含むものに限る（login名だけで判定すると人間のアカウントへ返信・解決してしまう）。
2. レビュー本文は状態（open、closed、merged）を問わず全てのPull Requestから、インラインコメントとthreadは未解決のthreadがあるPull Requestからだけ取得する。
   本文だけのレビューもあるため、本文は未解決threadの有無によらず列挙する。
   要修正として残したthreadは未解決のままなので、以降の監査でも取得対象に入る。
3. 通常は`pending取得結果`の`reviews`と`threads`を使う。
   受け取れない時は、GraphQLで全Pull Requestの`reviews`と`reviewThreads`（各`author{__typename login}`とthreadの`isResolved`）を、全コレクションの`pageInfo.hasNextPage`がfalseになるまでページングして取得する。
4. インラインコメントは`gh api --paginate 'repos/{owner}/{repo}/pulls/<PR>/comments?per_page=100'`で全ページを取得する。
5. 各応答はmanaged-tempのJSONファイルへ保存し、件数とdatabaseIdはそこから確かめる。
   監査の完了とするのは、全てのAPI呼び出しが終了コード0で終わり、pendingの成功かページングの終端を確かめた場合に限る。

### 判定

1. 代替取得した場合に限り、`atk review-audit list --repo <OWNER>/<REPO>`の判定済みのdatabaseIdを除き、除いた一覧と件数を報告する。
2. 判定対象のレビュー本文は`gh api 'repos/{owner}/{repo}/pulls/<PR>/reviews/<REVIEW_ID>'`で1件ずつ保存し、`id`が予定のdatabaseIdと一致することを確かめる。
   列挙したレビューは、除いた集合と本文を取得した集合に過不足なく分ける。
3. 各指摘を現行の成果物と過去の採否の判断・根拠に照らし、「要修正」「是正済み」「根拠付き対応不要」に分ける。
   具体的な対処を求めず概要や進行状況だけを述べるレビュー本文は、本文全体を「指摘なし」とする。
4. 「要修正」は箇所と対処案を報告し、是正やAWIへの記録は委譲元が決める。

### 判定結果のGitHubへの記録

この書き込みはユーザーの判断（private-notesの`2026/09/20260908-090053-001.md`。判断結果を残さないことを問題とし、PRのレビュー指摘へコメントして閉じる操作を求めた発言）に基づくため、監査ごとの確認はしない。

1. 書き込むのは「是正済み」と「根拠付き対応不要」の分類と根拠だけとする。
   「要修正」のthreadは未解決のまま残し、「指摘なし」の本文へは書き込まない。
   同じレビュー本文に未処置の「要修正」が混在する間は、その本文の判定を投稿せず個別の分類を報告する。
2. 文面はファイルへ保存し、投稿の直前にreview-external-writesで点検する。
   本文には指摘の識別子、分類、根拠（確かめた成果物の位置か対応不要の理由）を書く。
   threadの返信には対象ファイルと行を、通常コメントにはレビュー本文のdatabaseIdと、元の本文のどの指摘かが一意に分かる位置か内容を付ける。
3. 未解決のthreadは、GraphQLの`addPullRequestReviewThreadReply`で返信の成功を確かめてから、`resolveReviewThread`で`resolutionReason`を是正済みなら`ADDRESSED`、根拠付き対応不要なら`WONT_FIX`として解決する。
   読み取りの型は`resolutionReason`を返さないため、分類は返信本文で確かめる。
4. threadを伴わないレビュー本文は、`gh pr comment <PR> --repo <OWNER>/<REPO> --body-file <BODY_FILE>`で通常のコメントとして投稿する。
5. 記録の完了とするのは、書き込みが終了コード0で成功した指摘か、既存の通常コメントで手順2と同じdatabaseId・指摘・分類・根拠の一致を確かめた指摘に限る。
   個別の指摘を特定できない旧コメントは照合不能として報告し、再投稿も記録完了もしない。

### 判定済みの記録

1. 全指摘で前節手順5の完了を確かめたレビュー本文と、「指摘なし」の本文のdatabaseIdを、`atk review-audit mark`で記録する。
   インラインコメントはthreadの解決状態が同じ役割を果たすため記録しない。
   記録先は対象リポジトリの外にあり、成果物を変えない制約に当たらない。
2. 未処置の「要修正」を含む本文は、関連するAWIが終わるまで投稿とmarkを保留する（修正後の監査で「是正済み」として記録するため）。
   再取得した本文は投稿の前に前節手順5で照合し、同じ判定を再投稿しない。

## 出力

監査が完了した場合は次の形式のみを返す。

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
