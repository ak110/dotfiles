# 定期点検と維持作業

スーパーバイザーから定期点検（`periodic`）が届いた時の確認と記録手順を定める。

## キューの再判定（`queue`）

- `atk wi process-loop candidates --pull`で新規・回答済み・待ち期限到来のWIを含む全候補を取り直す。
  `agent-toolkit:process-loop/SKILL.md`「選定」に従い、空きレーンへ配分して`judgment selection`を更新する。
  未仕分けの改善点が伝言にあれば`agent-toolkit:process-loop/references/judgments.md`「選定」に従いまとめて処置する。
  `lane_underfilled`や`lane_capacity_idle`の指摘がある時は、`agent-toolkit:process-wi/references/selection.md`「レーン分けと配分」で合流か新規起動を決める。
- `processing`のまま観測を待つ延期adoptのWI（frontmatterの`observation`の`resume`が`observe`のもの。確認期限超過や期限未記録を含む）は、前回と同数でも放置を防ぐため項目ごとに確認する。
  `agent-toolkit:process-wi/SKILL.md`「反映後の観測と効果記録」に従い、観測担当の割当・待ち条件と確認期限の再記録・`inbox`への差し戻し・採用完了のいずれかを同じturnで決める。
- `atk status`の要対応（`processing_long`・`processing_unknown`・`recheck_repeated`・`observation_deadline`）は同じturnで項目ごとに処置する。
  自担当の`processing_long`は進捗を確かめて継続か停止を決め、`recheck_repeated`は待ちの継続か取り下げを決める。
  二重起動や作業破壊を防ぐため、同一ホストの`processing_unknown`は自レーンや委譲記録で所有を確かめられた時だけ継続か停止を決める。
  所有不明分や他ホストの`processing`・照会失敗分はリースを保ち選定対象から外す（他ホストの終了済み分は`atk wi reconcile-remote`が事前に戻す）。
  ユーザー自身が着手した`user`項目などユーザーにしか決められない事項に限り、意図しない状態変更を避けるため`agent-toolkit:confirm-with-user`に基づきUWIで確認する。
- 作業で解ける待ちの放置を防ぐため、根拠も再確認回数もない冷却期限と作業で解ける条件（負荷低下を含む）の冷却期限は期限前でも外して担当か依存に置き換える。
  ユーザーの判断である保留（`hold`）はそのまま保つ。
- GLATasksは下の「GLATasksの取り込み」で方針をUWIにしてから完了にする。

## 効率の点検

- `atk run-script wi-stage-costs -- period --since <24時間前> --until <今> --table`および`atk run-script cost-metrics -- --only efficiency`で直近の1件あたりコストと効率指標を確認する。
  週900件の1件あたり目標額と合計行の実績を比べ、枯渇・採用構成・見送りも調べる。
  超過や停滞があれば枠の消費と処理量から改善効果が最大の要因を1つ選び、既存AWIがあれば優先し、なければ`agent-toolkit:draft-wi/SKILL.md`「作業中の不具合の登録区分」に従って登録する。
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
未登録なら`atk wi glatasks update`で処理中にし、投稿者の抜粋とユーザーのコメントを区別して原文を取得する。
ユーザーがリストに入れるのは、(1)不満に思っている点を改善する案になり得るもの、(2)規範などのプロンプトを改善できる可能性のあるキーフレーズ、(3)参考にした方がよさそうなニュース、などである。
投稿ごとに元の本文を読み、どれに使えるかを先に考える。

- (1)は、ユーザーがまだ満足していないこと（製品ごとの評価。dotfilesでは`docs/development/concepts-priorities.md`）ごとに束ね、不満を減らす案を作る。
- (2)は、投稿の言い回しそのものを今の条文と小さく作り比べる案にし、比べても得にならない時は、その理由を方針確認UWIに書く。
- (3)は、書かれた事実を一次資料で確かめ、今の設定や手順に効くかを見る。

「今の基準にある」「すでにある」は、不満が残っている間とキーフレーズでは見送る理由にせず、良くなっていない原因を調べるか、小さく作り比べる案にする。
案は独立検収を受けてから、対象リポジトリと、不満かテーマ（(2)と(3)では、変える条文や設定）ごとに方針確認UWI（`source: glatasks`）へ書く。
何がどう良くなるかと、確かめ方を示し、末尾にタスクごとの識別行を置く。
1タスクは主な不満かテーマの1件へ載せる。
(1)〜(3)のどれにも使えない投稿は、採否と理由を決めてリポジトリ単位でまとめる。
ユーザーの発言を区別したタスク全文を添付し、UWI名を添えて完了へ更新する。
調査未了なら未着手へ戻す。
AWIは回答後にレーン担当が`agent-toolkit:draft-wi/SKILL.md`「詳細化と方針確認」に従って作る。
