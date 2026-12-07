# pushの送り直しの有界検査

この資料は、private-notesのpushが拒否された後の送り直しを変える担当が、検査の範囲・性質・負の対照を確かめて再実行するためにある。
`.claude/skills/git-sync-interleavings/SKILL.md`「pushの送り直しの有界検査」から、`git_sync.push_with_retry`とその呼び出し元を変える時に読む。

`agent-toolkit/agent_toolkit/_atk/git_sync_push_retry_bounded_test.py`は、remoteが直前のpushの処理中に返す一時的な拒否からの送り直しと、remoteが手元のHEADを既に持つ時の拒否からの回復を列挙する。
製品の`git_sync.push_pending_commits`（通常の経路）と`wi/sync.py`の`commit_guarded`（上流の照合付きの経路。現行の呼び出し元はエージェントの採否のリースの照合とGitHubからの取り込み）へ、remoteを模したGitの応答と時計を与える。
通常のテストに含まれ、2経路で1秒未満に終わる。

```bash
uv run --frozen pytest -n 0 agent-toolkit/agent_toolkit/_atk/git_sync_push_retry_bounded_test.py
```

- 範囲: remoteの応答は、一時拒否を0〜5回続けて受理か認証の失敗で終わる12通りと、一時拒否が続く1通りとする。
  一時拒否の理由には、GitHubが返す`cannot lock ref '<ref>': is at <OID> but expected <OID>`も入れる。
  上流が進んだ後の拒否は、標準のGitが返す`fetch first`と`failed to update ref`、GitHubの`cannot lock ref`を試行ごとに入れ替える。
  他の主体のpushは1回だけで、自分のfetch・pushの0〜9番目の直前か、起きないかの11通りとする。
  その更新は、別のcommitを足すか、同じcloneの別の実行が手元のHEADを送るかの2通りとする。
  後者では、拒否の時点でremoteが手元のHEADを既に持ち、続く自分のpushを反映前の値で照合した`cannot lock ref`で1回拒否する（2026年12月7日にGitHubで観測した状態）。
  照合付きの経路では、別のcommitが対象のWIを変える（リースの取り直しなど）か、別のファイルだけを変えるかも分け、3通りとする。
  排他ロックの残り時間は120・16・9・6秒で、Gitの1回の起動を0.5秒とする。
  通常の経路は1,144通り、照合付きの経路は1,716通りになる。

性質と覆う害は次のとおり。

| 性質 | 覆う害 |
| --- | --- |
| 上流を照合せずに他の主体のWIの更新を上書きしない | 他の主体の更新が黙って消える |
| 追加のpushは3回まで、排他ロックの保持期限を超えない | 期限切れの排他の下で他の主体と並行して書き込むか、再試行が続いて操作が止まる |
| 成功を報告したらremoteが手元のHEADを持ち、自分のpushが受理されたら成功を報告し、失敗時は最初のpushの例外を送出してその診断を1回だけ出す | 同期の成否を誤って報告するか、原因と違う診断が出てユーザーが対処を誤る |
| remoteが手元のHEADを既に持つ時は、拒否を受けた後に追加のpushをせず、残り時間が120秒で最後の失敗が拒否なら成功する | 送る内容が既にremoteにあるのに失敗を返し、統合などの操作が途中で止まる |
| 失敗した照合付きの操作は手元の更新を戻す | 失敗した操作の書きかけが後の操作のcommitへ混ざる |
| 残り時間が120秒で認証の失敗でもなければ、再送の機会を残して失敗しない | 一時的な拒否だけで操作が失敗し、やり直しになる |

- 範囲外: 他の主体の2回以上のpush、Gitの起動途中の割り込み、rebaseの競合、手元の未保存の変更。
  残り時間が復旧用の予備（5秒）に近く、拒否の後にremoteを取り直せない時は、remoteが手元のHEADを持っていても失敗を返す。
  拒否行の無い失敗（認証、通信の途切れ）の後も、remoteが手元のHEADを持っていても失敗を返す。
  どちらも照合付きの経路は手元の更新を戻すが、次の同期で取り込まれ、受理した更新は失わない。
  実際のGitの拒否行（色の装飾を含む）と公開の入口での回復は、別の試験が確かめる。
  その試験は`git_sync_push_retry_test.py`、`process_flow_wi_update_e2e_test.py`、`lane_plan_save_test.py`で、proc-receive hookで拒否を返すbareのremoteを使う。
- 負の対照（2026年12月5日、Linux）: `commit_guarded`の取り込み前の`verify_upstream()`を削ると、照合付きの経路で上書きの反例（他の主体が最初のpushの直前にWIを変更）が出た。
  拒否の文言で上流の前進を判定していた版では、`failed to update ref`の後に両経路で「再送の機会を残して失敗」の反例が出た。
  回数の上限`_REMOTE_PUSH_RETRY_DELAYS`の走査を`itertools.repeat(2.0)`へ替えると、両経路で上限超過の反例（一時拒否が続き残り120秒）が出た。
  変異を戻すと両経路とも成功した。
- 負の対照（2026年12月7日、Linux）: `_retry_push`の「拒否の後に上流が手元のHEADを含めば成功」の分岐を削ると、両経路で「remoteが手元のHEADを既に持つのに追加のpushをした」反例が出た。
  一時的な拒否の理由から`cannot lock ref`の形を外すと、両経路で「再送の機会を残して失敗」の反例が出た。
  送り直しを使い切った後の判定（4回目の取り直し）を削ると、両経路で「拒否の後にremoteが手元のHEADを既に持つのに失敗」の反例（4回目のpushの直前に同じcloneの別の実行がHEADを送る）が出た。
  変異を戻すと両経路とも成功した（1秒前後）。
