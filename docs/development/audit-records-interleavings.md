# 網羅検査の追従履歴

形式検証スキル（`.claude/skills/*-interleavings/SKILL.md`）の対象変更に伴う過去の追従検証の実行記録を収録する。

## `.claude/skills/git-sync-interleavings/SKILL.md`：追従履歴：2026年12月1日〜14日

- 2026年12月1日から5日までの対象の変更（共有設定の合成、時刻の表示、一括指定の復元と境界分離、受信の分離、着手識別子、`push_with_retry`、`upstream_advanced`など）の後は、全6シナリオ（1,639通り）を再実行した。
  当時の既知の反例（`separate-clones`の98通り）のほかに違反はなかった。
  検査が実行するコードを変えない変更（`background_sync_test.py`の単体試験だけの変更など）は、補助試験の成功を確かめて記録を進めた。
  この網羅検査の主体は`Storage.mutation`と`Mutation.commit`を直接呼び、`transitions.py`の分岐も`commit_guarded`も通らない。
  照合した側が上流の着手し直しで拒否されて変更を残さないことは、`wi/lease_test.py`の実Gitの2クローンの試験で確かめる。
  一括指定の候補選定・確認・適用直前の照合は一括操作のCLI試験で確かめる。
- 2026年12月7日に、pushの拒否の後に上流が手元のHEADを含めば追加のpushをせずに成功とし、一時的な拒否の理由に`cannot lock ref`の値の不一致を加えた（WI 20261207-102602-001）。
  Linux（Git 2.47.3）の全6シナリオを1つのプロセスで再検証し、6件成功・既知の反例1件（98通り）の想定どおりの失敗だった（4,150秒、負荷平均約35の共有ホスト）。
  順序の数は403・17・395・199・38・587通りで、前回と同じだった。
  補助試験と関連試験274件も成功した。
  有界検査の範囲に、拒否の時点でremoteが手元のHEADを既に持つ状態を加えた（`.claude/skills/git-sync-interleavings/references/push-retry-bounded.md`）。
- 2026年12月7日に、WIの版の照合を撤去した（WI 20261207-184206-001）。
  対象のうち`wi/mutations/transitions.py`から採否の版の照合（`commit_guarded`へ渡す上流の確認から版の確認）を除き、リースの照合だけを渡すようにした。
  `git_sync_push_retry_bounded_test.py`は結果の名前と診断の文言だけを変えた。
  この網羅検査の主体は`Storage.mutation`と`Mutation.commit`を直接呼び、`transitions.py`を通らないため、検査が実行するコードと網羅検査の枠組みは前回と同じで、全シナリオを再実行せずに記録を進めた。
  補助試験と関連試験（`git_sync_interleaving_test.py`、`git_sync_push_retry_bounded_test.py`、`background_sync_test.py`、`bulk_sync_test.py`、`lease_test.py`、`transitions_test.py`）の105件の成功（7件は網羅検査の変数がなくskip）を確かめた。
- 2026年12月7日に、`background_sync.schedule`の待つ指定（`wait_for_worker`）で、稼働中のworkerがあっても終了をロックで待ってから同期のworkerを実行する形へ改めた（WI 20261207-173625-001）。
  検査のWは`background_sync.run`を既定の引数で呼ぶため、検査が実行するコードは変わらないが、全6シナリオを再検証した（Linux、Git 2.47.3、405ab357c2）。
  6件成功・既知の反例1件（98通り）の想定どおりの失敗で、順序の数は403・17・395・199・38・587通りと前回と同じだった（2024秒）。
  待つ指定が稼働中のworkerの後に同期することは、`background_sync_test.py`の単体試験で確かめる。
- 2026年12月8日に、WIの操作の成功時に裏の同期の不健全を理由に終了コード3を返さず、警告と終了コード0にした（WI 20261208-004501-001）。
  対象のうち`wi/background_sync.py`の`finish_local_save`の戻り値と、その単体試験の期待値だけを変えた。
  網羅検査のWは`background_sync.run`を呼び、`finish_local_save`を通らないため、検査が実行するコードと網羅検査の枠組みは前回と同じで、全シナリオを再実行せずに記録を進めた。
  補助試験と関連試験113件の成功（7件は網羅検査の変数がなくskip）を確かめた。
- 2026年12月8日に、pushの拒否行の照合を、Gitが状態の列を揃えて入れる複数の空白に対応させ、上流の前進の取り込みを1回に限る制限を外した（WI 20261208-051836-004）。
  Linux（Git 2.47.3、負荷平均約20の共有ホスト）で`separate-clones`（403通り、370秒）と`shared-clone`（17通り、12秒）を実行し、どちらも違反はなかった。
  `separate-clones`の既知の反例（98通り）は解消したため、`_KNOWN_FINDINGS`と`xfail`を外した。
  残る`conflict`（395通り、774秒）・`conflict-shared-clone`（199通り、407秒）・`worker-external`（38通り、18秒）・`worker-conflict`（587通り、588秒）も同じ日に同じ環境で実行し、すべて違反はなかった。
  有界検査は2回目の他の主体のpushと複数の空白の拒否行へ範囲を広げ、負の対照を`.claude/skills/git-sync-interleavings/references/push-retry-bounded.md`に記した。
- 2026年12月8日に、着手の所有を期限のない`owner`へ改め、エージェントの保留を拒否した（WI 20261208-102619-001）。
  対象のうち`wi/mutations/transitions.py`と`transition_preflight.py`の所有の照合と保留の判定だけを変え、`Storage.mutation`の呼び方、`push_pending`、commitの単位、`commit_guarded`に引数を渡す方法は変えていない。
  この網羅検査の主体は`transitions.py`を通らないため、検査が実行するコードと網羅検査の枠組みは前回と同じである。
  Linuxで`shared-clone`（17通り）を実行して違反はなく、補助試験と関連試験137件の成功（7件は網羅検査の変数がなくskip）を確かめて、全シナリオを再実行せずに記録を進めた。
- 2026年12月10日に、`wi/mutations/transitions.py`の差し戻しの確定後に、レーンの登録へ返却を記録する処理を足した（WI 20261210-174447-001）。
  commitの単位、`push_pending`、Gitの操作と順序は変えていない。
  Linuxで全6シナリオの1,639通りを実行し、性質の違反はなかった。
  この網羅検査の主体は`transitions.py`を通らないため、確かめたのはGit同期の順序と性質が保たれることだけである。
  返却の記録と回収の競合は対象外である。
  この競合そのものを並行させて確かめた検査はない。
  別に確かめたのは、返却を記録した後の再利用と回収の並行（`lane-allocation-interleavings`の`returned-reuse-vs-delete`）と、入口ごとに返却を終えてから回収する逐次の操作（`lane_cleanup_test.py`）である。
- 2026年12月12日、期限付きの差し戻しの上限を確かめてから対象のメタデータを書き出すようにした。
  同期の排他とcommitの単位は変わらず、網羅検査の主体が呼ばない`transitions.py`の変更である。
  Linuxで`shared-clone`の17通りに違反はなかった。
  上限を超えた場合に先の項目も保存しないことは`waits_recheck_test.py`で別に確かめた。
- 2026年12月14日、UWIのスレッド形式の取り込みで、`transitions.py`の採否の確定に閉じる一言の投稿の書き込みと報告の確認の拒否を、`transition_preflight.py`の回答の判定に会話形式の判定を足した。
  閉じる一言は同じ変更の中で項目の本文へ書き、同期の排他とcommitの単位は変わらず、網羅検査の主体が呼ばない`transitions.py`の変更である。
  developとのmergeの後の統合候補で、Linuxの`shared-clone`の17通りに違反はなく、補助試験と関連試験165件の成功（7件は網羅検査の変数がなくskip）を確かめた。
