# 締切と記録先を渡された定時便

指定の締切でrelease-dotfiles工程1から8を担当する。
進行中の公開があれば重複させず、その公開の結果を確認する。

前回の記録先が渡されたときは、そこのprogress.jsonと引き継ぎを読み、済んだ工程の再実行を避ける。
始める時に、本書と`.claude/skills/release-dotfiles/SKILL.md`のほか、下節「毎便の書式と参照先」のコマンドで毎便使う節をまとめて読む。
公開操作の前に、工程1の候補を、今回の記録先の名前に応じて次のように決める。

- `release-`で始まる（常駐が起動した便）: 再開時も必ず、candidateに `--receipt <今回の記録先>/candidate.json` を加えて実行する。
  試行が交代したか、便が終わっていれば断られるので、公開せず終了する。
  工程1が済んでいれば前回の候補とCIが返る。
- ほかの名前（手動で起動した便）: `--receipt` は常駐の試行の記録がなく必ず断られるため、付けずにcandidateを実行し、標準出力を今回の記録先の`candidate.json`へ保存する。
  今回か前回の記録先の`candidate.json`に候補とCIがあれば、実行し直さずにそれを使い、記録先が替わっていれば今回の記録先へ写して、未完了の工程から再開する。

決めた候補を使い、今回の記録先へresult.jsonを残す。
公開が終わっていれば再度公開せず、公開結果を確認して記録を補う。
終了1かつ候補なしならそのまま終了する。
照会失敗や公開の中断は完了にせず、記録先のprogress.jsonに `{"reason":"中断理由","step":"再開する工程と確認先"}` を残す。
同じ候補のまま続ける中断でorigin/developへの反映を待つ時だけ、progress.jsonにwait_for（待つ修正の完全OID）を加える。
工程4のリリースブランチCI失敗で候補を外して作り直す時はprogress.jsonやwait_forを残さず、下節「結末の記録」の`ci_failed`をresult.jsonへ書いて便を終える。
候補があれば既知の退行を調べる。
他作業の未了や未公開分を待たず、退行がなければ公開を進める。

## 毎便の書式と参照先

統合先（ツールのチェックアウト）のルートで次を実行すると、採番の基準、PRのマージ、一時ブランチの片付け、反映の手順を1回で読める。
後の工程でこれらを読み直さず、工程6も、`merge-pr`のスキルを起動せずに読んだ本文に従う。

```sh
sed -n '/^## 配布時の採番/,/^## worktreeでの/p' .claude/skills/agent-toolkit-edit/references/distribution.md
cat .claude/skills/merge-pr/SKILL.md
sed -n '/^## 一時ブランチの片付け/,/^## 公開した変更で/p' .claude/skills/develop-dotfiles/references/verification-publishing.md
sed -n '/^### 公開単位ごとの反映/,/^### 端末で稼働中/p' docs/development/operations-services.md
```

次は工程ごとの書式で、引数はこのとおりで足りる（`--help`は、断られた時だけ読む）。
`<記録先>`は今回の記録先とする。

```sh
# 工程1（--receiptは、記録先の名前が`release-`で始まる便だけに付ける）
uv run --frozen python scripts/release_dotfiles.py candidate --cutoff <締切> --receipt <記録先>/candidate.json
atk wi list --summary-only --type awi --target-repo github.com/ak110/dotfiles
# 工程3（--findが終了2なら、出力の(1)で型を用意してから続ける）
uv run --frozen python scripts/check_function_hooks_types.py --find
atk trial-worktree create <managed-temp>/release-wt --base <候補のOID>
(cd <managed-temp>/release-wt && mise trust "$PWD/mise.toml" && make sync)
uv run --frozen python scripts/release_dotfiles.py prepare --worktree <managed-temp>/release-wt --candidate <候補のOID> --branch release/<YYYY-MM-DD>-<HH> --bump <プラグイン>=<種別>
atk trial-worktree finish <ID> --expected-path <managed-temp>/release-wt --discard
# 工程4（終わらなければ同じ引数で続ける）
atk run-script wait-ci -- --wait-sha <head> --timeout 540 --failure-record <記録先>/ci-release-failure.json --repo ak110/dotfiles --forge github --ref refs/heads/release/<名前>
uv run --frozen python scripts/release_dotfiles.py release-assets --head <head>
# 工程6のマージの前
uv run --frozen python scripts/release_dotfiles.py notices --pr <PRのURL>
# 工程6のマージの後
atk run-script merge-release -- --target-worktree <統合先> --release-head <マージ後のorigin/master> --upstream-head <origin/develop>
```

## developへの取り込みの範囲

採番を`develop`へ戻す時（`merge-pr`手順5の2）は、`git fetch origin develop` の直後の `origin/develop` を `--upstream-head` に渡す。
`develop`へはマージキューだけが取り込むので、手元の統合先に未プッシュの取り込みはない。
統合先が上流より先行しているか分岐していれば、取り込みとプッシュをせず、両方の完全OIDを返す。
委譲元が先行分を確かめて含めると決めた時は、その統合先HEADの完全OIDを追送で受け、`--accepted-head` に渡して再開する。
取り込みの後に止まった時は、記録した `merged_head` の未完了の工程から進める。
その間に上流が進んでいれば、`merge-pr`手順5の2の再開の手順で、新しい上流を合わせてから進める。

## 結末の記録

結末を記録先の `result.json` に次の形式で保存する。
OIDは完全形とする。

- 公開・検収後: `{"outcome":"released","candidate":"候補OID","head":"masterに載ったリリースOID"}`。
- 既知の退行で候補を外した時: `{"outcome":"regression","candidate":"候補OID","wi":"AWI名","cause":"原因OID","fix":"未反映の修正OID"}`。
  修正がない時はfixをnullとし、unfixedに未修正と確認した根拠を書く。
  手前の安全な候補を公開した場合は同じJSONにsafe_candidate（手前のOID）、safe_ci_run（成功したCIのURL）、head（公開OID）を加える。
- リリースブランチのCI失敗で候補を外した時: `{"outcome":"ci_failed","candidate":"候補OID","ci_run":"失敗したCIのURLまたはrun ID"}`。
