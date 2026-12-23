# 引き渡しの受領、まれな終了区分、反映後の観測

オーケストレーターが引き渡されたレーンを受け取る手順と、採用・不採用以外でWIを終える時の統合の入力と、公開後の観測の進め方を定める。
統合と引き渡しの操作は`agent-toolkit:process-wi/references/lane.md`にある。

## 引き渡しの受領

オーケストレーターは`引き渡し完了`を受けたら、完了分に同じ`merge_branch`と完全OID・結果が付き、未完分には付かず、全件が一括で`inbox`へ戻ったことを確かめてレーンを回収する。
公開担当が応答しない時も自動で担当を移さない。

## AWI終了区分

`processed_wis`に入れるWIは次の操作を`commands`へ置く。

- 個別指定なし: `atk wi adopt`か`atk wi reject`。
  `WI:`trailerのあるcommitは、`--commit`を付けなくてもそのWIの`対応commit`に記録される。
  `--commit`は、trailerで見つからない実装commit（trailerのないcommitや、要求を満たした他のWIのcommit）を指す時だけ付ける。
- `<元WI>: 上流待ちで差し戻す・<上流WI>`: `atk wi set-dependencies <元WI> --add <上流WI>`の後に`atk wi return-to-inbox <元WI>`。
- `成果を送らずに戻す`: 今回分のcommitを除き、最後を`atk wi return-to-inbox`とする。
  `hold`はユーザーが置く保留に限る。

次のWIは`commands: []`で`processed_wis`に入れない。

- `終了しない`: 今回は状態を変えず成果も送らない。
- `延期adopt`: 統合前に「反映後の観測と効果記録」の再開記録を保存する。
- `途中成果を送って処理を続ける`: `WI:`付きcommitを含む統合ごとに`partial_continue: true`を付ける。

## 反映後の観測と効果記録

今できる確認を終え、公開後にしか分からない条件だけが残るAWIは`延期adopt`とし、統合の前に再開記録を保存する。
引数と更新の仕方は`atk wi record-observation --help`にある。
再開の判定は保存した値だけを読むため、本文の表示を直しても変わらない。

1. 公開検収までは`processing`を保つ。
   自然発生を待つものは、最終化後に`pick-wi-check`（選定原本なしなら`atk lane delete --lane <割当識別子>`）の`--handoff-observation <WI>`で引き渡し、担当を離れる。
2. 観測できる最も早い時刻まで選定しない（時刻が分かれば冷却期限を付け、既にある遅い期限は保つ）。
   時刻が不明なら反映の記録か確認期限を待つ。
   再開時は、最新の記録が観測だけなら再実装せず観測から始める。
3. 自力で整えられる前提は自分で整えて観測し、ユーザーの画面・設定・クリップボードに触れずに行える確認と実行レビューの判定で採否を決める。
   自分で動作を確かめられない時の扱いは`agent-toolkit:confirm-with-user/SKILL.md`「確認要否の判定」に従い、確かめられない項目を未確認として`## 処理結果`に書く。
   既知の不良と、明示された要件の未達は、未確認に含めない。
4. 達成したら観測の結果を追記し、実装commitを関連付けて採用する。
   未達なら観測commit・未達条件・操作・実結果・証拠の所在をファイルに書き、`atk wi record-observation <AWI> --resume reimplement --remaining-file <ファイル>`で保存して`atk wi return-to-inbox`で戻す。
   戻す前に、公開検収と、統合済みのマージ指定・待ち期限の解除を確かめる。
   すぐに直せない異常は、ロールバックか後続のAWIで対処する。
