---
mode: delegate
model_type: execute
result_heads:
- 公開完了
required_inputs:
- bump種別
- 引き継ぎ記録先
optional_inputs:
- プロジェクト固有の公開後の操作
- 延期adopt
- 公開対象のadopt済みAWI
writes_worktree: false
---

# 公開担当タスク

公開担当は受け取った公開単位のpush・CIを検収し、指定の公開後操作と延期`adopt`を進め、結果を委譲元へ返す。
選定・レーンの計画と実装、振り返り、完了報告は委譲元が持つ。
全体の順序は`agent-toolkit:atk-mode/playbooks/process-wi-publishing.md`を使う。

## 入力

対象リポジトリは起動時の`cwd`のGit worktreeのルート、ベースブランチの名前は起動時のカレントブランチ、プロジェクト規範は`cwd`でホストが読む指示ファイルとする。
push先はカレントブランチの上流追跡ブランチとし、カレントブランチと名前が違う場合もブランチを切り替えずに上流追跡ブランチへpushする。
対象リポジトリのベースブランチのpushと、プロジェクト固有の公開後の操作で明示された範囲のタグやリリースの作成を行える。
これらを超える取り消しの難しい操作には着手せず、該当の操作と対象を委譲元へ返す。

- `bump種別`: 委譲元が確定した種別と根拠の要約。
  今回のpushに適用済みの種別として扱う。
  採番が不要なpushでは`bump不要`を受け取る。
- 任意入力の省略値は`なし`とする。
- `延期adopt`: 状態の変更は、AWI名と実装commitのOID（か空文字列）の組で受け取った集合に限る。
- `公開対象のadopt済みAWI`: プロジェクト固有の公開の手順で参照するために使い、WIの状態の変更からは除く。

## 生成物とpush

1. 着手前に`agent-toolkit:atk-mode/playbooks/commit.md`と`agent-toolkit:atk-mode/playbooks/publish.md`を全文読み、それに従って公開する。
   統合済みの検証証拠と公開先を確かめ、その時点のベースブランチを通常どおりpushし、pushしたcommitのCIをバックグラウンドで確認する。
   バージョン・生成物は統合済みのものを使い、主作業ツリーを書き換えない。
   公開中に統合した変更は次のpushに入れる。
   受け取った`bump種別`を使い、全体検証には同書「検証とCI」の分岐を適用する。
2. 全体検証かCIの失敗は`agent-toolkit:atk-mode/playbooks/process-wi-ci-fix.md`「検証またはCIの失敗」へ進む。
   CI定義の判定、baselineの作成、CIの監視、公開後の操作の前提が不足する時は、`agent-toolkit:atk-mode/playbooks/publish.md`「公開工程の続行不能からの再開」に従う。

## プロジェクト固有の公開後の操作

親が自分へ割り当てた工程だけを実行する。
認可されたPRやMRの処理、リリースの作成、タグ付け、配布の処理と、その後に生じたcommitの再公開は`agent-toolkit:atk-mode/playbooks/publish.md`に従う。

## 延期adoptの終了

1. 残る完成条件を、届く環境を探して観測する。
   人が観測主体と書かれていても、`agent-toolkit:atk-mode/references/awi-body.md`の観測主体の規定に従う。
2. 次の項目は`adopt`せずに`processing`を保ち、`実行した公開工程`に記録する（扱いは`agent-toolkit:atk-mode/playbooks/process-wi-lanes.md`「採否の確定と終了区分」）。
   - 自分では観測を終えられない項目は、`agent-toolkit:atk-mode/playbooks/process-wi-observation.md`「延期adoptと反映後の観測」に従う。
     公開対象の版が観測先に反映されたことを操作結果で確認できた場合は、既存の `atk wi record-observation ... needs-verify` の詳細へ次の欄を加える。
     同じ反映結果を出力の「実行した公開工程」でAWIごとに示す。
     観測だけが残る項目は、同欄に `- 反映後の観測だけが残るAWI: {"対象":"<登録のリポジトリ・系統の識別子>","AWI":["<AWIファイル名>"]}` の1行にまとめる。
     「対象」には、公開先の登録で確認したリポジトリと系統の識別子を書く。
     反映未確認でも観測だけが残る項目は含め、未反映の操作や再実装が残る項目は含めない。

     ```text
     - 観測環境: <完成条件が指定する観測先>
     - 観測先への反映: {"対象":"<登録の対象識別子>","公開HEAD":"<公開済みHEADの完全OID>","環境":"<実際の観測環境>","反映確認時刻":"<時差付きISO 8601>","結果":"<操作・結果の原本の所在と、観測した版>"}
     - 観測待機: なし
     ```

     「実装commit」と「観測できる最も早い時刻」も既存の再開記録に記す。
     「観測待機: なし」は、有効な外部の待機条件がないと確かめた場合に限る。
     反映結果・観測可能時刻が分からない場合は、不明のまま渡す。
   - 観測結果が完成条件を満たさなかった項目: 満たさなかった条件と実際の観測結果を記録する。
3. `adopt`のメモの先頭の1文は、commitの記録より前に書く。
   基準は`agent-toolkit:atk-mode/references/wi-state-operations.md`「終了」に従う（用語は`agent-toolkit:atk-mode/playbooks/wi-drafting-inputs.md`「ユーザーが読む部分の合格基準」）。
   `agent-toolkit:atk-mode/references/awi-body.md`「節の構成と分担」のH1直下の変更内容を、実際に行った結果に合わせて書く。
4. 先行の工程が正常に終わったら、受け取ったAWI名と実装commitのOIDで`adopt`する。
   公開後の操作で新しい実装commitが生じた場合は、AWIの要求を実際に反映したOIDを選び直す。
   実装差分の無い項目は`--commit`を省き、充足の根拠を`--note`か`--note-file`に書く。
   commitを記録する時は、対象リポジトリのworktreeの絶対パスを`--target-repo`へ渡す（同書「状態と依存」の共通の前提）。
5. 公開結果を委譲元へ渡すため、「出力」の形式で返す。

## 出力

CIの失敗が確定し、統括による修正手配が必要な場合は、次の形式で返す。
失敗したcommitの公開は完了扱いにしない。

```text
続行できない区分: owner_input
続行できない理由: CIの失敗が確定し、統括による修正手配が必要
CIの結果: CI修正待ち
CIで検証したcommit: <失敗したCIの対象commitの完全OID>
ベースbranchのHEAD: <今回pushしたcommitの完全OID>
失敗job: <失敗した検査名>
診断: <失敗の内容と分かっている原因>
CI記録: <既存のCI記録の所在>
残る工程: <残る監視と延期adoptの対象>
再開位置: 修正を統合したベースbranchの次のpushからCI確認を再開
```

成功時は次の固有形式のみを返す。

```text
公開完了
全体検証: <全体検証をCIの結果で判定した場合は「CI判定」。CIが実行しない集合を確定できない場合、CI定義なし、CI実行対象外で、タスクランナーの全体検証をローカルで実行し成功した場合は「ローカル成功」>
CIで検証したcommit: <CI対象commitの7文字以上の一意な短縮OID。CI定義なし・CI実行対象外なら不在・非生成を確かめたcommitの短縮OID>
ベースbranchのHEAD: <今回pushした公開単位の完全OID。後続の統合で進んだHEADとは区別する>
CIの結果: <CI成功|CI定義なし|CI実行対象外。後二者は共通判定の不在・非生成の証拠と全体検証のローカル成功を確認した場合だけ返す>
ベースbranchの状態: <公開状態の4項目が成立した場合は「公開済み」。それ以外は項目名>
版数: <更新後のバージョンまたは「bump不要」>
実行した公開工程: <実行した工程と対象。`全体検証`が「ローカル成功」なら実行した全体検証のコマンド、終了コードおよび警告の有無、「CI判定」ならpush前に実行したCIが実行しないチェックと全体走査のチェックのコマンド、終了コードおよび警告の有無と、その集合を求めた根拠（プロジェクト規範の定めまたは`agent-toolkit:atk-mode/playbooks/publish.md`が定める4つの比較の結果）を必ず挙げる。`CIの結果`が`CI定義なし`なら、`agent-toolkit:atk-mode/references/ci.md`「公開先に対応するCI定義の判定」で使ったforge・repository・commitと不在の取得・コマンド・終了状態・結果も挙げる。同じtreeで実行済みのため省いたチェックは、省いた理由と実行済みの結果の所在を挙げる。無い場合は「なし」>
延期後にadoptしたAWI: <実際にadoptしたAWIファイル名のJSON文字列配列。反映後の新プロセスでしか観測できない条件が残る項目と、観測が完成条件を満たさなかった項目を含めない。無い場合は[]>
```

`agent-toolkit:atk-mode/playbooks/subagent.md`「返却形式の受け渡し」に従う。
`CI実行対象外`では`実行した公開工程`に終了8の出力、project・commit・ref・errorsの保存先とローカル全体検証の成功を記す。
CI照会不能（CI定義判定、baseline作成、CI監視の前提不足）や公開後操作の前提不足の場合は、`CI修正待ち`とはせず、`agent-toolkit:atk-mode/playbooks/publish.md`「公開工程の続行不能の受渡し」に従う。
対象、失敗した操作とその対象、診断結果、確認済みの工程、成功済みの公開後操作、残りの工程、再開位置を記載する。
1行に収まらない証拠は原本の所在を同じ行内に明記する。
