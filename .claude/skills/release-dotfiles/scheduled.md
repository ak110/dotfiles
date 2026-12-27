# 締切と記録先を渡された定時便

指定の締切でrelease-dotfiles工程1から8を担当する。
進行中の公開があれば重複させず、その公開の結果を確認する。

前回の記録先が渡されたときは、そこのprogress.jsonと引き継ぎを読み、済んだ工程の再実行を避ける。
公開操作の前に、工程1の候補を、今回の記録先の名前に応じて次のように決める。

- `release-`で始まる（常駐が起動した便）: 再開時も必ず、candidateに `--receipt <今回の記録先>/candidate.json` を加えて実行する。
  試行が交代したか、便が終わっていれば断られるので、公開せず終了する。
  工程1が済んでいれば前回の候補とCIが返る。
- ほかの名前（手動で起動した便）: `--receipt` は常駐の試行の記録がなく必ず断られるため、付けずにcandidateを実行し、標準出力を今回の記録先の`candidate.json`へ保存する。
  今回か前回の記録先の`candidate.json`に候補とCIがあれば、実行し直さずにそれを使い、記録先が替わっていれば今回の記録先へ写して、未完了の工程から再開する。
  実行し直すと、リリースブランチの作成後は断られ、マージ後は候補なしになるためである。

決めた候補を使い、今回の記録先へresult.jsonを残す。
公開が終わっていれば再度公開せず、公開結果を確認して記録を補う。
終了1かつ候補なしならそのまま終了する。
照会失敗や公開の中断は完了にせず、記録先のprogress.jsonに `{"reason":"中断理由","step":"再開する工程と確認先"}` を残す。
同じ候補のまま続ける中断でorigin/developへの反映を待つ時だけ、progress.jsonにwait_for（待つ修正の完全OID）を加える。
工程4のリリースブランチCI失敗で候補を外して作り直す時はprogress.jsonやwait_forを残さず、下節「結末の記録」の`ci_failed`をresult.jsonへ書いて便を終える。
候補があれば既知の退行を調べる。
他作業の未了や未公開分を待たず、退行がなければ公開を進める。

## developへの取り込みの許可

採番を`develop`へ戻す時（`merge-pr`手順5の2）に、次の条件の範囲で取り込んでプッシュする。
処置を終えた取り込みは同じプッシュに含めてよい。
統合先HEADは便の間にも進むため、起動時のOIDではなく取り込みの直前の値で決める。

1. `git fetch origin develop` の直後の `origin/develop` を上流、統合先HEADを候補とし、両方の完全OIDを記録先に残す。
   統合先HEADが上流と同じか上流の祖先なら、未プッシュの取り込みはないので、上流だけを `--upstream-head` に渡す。
2. 統合先が先行していれば、統合先worktreeを `--work-dir` にして次を実行する。

   ```sh
   atk run-script check-lane-publication -- --work-dir <統合先worktree> --repository github.com/ak110/dotfiles --branch develop --base <上流のOID> --candidate <統合先HEADのOID>
   ```

   終了0で、出力の `commits_without_wi` が0なら、その統合先HEADが含めてよい取り込みを載せたHEADである。
   終了0だけでは、WIのないコミットを含まないことは分からない。
3. 許可を受けたOIDとして`merge-pr`手順5の2へ進み、上流を `--upstream-head`、統合先HEADを `--accepted-head` に渡す。

次のどれかに当たれば、`merge-pr`手順5の2の停止と同じく、取り込みとプッシュをせずに返す。

- `check-lane-publication`が終了0でないか、`commits_without_wi` が1以上である（処置を終えていないWIか、WIのないコミットを含む）。
- 統合先が上流と分岐しているか、この確認から取り込みまでの間に上流か統合先HEADが変わった（`atk run-script merge-release` の終了2を含む）。

再開は、原因を解消した後に手順1から確認し直すか、委譲元が指定外のコミットを確かめて含めると決めた時に、そのHEADの完全OIDを追送で受けて `--accepted-head` に渡す。
取り込みの後に止まった時は、統合先に採番のコミット（WIがない）が入っているため`check-lane-publication`はやり直さず、記録した `merged_head` の未完了の工程から進める。
未プッシュの取り込みを載せてプッシュした時は、報告の公開工程に、含めた範囲（上流のOIDから統合先HEADのOIDまで）と`check-lane-publication`が示したWIを書く。

## 結末の記録

結末を記録先の `result.json` に次の形式で保存する。
OIDは完全形とする。

- 公開・検収後: `{"outcome":"released","candidate":"候補OID","head":"masterに載ったリリースOID"}`。
- 既知の退行で候補を外した時: `{"outcome":"regression","candidate":"候補OID","wi":"AWI名","cause":"原因OID","fix":"未反映の修正OID"}`。
  修正がない時はfixをnullとし、unfixedに未修正と確認した根拠を書く。
  手前の安全な候補を公開した場合は同じJSONにsafe_candidate（手前のOID）、safe_ci_run（成功したCIのURL）、head（公開OID）を加える。
- リリースブランチのCI失敗で候補を外した時: `{"outcome":"ci_failed","candidate":"候補OID","ci_run":"失敗したCIのURLまたはrun ID"}`。
