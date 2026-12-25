# pushの送り直しを範囲を限って確かめる試験

この資料は、private-notesのpushが拒否された後の送り直しを変える担当が、送り直しを範囲を限って確かめる試験の範囲・性質・負の対照を確かめて再実行するためにある。
裏の同期も同じ`push_with_retry`を使うが、受信・送信・待ちの間は作業ツリーのロックを持たないため、排他ロックの保持期限の性質は当たらない（`wi/background_sync_refused_test.py`で確かめる）。
`.claude/skills/git-sync-interleavings/SKILL.md`「pushの送り直しを範囲を限って確かめる試験」から、`git_sync.push_with_retry`とその呼び出し元を変えるときに読む。

`agent-toolkit/agent_toolkit/_atk/git_sync_push_retry_bounded_test.py`は、remoteが直前のpushの処理中に返す一時的な拒否からの送り直しと、remoteが手元のHEADを既に持つときの拒否からの回復を列挙する。
製品の`git_sync.push_pending_commits`（通常のpush）と`wi/sync.py`の`commit_guarded`（上流の状態を確かめてから送るpush）へ、remoteを模したGitの応答と時計を与える。
現行の`commit_guarded`の呼び出し元は、エージェントの採否で所有を確かめる処理とGitHubからの取り込みである。
通常のテストに含まれ、2通りのpushを合わせて1秒未満に終わる。

```bash
uv run --frozen pytest -n 0 agent-toolkit/agent_toolkit/_atk/git_sync_push_retry_bounded_test.py
```

- 範囲: remoteの応答は、一時拒否を0〜5回続けて受理か認証の失敗で終わる12通りと、一時拒否が続く1通りとする。
  一時拒否の理由には、GitHubが返す`cannot lock ref '<ref>': is at <OID> but expected <OID>`と、Git 2.56.1が参照のロック中に返す`reference already exists`も入れる。
  上流が進んだ後の拒否は、標準のGitが返す`fetch first`と`failed to update ref`、GitHubの`cannot lock ref`を試行ごとに入れ替える。
  すべての拒否行で、自分のpushの試行の番号（0から数える）が偶数なら`]`の後を複数の空白で区切る形（省略したOIDの桁に揃えた形。2026年12月8日にprivate-notesで観測）、奇数なら空白1つで区切る形にする。
  他の主体のpushは、自分のfetch・pushの0〜9番目の直前に1回か2回、または起きない。
  1回目の更新は、別のcommitを足すか、同じcloneの別の実行が手元のHEADを送るかの2通りとする。
  後者では、拒否の時点でremoteが手元のHEADを既に持ち、続く自分のpushを反映前の値と比べた`cannot lock ref`で1回拒否する（2026年12月7日にGitHubで観測した状態）。
  `commit_guarded`では、別のcommitが対象のWIを変える（所有の取り直しなど）か、別のファイルだけを変えるかも分け、3通りとする。
  2回目の更新は、1回目が対象のWIの外へ別のcommitを足し、残り時間が120秒のときに限り、1回目より後の番号（自分のfetch・pushの番号で数える）の直前で別のcommitを足す（`commit_guarded`では対象のWIを変えるかも分ける）。
  2回目の更新を残り時間120秒に限るのは、上流の前進のたびに取り込む性質が期限に余裕があるときに問われ、件数を通常の試験の所要（CPU 0.5秒）に収めるためである。
  排他ロックの残り時間は120・16・9・6秒で、Gitの1回の起動を0.5秒とする。
  `push_pending_commits`は1,677通り、`commit_guarded`は2,782通りになる。

性質と覆う害は次のとおり。

| 性質 | 覆う害 |
| --- | --- |
| 上流の状態を確かめずに他の主体のWIの更新を上書きしない | 他の主体の更新がエラーも出ずに消える |
| 追加のpushは3回まで、排他ロックの保持期限を超えない | 期限切れの排他の下で他の主体と並行して書き込むか、再試行が続いて操作が止まる |
| 成功を報告したらremoteが手元のHEADを持ち、自分のpushが受理されたら成功を報告し、失敗時は最初のpushの例外を送出してその診断を1回だけ出す | 同期の成否を誤って報告するか、原因と違う診断が出てユーザーが対処を誤る |
| remoteが手元のHEADを既に持つときは、拒否を受けた後に追加のpushをせず、残り時間が120秒で最後の失敗が拒否なら成功する | 送る内容が既にremoteにあるのに失敗を返し、取り込みなどの操作が途中で止まる |
| 失敗した`commit_guarded`の操作は手元の更新を戻す | 失敗した操作の書きかけが後の操作のcommitへ一緒に入る |
| 残り時間が120秒で認証の失敗でもなければ、再送の機会を残して失敗しない | 一時的な拒否だけで操作が失敗し、やり直しになる |

- 範囲外: 他の主体の3回以上のpush、1回目が手元のHEADを送った後の2回目のpush、Gitの起動途中の割り込み、変更の重なり、手元の未保存の変更。
  残り時間が復旧用の予備（5秒）に近く、拒否の後にremoteを取り直せないときは、remoteが手元のHEADを持っていても失敗を返す。
  拒否行のない失敗（認証、通信の途切れ）の後も、remoteが手元のHEADを持っていても失敗を返す。
  どちらも`commit_guarded`は手元の更新を戻すが、次の同期で取り込まれ、受理した更新は失わない。
  実際のGitの拒否行（色の装飾を含む）と、利用側が呼ぶコマンドを通した時の回復は、別の試験が確かめる。
  その試験は`git_sync_push_retry_test.py`、`process_flow_wi_update_e2e_test.py`、`lane_integration_plan_test.py`で、proc-receive hookで拒否を返すbareのremoteを使う。
- 負の対照: この試験が異常を検出できることは、次のどれかを変えて、対応する反例が出ることで確かめる。
  - `commit_guarded`の取り込み前の`verify_upstream()`を削る: 上流の確認付きpushで上書き。
  - 回数の上限`_REMOTE_PUSH_RETRY_DELAYS`の走査を`itertools.repeat(2.0)`へ替える: 上限超過。
  - `_retry_push`の「拒否の後に上流が手元のHEADを含めば成功」の分岐を削る: 追加のpush。
  - 送り直しを使い切った後の判定（4回目の取り直し）を削る: remoteがHEADを既に持つのに失敗。
  - 送り直す拒否を`cannot lock ref`の形だけに限る、`! [remote rejected]`の拒否を送り直さない、上流の前進の取り込みを1回に限る: 再送の機会を残して失敗。
