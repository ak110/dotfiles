---
verified-digest: 5f1336fcaf6e4df7761bf267d1223c19fa5845caf26864807ff1dcfaff7433a9
name: forward-reconnect-interleavings
user-invocable: false
description: >
  agents_serverのMCP転送プロセスの再接続（`agent-toolkit/agent_toolkit/_agents_server/service_forward.py`の
  `forward`の再接続と接続前の再試行、`ensure_service`の予約・起動ロック・起動、
  `service_forward_link.py`の接続確立・終了）と、
  `service_generations.py`の`GenerationRegistry`の`reserve`・`publish`・`retire`の扱い、
  `agents_generation_index.py`の世代索引の排他・保存、
  `service_coordinator.py`の`ServiceCoordinator.tick`による同じ世代の受付の取り戻し（旧版の世代へ戻された受付を含む）、
  取り消し通知の処理や接続切替（redirect）のACKの後の`Forwarder.receive`の抜け方を変える時と、
  それらへ触れた変更を検査せずに統合した後に、受付世代の公開・退役・接続口の閉鎖・終了・起動ロックの全ての順序で、
  退役した旧コードの再予約、接続口を閉じた公開先からの復旧の失敗、取り消した要求の応答待ちが残る問題を確かめる時に起動する。
verifies:
  - agent-toolkit/agent_toolkit/_agents_server/service_forward.py
  - agent-toolkit/agent_toolkit/_agents_server/service_forward_link.py
  - agent-toolkit/agent_toolkit/_agents_server/service_generations.py
  - agent-toolkit/agent_toolkit/_common/agents_generation_index.py
  - agent-toolkit/agent_toolkit/_agents_server/service_coordinator.py
  - agent-toolkit/agent_toolkit/_agents_server/service_acceptance.py
  - agent-toolkit/agent_toolkit/_agents_server/service_adoption.py
  - agent-toolkit/agent_toolkit/_agents_server/service_session_move.py
  - agent-toolkit/agent_toolkit/_agents_server/service_forward_reconnect_interleaving_test.py
---

# 転送プロセスの再接続と受付世代の切替の網羅検査

`agent-toolkit/agent_toolkit/_agents_server/service_forward_reconnect_interleaving_test.py`は、転送プロセスの再接続の有界の網羅検査である。
実際の`forward`・`ensure_service`・`GenerationRegistry`を動かし、転送プロセスの手順と環境の出来事のすべての合流を、選択を記録して再実行する深さ優先の探索で列挙する。
取り消しと応答の競合は、再接続の探索とは別に420通りの順序で検査する。
検証の作り方と追従の一般の手順は`agent-basics:formal-verification`にある。

## 実行

```bash
# dotfilesのworktreeのルートで実行する
uv run --frozen pytest -v -s -o addopts='' -p no:cacheprovider agent-toolkit/agent_toolkit/_agents_server/service_forward_{reconnect_interleaving,link,redirect}_test.py
```

- 10シナリオで合計266通りを列挙する。
  このほか、別系統が先に公開された後の更新候補の再予約・公開の前後に、通常接続の索引予約を入れた4通りを検査する。
  この4通りは、再予約だけでは共有受付が変わらず、通常側の予約も受付を戻さないことを確かめる索引の検査で、MCPの接続を起動しない。
  同世代の再起動は、先発の終了と後処理の順序を保ち、後発の発見記録の書き込みを合流させる3通りも検査する。
  実際の索引と発見記録を使って、生存する先発の記録が上書きされず、先発の遅れた後処理が後発の記録を消さないことを確かめる。
  逆に、後発が生存する先発（常駐）を生存と判定できずに（アクセス拒否など）その記録を上書きした場合も検査する。
  常駐の`ServiceCoordinator.tick`による受付の取り戻しを、後発の終了処理（`withdraw_idle`、`remove_ready`、終了）と強制終了の各区切りへ入れた6通りである。
  後発の終了後に旧版の世代の`GenerationRegistry.restore`が受付を戻す場合も検査する。
  後発の終了（`exit`）を先頭に固定し、その後の`restore`・`remove_ready`・`retire`のすべての並び（6通り）について、`exit`の前を含む5か所の区切りのどれか1つへ常駐の点検を入れた30通りである。
  各順序の末尾でも必ず点検する。
  `exit`の前の点検は、後発の生存中に受付を変えないことを確かめる。
  プロセスの生死は代用する。
  通常の試験（`make test`、CI）にも全件で入る。
- `test_cancel_orders`で取り消しと応答の競合を420通り検査し、旧接続の受信終了と次の要求は`service_forward_link_test.py`と`service_forward_redirect_test.py`で確かめる。
- 出力はシナリオごとに、順序の数、所要、終了コードと起動の回数の分布、違反した性質と最初の反例（手順の列）である。

## 対応と前提

| 主体 | 手順 | 実際のコード |
| --- | --- | --- |
| 転送プロセス | `forwarder.connect` | `service_transport.connect`（`forward`の接続と、`ensure_service`のping） |
| 転送プロセス | `forwarder.startup-lock` | `ensure_service`の`startup.lock`の取得（`file_lock.acquire_lock`） |
| 転送プロセス | `forwarder.process-exit` | 接続拒否後に、閉じた公開先の終了または別の世代の公開を待つ |
| 転送プロセス | `forwarder.receive-eof` | 接続先が接続を閉じたことによる`bridge.receive`の終了と、切替（redirect）のACKの後に応答待ちが無く旧接続から抜ける`bridge.receive`の戻り |
| 新世代B | `B.start`、`B.publish`、`B.close`、`B.exit` | 別の会話の起動による予約とready、`GenerationRegistry.publish`、`service.run`の受付終了とプロセス終了 |
| 旧世代A | `A.redirect`、`A.close`、`A.retire`、`A.exit` | `service.run`の受付終了と接続の切断、`finally`の`GenerationRegistry.retire`、プロセス終了 |
| 別の処理 | `holder.acquire`、`holder.release` | `startup.lock`の保持と解放 |
| 別の読者 | `ready.deny`、`ready.allow` | readyの読み取りの拒否（Windowsの共有違反など）と解除。`GenerationRegistry.read_ready`が`PermissionError`を送出する |
| 転送プロセス | `forwarder.ready-retry` | readyを読めなかった後の読み直し（`ensure_service`の待機） |

- 1手順は、転送プロセスが次の区切りへ着くまでに実行するすべての処理（登録簿の読み書き、予約、起動）か、環境の1つの出来事である。
  登録簿の操作はそれぞれ`agents_generation_index`のロック区間で不可分になる。
  転送プロセスが区切りの間に行う登録簿の読み取りと、その後の接続の間には出来事が入り、古い読み取りで接続する順序も列挙される。
- 環境の出来事の順序はシナリオごとに固定し、転送プロセスの手順とだけ合流させる。
  - `switch`: `B.start`、`B.publish`、`A.close`、`A.retire`、`A.exit`。
    `service.run`は公開後のredirectとackの後に接続口を閉じ、`finally`で退役を記録してから終了する。
  - `shutdown`: `holder.acquire`、`A.close`、`A.exit`、`holder.release`（WI 20261130-021716-001の順序）。
  - `unlocked-shutdown`: 起動ロックを別の処理が保持しない状態で、`A.close`の後に`A.exit`が生じる。
  - `late-publish`: Bの準備後、`A.close`と`A.exit`の間にBが公開される。
    旧コードを再予約せず、新しい公開先へ切り替える。
  - `switch-shutdown`: `switch`の後に`holder.acquire`、`B.close`、`B.exit`、`holder.release`。
  - `new-style-switch-shutdown`: `switch-shutdown`と同じ順序で、切替後にホスト要求への応答がない。
  - `denied-shutdown`: `ready.deny`、`A.close`、`A.exit`、`ready.allow`。
    公開先の終了の前からreadyを読めない。
  - `shutdown-denied`: `A.close`、`A.exit`、`ready.deny`、`ready.allow`。
    公開先の終了後、起動の前後にreadyを読めない。
    拒否は解除されるまで続くものとして、解除までの読み直しを1手順にまとめる。
    拒否が解除されない場合の期限切れと診断は`service_forward_startup_test.py`の単体の試験が確かめる。
  - `redirect-open`: `B.start`、`B.publish`、`A.redirect`、`A.retire`。
    旧世代Aが切替を送った後も接続を閉じない（更新前の旧世代や、別の接続の未ACKで退役できない場合。WI 20261213-144739-001）。
  - `redirect-close`: `B.start`、`B.publish`、`A.redirect`、`A.close`、`A.retire`、`A.exit`。
    切替の後に旧世代Aが接続を閉じる。
    切替の後に応答待ちが残る場合と、送信先を失った間の要求の期限は`service_forward_redirect_test.py`の単体の試験が確かめる。
- 前提:
  - 配布ルートRから計算するコード識別子はAである（`code_identity`を固定する）。
    Bの登録簿のrootはRで、Bの実際のコードは別の場所にある（同じバージョン番号でコードが異なる開発中の配布物と、WIの順序固定の再現と同じ形）。
    `GenerationRegistry.publish`はrootを書き換えない。
  - プロセス、接続口、`_launch_service`は代用する。
    全ての主体が同じ名前空間にいる前提のため、名前空間の比較も同一とし、合成したPIDで実ホストの`/proc`を読まない。
    起動は同期的にreadyを書き、直後のpingに応答する。
    公開を見送る経路（`DEFER_PUBLISH_ENV`）で動かすため、起動した代替サービスの公開は列挙しない。
  - 通常の場面では、接続後のホスト要求への応答で進捗が進む場合を模擬する。
    `new-style-switch-shutdown`では、成功したinitializeの再送もホスト要求への応答もない場合を模擬し、進捗を加えない。
    `attach`と受信の本体、終了を待つ間の実時間は代用する。
  - 接続先が接続を閉じず、残る出来事もなければ、ホストの入力終了で転送プロセスを終える。
  - 範囲は、旧世代1つ、新世代1つ、別の処理による起動ロックの保持1回、転送プロセス1つである。
  - 管理領域は削除されない（起動ロックの取得後の`file_lock.still_at`は常に真とする）。
    退役（`GenerationRegistry.retire`）は実際に行うため、読み取った受付の予約が索引から整理され、起動ロックの取得後の予約の確認でやり直す順序はこの網羅検査に含まれる（「結果」の`late-publish`）。
    使い終わった隔離領域の削除と、予約・ロックの取り直しの順序は単体の試験が確かめ、この網羅検査の範囲に含めない。
    `service_prune_test.py`は、世代索引のロックを開いた後、取る前に領域が消される順序で、作り直した領域で取り直して予約を書くことを確かめる。
    `service_forward_startup_test.py`の`test_startup_after_area_removal_publishes_a_valid_reservation`は、`ensure_service`が予約か受付の読み取りの後に領域を失う次の3つの順序で、予約からやり直し、起動ロックを取った領域の予約で起動・公開することを確かめる。
    受付を読んだ後、起動ロックを開く前に領域が消されて作り直される順序、起動ロックを待つ間に領域が消される順序、Windowsの削除がロックを閉じてから領域を移すまでの間に予約が書かれる順序（POSIXでロックを閉じてから移す分岐を通して再現する）である。
    起動の試行は初回を含めて最大3回で、3回とも予約を失う順序と、Windowsの実機での移動は確かめていない。

## 性質と害

性質1〜8の出発点は、WI 20261130-021716-001の反映内容と完成条件、`forward`の再接続のコメント、commit `01e31f5c1`の説明である。
文面は、実装を担当していない別の担当が契約と照らしてレビューし、指摘に沿って`switch-shutdown`と、ホストの入力終了の前提を加えた。

| 性質 | 破れたときの害 |
| --- | --- |
| 性質1（退役したコードを予約しない）: 受付先が公開済みで接続できる間、転送プロセスは代替サービスを起動しない。`switch`・`late-publish`・`redirect-open`・`redirect-close`では、Aを再予約せず（登録簿のAのepochがBを超えない）、再接続先と最後の受付先はBである | 退役した旧コードが稼働中の新世代から受付先を取り戻し、新旧の世代が並行して受け付ける |
| 性質2（閉じた公開先からの復旧）: 受付先が接続口を閉じて終了した後は、転送プロセスは代替サービスを1回だけ起動し、その代替へ接続する | 公開先の終了で、その会話の`agents_server`のツールがすべて使えなくなる |
| 性質1・2共通: 転送プロセスは終了コード0で終わる | 同上 |
| 性質3（停止しない）: 転送プロセスが待つ出来事も、環境の次の出来事もない状態に至らない | 転送プロセスが応答を返さず止まる |
| 性質4（受付先を戻さない）: 公開済みの受付先は、更新候補の再予約と通常接続の索引予約のどの順序でも、最後に公開した世代から変わらない | 性質1と同じ（予約だけで受付先が旧世代へ戻る） |
| 性質5（同世代の生存する先発を守る）: 同じ世代の後発は、先発を生存と判定できる間はその発見記録を上書きできず、先発の遅れた後処理は後発の記録を消さない | 生存する先発の記録が失われて接続先を見失うか、後発の記録が消えて稼働中の受付先を見失う |
| 性質6（上書きされた常駐の取り戻し）: 後発が先発を生存と判定できずに（アクセス拒否など）発見記録を上書きした場合、上書きされた常駐は、後発の生存中は記録を変えず、後発の終了後の点検で受付と発見記録を取り戻し、後発の遅れた終了処理はそれを消さない | 受付が終了したプロセスを指したまま残り、照会と停止が失敗し、常駐の自動再開の監視も止まる |
| 性質8（読めない記録を不在とみなさない）: readyを読めない間、転送プロセスは記録が無いとみなして代替サービスを起動しない。解除後は性質2のとおり1回だけ起動して接続する | 稼働中か終了処理中の同じ世代の記録を見失い、同じ世代の管理サービスを重ねて起動する |
| 性質7（旧版へ戻された受付の取り戻し）: 性質6の上書きの後、後発の終了を旧版の世代の`restore`が検出して受付を旧版へ戻し、後発が退役を記録しても、常駐は最後の点検で自分の世代を受付先へ戻し、退役の印を残さない | 同じ版の常駐が受付を持たないまま受付口を保持し、同じ版の新しい起動が`Address already in use`で失敗し続ける |

`_violations`が性質1〜3と性質8を判定し、性質1と性質8の起動時点の判定は`launch`の代用が行う。
性質4は`test_pending_update_and_ordinary_reconnect_keep_one_current_generation`が判定する。
性質5は`test_same_generation_discovery_keeps_live_owner_and_survives_late_cleanup`が判定する。
性質6は`test_resident_reclaims_same_generation_only_after_duplicate_exits`が判定する。
性質7は`test_resident_reclaims_from_older_generation_in_every_order`が判定する。

生存の判定は代用し、すべての主体が同じ名前空間で動く前提とする（`process_visible`は`process_alive`と同じ値を返す）。
名前空間の違う後発が先発を生存と判定できない原因は、`_common/service_alive.py`の印（flock）で除いた。
その印の判定と、名前空間の違う記録への`ensure_service`の扱いは、`service_acceptance_namespace_test.py`の単体の試験が確かめる。

### 取り消しと応答の競合

性質9: 取り消した要求の応答を待たず、別の要求の応答を1回だけ届ける。
取り消しより先に応答か期限切れが確定した場合だけ、対象の要求にも1回応答する。
破れると、入力が終わっても応答を待ち続けたり、次の要求が切替先に届かなかったりする。

`test_cancel_orders`は、送信済みの追送1件と別の要求1件について、取り消し、別の要求の応答、切替、期限切れ、入力の終了に、追送の応答を加えた360通りと加えない60通りを確かめる。
同じ標準入力から順に読むため、入力の終了は取り消しより後に限る。
応答と期限切れの確定は、出力時刻ではなくロック内で応答待ちから外した時点とする。
通信とタイマーを代用し、実際の`Forwarder`で各事象を1つずつ処理する。
起動中の保留送信、切替後に取り消しより先に届く新規要求、見張りの打ち切りは含めない。
旧接続が応答しないときの受信の終了と次の要求は、別に`service_forward_link_test.py`と`service_forward_redirect_test.py`でパイプを使って確かめる。

## 結果

2026年12月22日、Antigravity向けの配布物からの接続で、管理サービスのコードを同じ生成元のClaude Code向けの配布物から選ぶよう変えた（WI 20261222-125721-782）。
Linuxで68件を実行して違反はなかった。
性質とモデルは変えていない。
配布物の選び方は`service_forward_distribution_test.py`の単体の試験が確かめる。

2026年12月22日、`service_adoption.py`・`service_session_move.py`の終了の判定を、登録簿とturnの区分へまとめた（WI 20261222-114526-002）。
Linuxで68件を実行して違反はなく、変異`no-recovery-launch`・`denied-as-absent`・`receive-ignores-redirect`・`ignore-cancel`を検出した。
性質とモデルは変えていない。
`service_adoption.py`の判定はモデルの外で、`turn_phase_test.py`が直接確かめる。
`service_session_move.py`の終了の判定は`service_session_move_test.py`が確かめる。
同じファイルの解放の区分（`RELEASED_PHASES`）だけは、置き換え前後の条件の読み比べで確かめた。

2026年12月22日、`start`の応答を最初の生存確認の失敗から210秒まで待つよう変えた（WI 20261222-105318-001）。
Linuxで68件を実行して違反はなかった。
性質とモデルは変えていない。
期限と遅れた応答の扱いは`service_forward_start_wait_test.py`の単体の試験が確かめる。

2026年12月22日、移していない終了済みの会話の資源を閉じられない時に、元の世代の登録の有無を確かめるよう変えた後に、Linuxで網羅検査54件と接続・切替の試験14件を実行して違反はなかった（WI 20261222-142745-705）。
性質とモデルは変えていない。
同日、`develop`（e862429de4）と合わせた後にも68件を再実行して違反はなく、変異4件を検出した。

2026年12月22日、commit `654380c699`のWIに基づく性質9を加え、Linuxで網羅検査54件と接続・切替の試験14件が成功した。
`ignore-cancel`、`receive-ignores-redirect`、`denied-as-absent`、`no-recovery-launch`の4変異を検出した。

2026年12月22日、`ensure_service`が起動ロックを取った後に、取った領域の世代索引に使う世代の予約があることを確かめ、無ければ予約か受付の読み取りからやり直すよう変えた（WI 20261221-180604-001。試行は初回を含めて最大3回）。
Linuxで53件を実行して違反はなかった。
`late-publish`は28通りから29通りに増えた。
読み取った受付Aが起動ロックの取得の前に退役して索引から整理され、やり直してBへ接続する順序が加わったためで、結果の分布（終了コード0、起動なし）は変わらない。
性質とモデルは変えていない。
同日、試行の回数の上限に説明を足し、前提の記述を直した後にも53件を実行し、件数と分布は同じで違反はなかった。

2026年12月22日、`atk serve versions`だけが使う`observe_non_accepting`で、欠けた記録を判定不能に数えるよう変えた。
その後にLinuxで53件を実行して違反はなかった（WI 20261221-142642-001）。
性質とモデルは変えていない。

2026年12月21日、閉じ終えた生I/Oを持つ会話の移譲と再試行の一時停止を変え、`service_coordinator.py`から受付の公開・取り込み・移譲の予定を別ファイルへ分けた後に、Linuxで53件を実行して違反はなかった（WI 20261218-161811-002）。
性質とモデルは変えていない。

2026年12月19日、実行する会話がない旧世代の退役条件を変更した。
Linuxで53件が成功し、再接続・拒否・転送先切替の変異3件を検出した。

実装に検査を同期した後は、全シナリオで違反はない。

| シナリオ | 順序の数 | 結果の分布 |
| --- | --- | --- |
| `switch` | 6 | すべて終了コード0、起動なし |
| `shutdown` | 6 | すべて終了コード0、起動1回 |
| `unlocked-shutdown` | 4 | すべて終了コード0、起動1回 |
| `late-publish` | 29 | すべて終了コード0、起動なし |
| `switch-shutdown` | 78 | すべて終了コード0、起動1回 |
| `new-style-switch-shutdown` | 78 | すべて終了コード0、起動1回 |
| `denied-shutdown` | 10 | すべて終了コード0、起動1回 |
| `shutdown-denied` | 42 | すべて終了コード0、起動1回 |
| `redirect-open` | 3 | すべて終了コード0、起動なし |
| `redirect-close` | 10 | すべて終了コード0、起動なし |

性質7の30通りはすべて、最後の点検で常駐の世代が受付先に戻り、退役の印がない（2026-12-10、合計49件の試験が成功。2026-12-14に`redirect-open`・`redirect-close`を加えた後は合計53件が成功）。

2026年12月16日、基点11f9543fのLinuxの隔離環境で、追従対象の追加に合わせて「実行」を再検査し、53件が成功した。
接続と起動は試験の代用処理を使い、実サービスの再接続は検査していない。

## 検査が働く証拠

毎日のAudit（`.github/workflows/audit.yaml`の`interleaving-mutants`）が、`scripts/run_interleaving_mutants.py`で次の変異を1つずつ適用し、検査が失敗することを確かめる。
検出できない変異があれば、検査のファイル名と変異の名前をerrorの注釈とログに出してジョブを失敗させる。

変異は、変数`AGENT_TOOLKIT_FORWARD_RECONNECT_INTERLEAVINGS_MUTANT`へ変異の名前を指定して当てる。

- `ignore-cancel`: `_forget_request`が何もしないと、性質9が破れて取り消し後も応答待ちが残る。
- `no-recovery-launch`: `service_forward.ensure_service`を、2回目以降の呼び出しで`ConnectionRefusedError`を送出する版へ差し替え、再接続の後の接続失敗から復旧する経路を外す。
  期待する失敗は、通常の範囲の`shutdown`・`switch-shutdown`などで本書「性質と害」の性質1・2が破れること（終了コード1、起動なし）である。
- `denied-as-absent`: `GenerationRegistry.read_ready`を、`PermissionError`で記録なし（None）を返す版へ差し替える。
  期待する失敗は、`denied-shutdown`・`shutdown-denied`で性質8が破れることである。
  反例（`denied-shutdown`）: `ready.deny`、`A.close`、`forwarder.receive-eof`、`forwarder.connect`、`forwarder.startup-lock`の後、拒否中にAを起動した。
- `receive-ignores-redirect`: 受信の代用を、切替を受けても旧接続が閉じるまで受信を続ける版（修正前の`Forwarder.receive`）にする。
  期待する失敗は、`redirect-open`で性質1が破れること（再接続先が空のまま、ホストの入力終了まで新しい受付世代へつながらない）である。

対象のコードか検査を変えたら、`uv run --frozen python scripts/run_interleaving_mutants.py <変異名>`で上の変異が今も検出されることを確かめる。
差し替え先を改名・削除すると変異の適用が`MissingTarget`で失敗するため、変異の差し替え先と本節を合わせて直す。
性質やシナリオを足したときは、それを破る変異を検査へ加え、同スクリプトの`MUTANTS`へ登録する。

次の変異は、作業ツリーのコードへ一時的に適用して確かめてから戻した。

- 修正前のコード（`01e31f5c1^`の`service_forward.py`。再接続で公開先のrootから`ensure_service`を呼ぶ）: `switch`と`switch-shutdown`で性質1が破れた。
  反例（`switch`）: `B.start`、`B.publish`、`A.close`、`A.retire`、`forwarder.receive-eof`、`forwarder.startup-lock`の後、Aがepoch 3で再予約されて起動した。
- 再接続の後の接続失敗で`ensure_service`へ進む経路を外す変異: `shutdown`と`switch-shutdown`で性質1・2が破れた（終了コード1、起動なし）。
- 同世代の生存確認を無効にすると、先発の終了より前に後発が発見記録を書き換え、拒否を確かめる対照が失敗した。
- 公開先が生存していればそこへ接続し、生存していなければ公開先のrootから`ensure_service`を呼ぶ変異は、接続前の再試行が補うため違反にならない（現在のコードと同じ結果になる変異）。
- 変異を戻した後、全シナリオで違反なしの結果へ戻ったことを確かめた。
- 取り戻しを持たない修正前の`service_coordinator.py`では、性質6の6通りのうち実行した5通りが失敗した（最後の点検で常駐が受付先へ戻らない。残る1通りは`--maxfail=5`で打ち切られた）。
  取り戻しの側の生存確認を外す変異は違反にならない。
  後発が生存する間は`GenerationRegistry.write_ready`の生存確認が書き込みを拒むためである。
- 旧版から取り戻す処理（`_reclaim_from_older`）を持たない修正前の`service_coordinator.py`・`service_generations.py`では、性質7の30通りのうち実行した5通りが失敗した（`--maxfail=5`で打ち切り）。
  反例: 後発の終了、`restore`の後、最後の点検でも受付は旧版の世代に残った。

追加の3場面は、接続口の閉鎖後に起動ロックを保持する処理がいない場合、起動を試す間に公開先が進む場合、世代切替後にホスト要求への応答がない場合を扱う。
修正前のコードでは、`unlocked-shutdown`で生存中の相手へ再び接続し、`new-style-switch-shutdown`で無進捗の判定が働いて終了コード1になる順序があった。
接続口の閉鎖後に旧rootから再予約すると、`late-publish`では接続できるBがあっても退役したAが再び起動する。

## 欠陥と検証の誤りの区別

反例は、手順の名前の列である。
各手順を実際のコードで起こりうるかを確かめ、起こらない手順があれば検査の枠組み（シナリオの順序、代用、前提）の誤りとして直す。
すべて起こりうる場合は、`agent-basics:bugfix/SKILL.md`に従う。
欠陥の見逃しを防ぐため、性質を変えるのは意図した契約変更の根拠（docstring・設計資料・試験・commit説明）がある場合に限定し、根拠がなければ実装または検査枠組みを直す。

## 追従

検証対象の操作で共有記録を変える処理やその順序を決める処理を別ファイルへ置いたときは、そのファイルを`verifies`へ加える。

- 対象のリビジョンの記録と対象変更後の追従は、`agent-basics:formal-verification/SKILL.md`「生成するスキル」「追従の手順」に従う。
  未検証差分の通過を防ぐため、検証成功後に限って次で記録を進める。
  コマンドは`cd "<同じworktreeの絶対パス>" && uv run --frozen pyfltr verification-sync --update .claude/skills/forward-reconnect-interleavings/SKILL.md`とする。
- `forward`か`ensure_service`へ新しい待ち・接続・ロックを足したときは、代用の関数を区切りとして手順へ加える。
  区切りにしない処理の中の順序は列挙されない。
- 取り消しの処理に状態や出来事を足したときは、`test_cancel_orders`の初期状態と列挙する順序を見直し、性質9の判定と検査範囲を合わせる。
- 受付世代の切替に新しい出来事（例えば`restore`による受付先の戻し）を足したときは、シナリオへ加える。
