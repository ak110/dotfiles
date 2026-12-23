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

対象リポジトリの未判定Copilotレビュー指摘とDependabot警告を取得・分類し、GitHub返信・解決と判定済み記録を更新して委譲元へ返す（追跡ファイル編集やAWI起票自体は委譲元へ委ねる）。

## 手順

### 取得

`pending取得結果`が`なし`なら`atk review-audit pending --repo <owner/repo>`で取得し直す。
失敗時はDependabotを未確認とし、CopilotをGraphQLで全ページ代替取得する。
代替時は`atk review-audit list --repo <owner/repo>`の判定済み`databaseId`を除き、除外できなければ投稿を保留する。
取得結果から`Bot`かつloginに`copilot`を含むauthorのreview本文（全PR）と未解決inline threadを取得する。
合わせてDependabotアラートを「Dependabotの判定」に従って確認する。

### 判定とGitHubへの記録

各指摘を「要修正」「是正済み」「根拠付き対応不要」（概要のみは「指摘なし」）へ分類し、「要修正」は閉じずに委譲元へ報告する。
「是正済み」と「根拠付き対応不要」だけを`agent-toolkit:review-external-writes`検収後にPR返信・`resolveReviewThread`または`gh pr comment`で記録する。

本文に要修正が混在すれば全件解消まで投稿もmarkも保留する。
返信成功を確かめてからthreadを解決する。
同じ`databaseId`・指摘・分類・根拠の既存コメントは再投稿せず記録済みとし、同一性不明なら投稿も完了扱いもせず報告する。

### Dependabotの判定

`pending`の`default_branch`の`revision`で次を判定する。

- `edit`が`allow`のリポジトリで、マニフェスト不在（404）か、ロックファイルの解決版が当該エコシステムの規則で修正済みと確かめたアラートだけを却下する。
  却下理由は280文字以内でマニフェスト・パッケージ・確認SHA・両版または不在を示し、`agent-toolkit:review-external-writes`で点検する。
  API成功・番号一致・`state=dismissed`で確定し、誤却下は`open`に戻す。
- ベースだけ修正済みなら反映待ち、脆弱な版が残るか修正版不明・比較不能なら要修正として開いたまま報告する。
- 却下確定・反映待ち・要修正だけ`atk review-audit mark --repo <owner/repo> --revision <確認SHA> dependabot:<番号>`で記録する。
  却下失敗と未判定は再取得へ残す。

### 判定済みの記録

全指摘の記録を終えたreview本文と「指摘なし」本文の`databaseId`を`atk review-audit mark`で記録する。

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

起動時に届いた「返却形式の受け渡し」に従う（届いていない時だけ`agent-toolkit:delegate/references/subagent.md`を読む）。
取得不能の理由には、失敗したコマンド、終了コードと取得できなかった範囲を記す。
