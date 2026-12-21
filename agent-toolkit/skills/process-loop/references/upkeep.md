# 定期点検と維持作業

スーパーバイザーから定期点検（`periodic`）が届いた時の確認と記録手順を定める。

## キューの再判定（`queue`）

- `atk wi process-loop candidates --pull`で新規・回答済み・待ち期限到来のWIを取り込み、`agent-toolkit:process-loop/SKILL.md`「選定」に従って空きレーンへの配分と`judgment selection`の更新する。
- GLATasksは下の「GLATasksの取り込み」で方針をUWIにしてから完了にする。

## 効率の点検

- `atk run-script wi-stage-costs -- period --since <24時間前> --until <今> --table`および`atk run-script cost-metrics -- --only efficiency`で直近の1件あたりコストと効率指標を確認する。
  週900件の1件あたり目標額と合計行の実績を比べ、枯渇・採用構成・見送りも調べる。
  超過や停滞があれば枠の消費と処理量から改善効果が最大の要因を1つ選び、既存AWIにつなぐか1件起票して優先する。
  欠測を改善とせず、公開後も改善しなければ原因を調べ直す。
- process-loopが2か所以上で動く時、公開担当の場所は、別の場所で同じ`--since`・`--until`を`period --summary`で集計したJSONを`--remote`に渡し、全部の場所の合計と全体の採用で判定する。
  受け取れない場所は`--exclude <場所> <理由>`で示し、採用1件あたりと倍率を不明のまま扱う。
  公開担当でない場所へは、その場所のClaudeの週の利用枠が尽きる見込みの時だけ届くので、その利用枠の使い方だけを点検する。
- 外す条件が成立した続けて守る指示は`atk wi process-loop tell --release <ID> --note <理由>`で外し、当てはまらなくなった段取りは`atk wi process-loop judgment lane-reason`で書き直すか`--clear`で消す。
  整理と確認の完了後に`atk wi process-loop periodic-done efficiency`（つないだ場合は`--wi <WIファイル名>`付き）を実行する。

## 画面への点検報告

- `atk wi process-loop snapshot`と公開計画から`## 次のリリース`、`## 前回の報告から使えるようになったもの`、`## 進行中の変更`の順に書き、該当がなければ「なし」と書く。
  進行中の変更には作業内容を書き、レーン名と稼働の記載はコマンドの自動照合に任せる。
  WIは`.md`までのファイル名と表題で呼び、回答待ちを含めてUWIは報告に並べ直さない。
  ユーザーの結果や運用を変える独自の判断は、報告だけで済ませず報告用のUWIに保存する。
  まとめた本文は`atk wi process-loop judgment report --checked-at <点検時刻> --file <本文の絶対パス>`で記録する。
- アラートの有無は`atk wi check-alerts --target-repo <作業ツリー>`で確認する。

## 自ホストのdotfilesの更新（`dotfiles-update`）

- `atk serve versions`で稼働版と公開済みcommitの一致を確かめ、未反映の公開変更がある時だけ自ホストのdotfiles更新を適用する（同一実体と確認できないSSH別名先へは書き込まない）。

## GLATasksの取り込み

process-loopが2か所以上で動く時は、公開担当の場所にだけ届く。
前任が動いていなければ担当1人にまとめて渡す。
処理中のタスクから、調査前と保存直前に`atk wi list --count --pull`で同期し、`GLATasks: <リストID>/<タスクID>`を全状態・全リポジトリのUWIから検索する。
別の場所で処理中ならその担当へ任せ、登録済みなら不足する原文の添付と完了更新だけを行う。
未登録なら`atk wi glatasks update`で処理中にし、投稿者の抜粋とユーザーのコメントを区別して原文を取得し、採否を決めて独立検収を受ける。
対象とテーマごとに方針確認UWI（`source: glatasks`）を保存し、末尾にタスクごとの識別行を置く。
1タスクは主なテーマの1件へ載せ、変更しないものはリポジトリ単位でまとめる。
ユーザーの発言を区別したタスク全文を添付し、UWI名を添えて完了へ更新する。
調査未了なら未着手へ戻す。
AWIは回答後にレーン担当が`agent-toolkit:write-plan`で作る。
