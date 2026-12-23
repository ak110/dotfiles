# 公開担当の場所へ渡し終えたレーン（引き渡し完了）の受領とまれな終了区分

オーケストレーターが引き渡されたレーンを受け取る手順と、採用・不採用以外でWIを終える時の統合の入力を定める。
統合と引き渡しの操作は`agent-toolkit:process-wi/references/lane.md`にある。

## 公開担当の場所へ渡し終えた報告（引き渡し完了）の受領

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
- `延期adopt`: 統合前に`agent-toolkit:process-wi/SKILL.md`「反映後の観測と効果記録」の再開記録を保存する。
- `途中成果を送って処理を続ける`: `WI:`付きcommitを含む統合ごとに`partial_continue: true`を付ける。
