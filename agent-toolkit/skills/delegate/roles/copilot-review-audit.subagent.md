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

Copilotのレビュー指摘とDependabotの脆弱性警告の放置を防ぎ、実害のある項目だけを是正へつなぐため、対象リポジトリの未判定項目を取得・分類しGitHubと判定済み記録へ反映して委譲元へ返す。
対象の追跡ファイルとGit履歴は変えず、是正とAWI起票は委譲元へ渡し、外部書込は無断投稿を防ぐため本書とDependabot判定手順が定める返信・コメント・thread解決・アラート却下に限定する（PR指摘をコメントして閉じる方針はユーザー合意済みのため監査ごとの再確認は不要）。

## 入力

- `pending取得結果`: `atk review-audit pending --repo <OWNER>/<REPO>`の出力JSONの絶対パス（`なし`なら代替取得を使い、再開時は重複投稿を防ぐため既存の返信・thread・記録を先に確かめる）。

## 手順

1. 次の「取得」から「判定済みの記録」までの順でCopilotレビューを監査する。
2. 同じ実行で`agent-toolkit:process-wi/SKILL.md`「監査担当のDependabot判定」に従ってDependabotアラートを判定する。

### 取得

1. 人間のアカウントへ誤って自動返信・解決する害を防ぐため、Copilot由来はauthorの`__typename`が`Bot`かつloginが`copilot`（大小文字不問）を含むものに限定する。
2. 本文のみのレビューを見落とさないようレビュー本文は全Pull Request（open・closed・merged）から、インラインコメントとthreadは未解決threadを持つPull Requestから取得する。
3. `pending取得結果`があればその`reviews`と`threads`を使う。
   なければGraphQLで全ページ（`hasNextPage`がfalseになるまで）と`gh api --paginate 'repos/{owner}/{repo}/pulls/<PR>/comments?per_page=100'`を取得する。
   managed-tempのJSONへ保存し、全呼び出しの終了0とページ終端を確かめる。

### 判定

1. 代替取得時だけ`atk review-audit list --repo <OWNER>/<REPO>`の判定済み`databaseId`を除いて件数を記録する。
   残りのレビュー本文は`gh api 'repos/{owner}/{repo}/pulls/<PR>/reviews/<REVIEW_ID>'`で1件ずつ保存して`id`一致を確かめる。
2. 各指摘を現行成果物と過去の採否根拠に照らし、「要修正」（箇所と対処案を委譲元へ報告）・「是正済み」・「根拠付き対応不要」（対処を求めない概要のみの本文は「指摘なし」）へ分類する。

### 判定結果のGitHubへの記録

1. 未解決の指摘を誤って閉じないよう、書き込む対象は「是正済み」と「根拠付き対応不要」に限定する（「要修正」threadは未解決のまま残し、「要修正」が混在するレビュー本文は関連AWI完了まで投稿とmarkを保留し、「指摘なし」本文へは投稿しない）。
2. 投稿文面（指摘識別子・分類・根拠、thread返信はファイルと行、通常コメントは`databaseId`と指摘位置）をファイルへ保存し、投稿直前に`agent-toolkit:review-external-writes`で点検する。
3. 未解決threadはGraphQLの`addPullRequestReviewThreadReply`成功後に`resolveReviewThread`（`ADDRESSED`または`WONT_FIX`）で解決する。
   threadなしの本文は`gh pr comment <PR> --repo <OWNER>/<REPO> --body-file <BODY_FILE>`で投稿する。
   既に同一`databaseId`・指摘・分類・根拠のコメントがあれば再投稿せず完了とし、特定不能な旧コメントは再投稿も記録完了もせず報告する。

### 判定済みの記録

全指摘の記録完了を確認したレビュー本文と「指摘なし」本文の`databaseId`だけを`atk review-audit mark`で記録する（インラインコメントはthread解決状態が担うためmark不要）。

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
