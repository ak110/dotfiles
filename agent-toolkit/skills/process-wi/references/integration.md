# 引き渡しの受領とまれな終了区分

オーケストレーターが引き渡されたレーンを受け取る手順と、採用・不採用以外でWIを終える時の統合の指定を定める。
統合と引き渡しの操作は`agent-toolkit:process-wi/references/lane.md`にある。

## 引き渡しの受領

オーケストレーターは`引き渡し完了`を受けたら、完了分に同じ`merge_branch`と完全OID・結果が付き、未完分には付かず、全件が一括で`inbox`へ戻ったことを確かめてレーンを回収する。
公開担当が応答しない時も自動で担当を移さない。

## AWI終了区分

`atk lane integrate`へ渡す指定は次のとおり。

- `<元WI>: 上流待ちで差し戻す・<上流WI>`: `--return <元WI>=<上流WI>`（依存を付けてから戻る）。
  戻したWIに同じレーンで着手し直す時は、`atk wi start-processing <元WI>`の後に、割当の全件を並べて`atk lane create`を実行する。
- `成果を送らずに戻す`: 今回分のcommitを除き、`--return <WI>`とする。
  `hold`はユーザーが置く保留に限る。
- `終了しない`: 指定は要らない（`手を付けていない`と出る）。
  今回は状態を変えず成果も送らない。
- `延期adopt`: 統合前に`agent-toolkit:process-wi/SKILL.md`「反映後の観測と効果記録」の再開記録を保存する。
  保存すれば、指定しなくても`観測待ち`になる。
- `途中成果を送って処理を続ける`: `WI:`付きcommitを含む統合ごとに`--continue <WI>`を付ける。

`WI:`の行のあるcommitは、そのWIの`対応commit`に自動で記録される。
commitを名指しする指定（`--adopt <WI>=<commit>`、`atk wi adopt`では`--commit`）は、その行で見つからない実装commit（行のないcommitや、要求を満たした他のWIのcommit）を指す時だけ使う。
