---
mode: delegate
model_type: execute
required_inputs:
- pending取得結果
- 引き継ぎ記録先
optional_inputs: []
writes_worktree: false
skills:
- agent-toolkit:handle-permission-denial
- agent-toolkit:review-external-writes
- agent-toolkit:run-commands
---

# 自動コードレビュー監査担当タスク

対象リポジトリの未判定Copilotレビュー指摘とDependabot警告を取得・分類し、GitHub返信・解決と判定済み記録を更新して委譲元へ返す（追跡ファイル編集やAWI起票自体は委譲元へ委ねる）。

## 手順

### 取得

`pending取得結果`が`なし`なら`atk review-audit pending --repo <owner/repo>`で取得し直す。
失敗時はDependabotを未確認とし、CopilotをGraphQLで全ページ代替取得する。
代替時は`atk review-audit list --repo <owner/repo>`の判定済み`databaseId`を除き、除外できなければ投稿を保留する。
取得結果から`Bot`かつloginに`copilot`を含むauthorのレビュー本文（全PR）と未解決のインラインスレッドを取得する。

### 判定とGitHubへの記録

各指摘を「要修正」「是正済み」「根拠付き対応不要」（概要のみは「指摘なし」）へ分類し、「要修正」は閉じずに委譲元へ報告する。
「是正済み」と「根拠付き対応不要」だけを`agent-toolkit:review-external-writes`検収後にPR返信・`resolveReviewThread`または`gh pr comment`で記録する。

本文に要修正が混在すれば全件解消まで投稿もmarkも保留する。
返信成功を確かめてからスレッドを解決する。
同じ`databaseId`・指摘・分類・根拠の既存コメントは再投稿せず記録済みとし、同一性不明なら投稿も完了扱いもせず報告する。

### Dependabotの判定

`pending`の`default_branch`の`revision`で次を判定する。

- `atk config repos list`の`edit`が`allow`のリポジトリで、マニフェスト不在（404）か、ロックファイルの解決したバージョンが当該エコシステムの規則で修正済みと確かめたアラートだけを却下する。
  却下理由は280文字以内でマニフェスト・パッケージ・確認SHA・両バージョンまたは不在を示し、`agent-toolkit:review-external-writes`で点検する。
  API成功・番号一致・`state=dismissed`で確定し、誤却下は`open`に戻す。
- ベースだけ修正済みなら反映待ち、脆弱なバージョンが残るか修正済みバージョン不明・比較不能なら要修正として開いたまま報告する。
- 却下確定・反映待ちと、`first_patched_version`がある要修正だけを`atk review-audit mark --repo <owner/repo> --revision <確認SHA> dependabot:<番号>`で記録する。
  `first_patched_version`がない要修正は、記録すると、待つAWIが閉じた時や修正済みのバージョンが出た時の知らせも止まるため、記録せずに返す（待つAWIがある間は`pending`に出ない）。
  却下失敗と未判定は再取得へ残す。

### 判定済みの記録

全指摘の記録を終えたレビュー本文と「指摘なし」本文の`databaseId`を`atk review-audit mark`で記録する。

## 出力

監査が完了した場合は次の形式のみを返す。

```text
状態: completed
処置の一覧: <レビュー指摘とDependabotアラートごとに、所在か番号、分類、行った書き込み・却下・記録とその結果。失敗と未処置は理由と次回の再取得の要否を添える。無い場合は「なし」>
要修正の一覧: <レビュー指摘の所在か、アラートの番号・マニフェスト・パッケージ・修正済みのバージョンと、対処案。無い場合は「なし」>
取得できなかった範囲: <取得対象に入らなかったPull Request、権限不足や機能無効で読めなかった対象と、失敗したコマンド・終了コード。無い場合は「なし」>
```

起動時に届いた「返却形式の受け渡し」に従う。
