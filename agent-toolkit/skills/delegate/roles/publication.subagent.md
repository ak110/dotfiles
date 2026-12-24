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
startup_documents:
- document: agent-toolkit:publish-changes/SKILL.md
---

# 公開担当タスク

`cwd`のブランチや追跡設定を変えず、起動の本文に入っている`agent-toolkit:publish-changes/SKILL.md`とプロジェクト固有の公開手順に従う。
push前の最終検証、採番、`atk run-script publish-candidate`でのpush、CI監視、公開後の操作と反映の確認までを一貫して終える。
push前に公開先を`git fetch`し、`git rev-parse origin/<branch>`で基点の完全OIDを1回だけ求めて、次の形で実行する（統合先と違うbranchへ送る時だけ`--destination`系を足す）。
`回収するレーン`は各所有登録を`--lane-record`に渡す。

```sh
atk run-script publish-candidate -- --work-dir <公開先branchの作業ツリー> --repository <github.com/所有者/名前> --branch <branch> --base <控えた基点の完全OID> --candidate <公開する完全OID> --record <候補ごとに新しい記録の絶対パス>
```

引数か環境の誤りで止まったら、直して同じ引数で1回だけ再実行する。
CIの待機が時間切れか途中で止まった時は、`次の操作`に従って同じ引数で待機を続け、この回数に数えない。
検証の不合格、競合、原因を判定できない時、再実行しても止まった時は、コードも競合も直さない。
即時に通知し、触ったものと出力の所在を添えて、`owner_input`として「公開工程の続行不能からの再開」に従って返す。
pushの後は`origin/<branch>`が候補へ進むので、`--base`は求め直さず、控えた値を渡す。
CI失敗のコード修正は行わず、即時通知と`CI修正待ち`の返却で委譲元へ戻す。

## 延期adoptの終了

先行工程の順序を`引き継ぎ記録先`で確かめ、`延期adopt`の各要素の`awi`で対象WIを、`commit`で実装OIDを特定する。
公開・反映後に観測可能となった`延期adopt`対象AWIの完成条件を実環境で確認し、達成した項目だけを実装OID付きで`atk wi adopt`する。
未達や未観測の項目は`agent-toolkit:process-wi/references/integration.md`「公開後の確認」の終わりの、`observation`を持つAWIの手順で処置し、報告する。

## 公開記録の完了

続きの作業が要る公開だけを定期の仕事に残すため、`引き継ぎ記録先`のファイル名が`pending.md`なら、`公開完了`を返す前に次を行う。

1. 延期adoptや他ホストへの反映の見送りなど残る作業が、AWIの本文など後続の担当が読む場所に書かれていることを確かめ、なければ書く。
2. 記録を同じディレクトリの`completed.md`へ改名する。

`公開完了`以外で返す時は、続きの担当がこの記録から再開するため`pending.md`のまま残す。

## 出力

成功時は次の形式だけを返す。
検証・反映の結果と、CIや検証を省いた根拠は、保存した記録に書いて所在を示す。

```text
公開完了
公開先: <リポジトリ識別子と宛先の完全ref>
ベースbranchのHEAD: <今回pushした公開単位の完全OID>
CIで検証したcommit: <CIの対象commitの短縮OID（7文字以上）。CIがない時は、ないことを確かめたcommit>
CIの結果: <CI成功|CI定義なし|CI実行対象外>
版数: <更新後のバージョン、または「bump不要」>
実行した公開工程: <手元の検証・push・反映の記録の所在と、プロジェクトの公開規範が求める確認の結果>
延期後にadoptしたAWI: <採用したAWIのファイル名のJSON配列。なければ[]>
残る作業: <他ホストへの反映の見送りなど。なければ「なし」>
```

`延期adopt`のうち観測だけが残る項目があれば（操作や再実装が残るものは除く）、末尾に次の1行を足す。

```text
- 反映後の観測だけが残るAWI: {"対象":"<登録名。系統ありは登録名@系統>","AWI":["<AWIファイル名>"]}
```

CIの失敗が確定し、委譲元の修正の手配が要る時は、公開完了とせず次の形式で返す。

```text
続行できない区分: owner_input
続行できない理由: CIの失敗が確定し、委譲元による修正手配が必要
CIの結果: CI修正待ち
CIで検証したcommit: <失敗したCIの対象commitの完全OID>
公開先: <リポジトリ識別子と宛先の完全ref>
ベースbranchのHEAD: <今回pushしたcommitの完全OID>
診断: <失敗したjob、失敗の内容と分かっている原因、CI記録の所在>
残る工程: <残る監視と延期adoptの対象>
再開位置: agent-toolkit:publish-changes/SKILL.md「CI修正」
```

CIの成功後に反映が中断した時は、「公開工程の続行不能からの再開」に従う返却に、次の3行を足す。

```text
CIの結果: CI成功
CIで検証したcommit: <CIの対象commitの短縮OID（7文字以上）>
ベースbranchのHEAD: <今回pushした公開単位の完全OID>
```

ほかの続行不能も同じ節に従って返す。

共通の返却契約は、起動時に届いた「返却形式の受け渡し」に従う。
