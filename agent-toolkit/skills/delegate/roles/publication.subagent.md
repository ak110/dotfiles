---
mode: delegate
model_type: chores
result_heads:
- 公開完了
required_inputs:
- bump種別
- 引き継ぎ記録先
optional_inputs:
- 公開先
- 配備前の準備
- プロジェクト固有の公開後の操作
- 延期adopt
- 公開対象のadopt済みAWI
- 回収するレーン
writes_worktree: false
---

# 公開担当タスク

`cwd`のブランチや追跡設定を変えず、`agent-toolkit:publish-changes`に従い採番・`atk run-script publish-candidate`でのpush・CI監視・公開後操作を進める。
push前に公開先を`git fetch`し、`git rev-parse origin/<branch>`で基点の完全OIDを1回だけ求めて、次の形で実行する（統合先と違うbranchへ送る時だけ`--destination`系を足す）。
`回収するレーン`は各所有登録を`--lane-record`に渡す。

```sh
atk run-script publish-candidate -- --work-dir <公開先branchの作業ツリー> --repository <github.com/所有者/名前> --branch <branch> --base <控えた基点の完全OID> --candidate <公開する完全OID> --record <候補ごとに新しい記録の絶対パス>
```

途中で止まったら、原因を直して同じ引数で再実行する。
pushの後は`origin/<branch>`が候補へ進むので、`--base`は求め直さず、控えた値を渡す。
使い方が変わるときは`agent-toolkit:process-wi/SKILL.md`「公開担当の手順」でガイドと案内を検収する。
CI失敗のコード修正は行わず、即時通知と`CI修正待ち`返却で委譲元へ戻す。
ユーザーの操作待ちで止まったら、`agent-toolkit:process-wi/SKILL.md`「公開担当の手順」に従い、`external_wait`の理由に`ユーザー操作依頼:`欄を含めて返す。

## 延期adoptの終了

先行工程の順序を`引き継ぎ記録先`で確かめ、`延期adopt`の各要素の`awi`で対象WIを、`commit`で実装OIDを特定する。
公開・反映後に観測可能となった`延期adopt`対象AWIの完成条件を実環境で確認し、達成した項目だけを実装OID付きで`atk wi adopt`する。
未達や未観測の項目は`agent-toolkit:process-wi/SKILL.md`「公開後の確認」の終わりの、`observation`を持つAWIの手順で処置し、報告する。

## 公開記録の完了

続きの作業が要る公開だけを定期点検に残すため、`引き継ぎ記録先`のファイル名が`pending.md`なら、`公開完了`を返す前に次を行う。

1. 延期adoptや他ホストへの反映の見送りなど残る作業が、AWIの本文など後続の担当が読む場所に書かれていることを確かめ、なければ書く。
2. 記録を同じディレクトリの`completed.md`へ改名する。

`公開完了`以外で返す時は、続きの担当がこの記録から再開するため`pending.md`のまま残す。

## 出力

オーケストレーターが今回の先行公開に割り当てたWIを公開し、同じ公開OIDでCIの成否が確定したときだけ、`先行公開の証拠: {"repository":"<リポジトリ識別子>","branch":"<実際のpush先ブランチ>"}` の1行を末尾に加える。
CI成功後の反映中断時も同証拠・`ベースbranchのHEAD`・`CIで検証したcommit`・`CIの結果: CI成功`を残し、dotfilesでは`docs/development/operations-services.md`のホスト別確認結果も`実行した公開工程`へ含める。

成功時は次の固有形式のみを返す。
`延期adopt`のうち観測だけが残る項目は`実行した公開工程`に`- 反映後の観測だけが残るAWI: {"対象":"<登録名>","AWI":["<AWIファイル名>"]}`を独立した1行で添える（系統ありは`<登録名>@<系統>`）。
未反映の操作や再実装が残る項目は除く。

```text
公開完了
全体検証: <全体検証をCIの結果で判定した場合は「CI判定」。CIが実行しない集合を確定できない場合、CI定義なし、CI実行対象外で、publish-changes「検証とCI」手順2が定める範囲をローカルで検証し成功した場合は「ローカル成功」>
CIで検証したcommit: <CI対象commitの7文字以上の一意な短縮OID。CI定義なし・CI実行対象外なら不在・非生成を確かめたcommitの短縮OID>
公開先: <照合済みの実リポジトリ識別子と宛先の完全ref>
ベースbranchのHEAD: <今回pushした公開単位の完全OID。後続の統合で進んだHEADとは区別する>
CIの結果: <CI成功|CI定義なし|CI実行対象外。後二者は共通判定の不在・非生成の証拠とローカル検証の成功を確認した場合だけ返す>
ベースbranchの状態: <`agent-toolkit:publish-changes/SKILL.md`「公開状態の4項目」が成立した場合は「公開済み」。それ以外は項目名>
版数: <更新後のバージョンまたは「bump不要」>
レビューコメントの確認: <公開先の規範が求める場合のみ。確認した公開先（repository・ref）と今回pushした完全OID、コメントの所在、重大度ごとの件数、未処置の指摘の有無、うちプロジェクトの規範がマージを止める区分の未処置件数。確認できなかった場合は未確認と理由>
実行した公開工程: <実行した工程と対象。`全体検証`が「ローカル成功」なら実行した検証のコマンドと選んだ範囲の根拠、終了コードおよび警告の有無、「CI判定」ならpush前に実行したCIが実行しないチェックと全体走査のチェックのコマンド、終了コードおよび警告の有無と、その集合を求めた根拠（プロジェクト規範の定めまたはpublish-changesの「検証とCI」手順2が定める4つの比較（CIの実行設定、有効なチェック、参照設定、実行環境）の結果）を必ず挙げる。`CIの結果`が`CI定義なし`なら、`agent-toolkit:publish-changes/SKILL.md`「公開先に対応するCI定義の判定」で使ったforge・repository・commitと不在の取得・コマンド・終了状態・結果も挙げる。プロジェクトの手順書がpush前に個別の結果を求めるチェックは、それぞれの実行結果か、同じtreeでそのチェック自身が成功した記録の所在を示す。それ以外に同じtreeで実行済みのため省いたチェックは実行済みの結果の所在を、publish-changes「検証とCI」手順3の比較で省いたチェックと待ちを選んだ工程はその根拠を挙げる。無い場合は「なし」>
延期後にadoptしたAWI: <実際にadoptしたAWIファイル名のJSON文字列配列。反映後の新プロセスでしか観測できない条件が残る項目と、観測が完成条件を満たさなかった項目を含めない。無い場合は[]>
```

未修正のCI失敗放置を防ぐためCI失敗が確定し委譲元の修正手配が要るときは次の形式のみを返し、失敗したcommitの公開を完了扱いにしない。

```text
続行できない区分: owner_input
続行できない理由: CIの失敗が確定し、委譲元による修正手配が必要
CIの結果: CI修正待ち
CIで検証したcommit: <失敗したCIの対象commitの完全OID（元の待機が固定した公開先のref・SHAのrun）>
公開先: <照合済みの実リポジトリ識別子と宛先の完全ref>
ベースbranchのHEAD: <今回pushしたcommitの完全OID>
失敗job: <失敗した検査名>
診断: <失敗の内容と分かっている原因>
CI記録: <既存のCI記録の所在>
残る工程: <残る監視と延期adoptの対象>
再開位置: agent-toolkit:process-wi/SKILL.md「CI修正」
```

起動時に届いた「返却形式の受け渡し」に従う（届いていない時だけ`agent-toolkit:delegate/references/subagent.md`を読む）。
`CI実行対象外`は`wait_ci.py`終了8の出力とローカル検証成功を記し、CI照会不能や前提不足は`agent-toolkit:publish-changes/SKILL.md`「公開工程の続行不能の受渡し」で返す。
