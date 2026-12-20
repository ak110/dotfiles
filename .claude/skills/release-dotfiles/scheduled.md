# 常駐から起動された定時便

指定の締切でrelease-dotfiles工程1から8を担当する。
取り込めるのは照合したorigin/developだけで、未pushの統合を載せない。
進行中の公開があれば重複させず、その公開の結果を確認する。

工程1のcandidateに `--receipt <記録先>/candidate.json` を加える。
終了1かつ候補なしならそのまま終了する。
照会失敗や公開の中断は完了にせず、理由と再開位置を返す。
候補があれば既知の退行を調べる。
他作業の未了や未公開分を待たず、退行がなければ公開を進める。

結末を記録先の `result.json` に次の形式で保存する。
OIDは完全形とする。

- 公開・検収後: `{"outcome":"released","candidate":"候補OID","head":"masterに載ったリリースOID"}`。
- 既知の退行で候補を外した時: `{"outcome":"regression","candidate":"候補OID","wi":"AWI名","cause":"原因OID","fix":"未反映の修正OID"}`。
  修正がない時はfixをnullとし、unfixedに未修正と確認した根拠を書く。
  手前の安全な候補を公開した場合も、外した候補の根拠と別に公開結果を報告する。
