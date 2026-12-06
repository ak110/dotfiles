# 再発の記録の手順

同じ害の再発を公開履歴から数え、効果の無かった対策を振り返りで見直せるようにする。

## 再発の記録

dotfilesの不具合を原因分析した担当は、`agent-basics:bugfix/references/recurrence.md`「前回の対策を調べる」で再発を判定して分類する。
再発の場合は、振り返りの担当が原因の違いを問わず同じ害を数え、効果の無かった対策を見直せるように、次の記録を残す。

### 公開履歴で再発を数える

- 是正のcommit本文に`再発: <分類（範囲不足・未適用・効果不足）> <元の対策のcommitの短縮OID> <事象と是正の内容>`の行を書く。
  元の対策のcommitは、働きを表す語で`git log -i -E --grep=<語>`を検索して特定する。
  削除前の障害事例集に記録済みの再発は、後から是正する時もcommit本文へ書き直さない（新たに起きた再発だけを書く）。
  公開する履歴のため、作業項目のファイル名などの個人記録の識別子は書かない（`agent-basics:writing-standards/references/writing.md`の個人記録の規定）。

### ユーザーの決定を次の変更から参照する

- ユーザーから反復の指摘（「何度も」「散々」「前にも」など）を受けた決定は、是正と同じ変更で`docs/development/concepts.md`の該当節へ決定の要旨（何を守るか、何をしてはならないか）を1行で加える。
  要旨が既にあれば、是正の内容に合わせて更新する。
  次の変更で `.claude/skills/edit-dotfiles-norms/SKILL.md`「既存の方針との照合」を行う担当が、索引から決定を読み衝突を判定する。

### 元の対策と今回の是正を対応付ける

- 是正するAWIと元の対策のAWIの対応はWIの側に保つ。
  元の対策が採用済みAWIにあれば、次の操作で効果確認を`insufficient`にし、是正するAWIと対応付ける。

  ```sh
  atk wi effect-check <元のAWI> --worktree <対象worktree> --file <元の対策で変更したファイル> --verdict insufficient --checked-on <判定日> --review-record <判定の記録位置> --corrective-awi <是正するAWI>
  ```
