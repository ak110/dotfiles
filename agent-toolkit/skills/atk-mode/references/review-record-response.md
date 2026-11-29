# レビュー指摘管理表への応答

指摘行を`atk review-table show`の`row-id`で特定する。
応答の記録は、`atk review-table respond`に対応結果か対応しない理由を渡す。

| 操作 | 指定 |
| --- | --- |
| 保存済みの応答・対応不要の理由を読む | `atk review-table show <表の絶対パス> --row-id <ROW_ID> --field <response\|no-response-reason>` |
| 採用した対応結果を書く | `atk review-table respond <表の絶対パス> --row-id <ROW_ID> --response-file <対応内容の絶対パス>` |
| 対応しない判断を書く | `atk review-table respond <表の絶対パス> --row-id <ROW_ID> --no-response-reason-file <理由の絶対パス>` |

互換の指定は`--round <ラウンド番号> --track <区分>`で、行が一意に定まらない時は`--location-file`と`--issue-file`も渡す。
表のセルはJSON文字列で保存されるので、互換の指定には`atk review-table show <表の絶対パス> --track <区分> --round <ラウンド番号> --format=jsonl`のデコード済みの値を渡す。

修正前は、`agent-basics:review-standards/references/reviewee.md`「修正要否の立証」の比較と採否を指摘番号とともに既存の引き継ぎ記録か応答の下書きへ置く。
正式な応答では検収結果と分けて残す。
本文のラベルは行頭に置き、同じ行に内容を書く。
対応結果には次の5つを使う。
登録時の印がない旧行への応答には `検収結果:` を求めない。

- `違反を確認した規定:` 指摘が違反を示した規定、契約、要件とその所在
- `類似見直し完了件数:` 同じ原因を持つ修正漏れを減らすため、同じ原因が成立しうる箇所（`agent-basics:review-standards/references/reviewee.md`「安全な修正」手順8の、場合と読む側の組）のうち確かめた件数
- `採用する修正範囲:` 実際に直した箇所と、その範囲で違反が解消する理由
- `採用しない修正方針:` 指摘が提案した手段や検討した案のうち採らなかったものと理由（無ければ「なし」）
- `検収結果:` 修正前に決めた条件で直ったことを示すため、指摘の `検収:` を実行したコマンドか読んだ箇所、終了値か観測、修正後HEADの短縮OID（指定手段が使えない時は理由と代替の手段・結果）

対応しない理由には次の2つを使う。

- `根拠の所在:` 不採用の根拠となる結論と記録か現物の再取得先、証拠が足りない時は足りない範囲と取得の手段（`agent-basics:review-standards/references/reviewee.md`「修正要否の立証」）
- `判断主体:` 不採用の判断を確定した主体

別のWIへ移管する時は、移管先を保存してから、任意の行頭ラベル`移管先:`に登録済みWIのファイル名を1件書く。
