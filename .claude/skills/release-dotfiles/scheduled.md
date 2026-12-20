# 常駐から起動された定時便

指定の締切でrelease-dotfiles工程1から8を担当する。
取り込めるのは照合したorigin/developだけで、未pushの統合を載せない。
進行中の公開があれば重複させず、その公開の結果を確認する。

前回の記録先が渡されたときは、そこのprogress.jsonと引き継ぎを読み、済んだ工程の再実行を避ける。
再開時も必ず公開操作の前に、工程1のcandidateに `--receipt <今回の記録先>/candidate.json` を加えて実行する。
試行が交代したら公開せず終了し、担当が未確定なら1分後に同じ引数で再確認する。
工程1が済んでいれば再取得せず前回の候補とCIが返る。
その候補を使い、今回の記録先へresult.jsonを残す。
公開が終わっていれば再度公開せず、公開結果を確認して記録を補う。
終了1かつ候補なしならそのまま終了する。
照会失敗や公開の中断は完了にせず、記録先のprogress.jsonに `{"reason":"中断理由","step":"再開する工程と確認先"}` を残す。
CI修正の反映待ちならwait_forにorigin/developで待つ修正の完全OIDを加える。
候補があれば既知の退行を調べる。
他作業の未了や未公開分を待たず、退行がなければ公開を進める。

結末を記録先の `result.json` に次の形式で保存する。
OIDは完全形とする。

- 公開・検収後: `{"outcome":"released","candidate":"候補OID","head":"masterに載ったリリースOID"}`。
- 既知の退行で候補を外した時: `{"outcome":"regression","candidate":"候補OID","wi":"AWI名","cause":"原因OID","fix":"未反映の修正OID"}`。
  修正がない時はfixをnullとし、unfixedに未修正と確認した根拠を書く。
  手前の安全な候補を公開した場合は同じJSONにsafe_candidate（手前のOID）、safe_ci_run（成功したCIのURL）、head（公開OID）を加える。
