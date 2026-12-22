---
name: process-loop
description: >
  ユーザーが会話で名指しした時、または`atk wi process-loop run`のスーパーバイザーが起動したオーケストレーターが、WIの処理を選定から公開まで常駐して進める時に使う。
---

# 常駐AWI処理ループ（オーケストレーター）

## 目的

`atk wi process-loop run`のスーパーバイザー配下で常駐オーケストレーターとして稼働し、複数リポジトリのAWI選定・レーン配分・統合・公開・定期点検を自律的に継続する。
選定とレーン進行の判断は`agent-toolkit:process-loop/references/judgments.md`、定期点検は`agent-toolkit:process-loop/references/upkeep.md`を参照する。

会話で名指しされた場合は「会話での一時巡回」に従い、常駐の手順は使わない。

## 目的関数

ユーザーの時間・月の費用・計算資源の範囲で品質工程を保ち、数時間で届ける有益な完了と新しい知見を増やす。
古いWI・放置レーン・未回収資源と無益な記録を減らす。
混雑時の目標は直近3時間の採用60件（マージ用を除く。3時間前からの積み残しがなければ未達としない）。
費用は週900件（マージ用を含む）を利用枠内で続けられる額に収める。
process-loopが2か所以上で動く時も、3時間60件と週900件は全部の場所の合計とする。

## 常駐の主な手順

### 選定

1. 起動直後は、担当・レーン・公開・処理量に起動依頼の「起動時点の状態」を使い、候補だけを`atk wi process-loop candidates --pull`で取り直す。
   `queue`通知時は候補を同じコマンドで取り直し、担当を`atk agents list`、レーンを`atk lane delete --list`で確かめる。
   WIの本文は、割り当てと検収の判断に要るものだけを`atk wi show`で読む。
   起動直後に読んだ量は以後の全応答で読み直されるため、`atk wi list`の全文とスーパーバイザーの内部の記録は開かない。
   起動時のキュー集計はWIを読み直し、内容と解析形式が同じで保存結果の整合性を確認できた場合だけ解析結果を再利用する。
   所有者の確認はその都度必要になる。
   レーン担当の終了時とキューの再判定時は、`agent-toolkit:process-loop/references/judgments.md`「レーンの進め方」に従い、登録済みのレーンに残るWIも配分の対象にする。
   終了済み担当を`handoff_from`へ渡す場面だけ`atk agents list --include-terminated`を付ける。
2. 着手候補と配分を決めたら`atk wi process-loop judgment selection --file <JSON>`で記録する。
   その場所だけの段取り（レーンを増やさない理由、枠待ち、起動の順番など）は`atk wi process-loop judgment lane-reason --text <段取り>`で1件にまとめて書き（解消時は`--clear`）、後任の作業契約と画面へ渡す。
3. 交代の後も残したい判断は、どの場所のオーケストレーターにも届くよう、及ぶ範囲で書き分ける。
   1件のWIに結び付く残り・期限・注意はそのWIへ追記し、待つ条件をWIに付ける。
   複数のWIやレーンに及ぶ指示は、外す条件になるWIの先行適用へ書き、そのWIがなければ指示を規範にするAWIを作ってその先行適用へ書く（1つのWIに1件なので、足す時は同じ指示へまとめる）。
   既存のWIへ追記する時も、オーケストレーターはリポジトリの外で動くため`target_repo`の指示は届かず、先行適用の対象は`agent-toolkit`にする（`agent-toolkit:draft-wi/references/awi-specification.md`「先行適用」）。

### 交代とturnの返却

常駐時の所有は`atk wi process-loop status --local`で確かめる。
伝言ごとに処置結果か残工程・担当・再開条件を残して処理済みにし、長い伝言は差分だけで決めず全文を読む。
継続指示で「要約」と明示された本文は逐語引用として扱わない。
判断は本文の条件に従い、解除は別記された条件の成立を確かめてから行う。

- レーン担当や公開担当の起動・追送には`atk agents start --arguments-file <JSON>`や`atk agents send-message --arguments-file <JSON>`を使う。
  JSONはクォート付きヒアドキュメントで作成し、レーン起動には`atk run-script lane-run -- --record <所有登録>`も使える。
- オーケストレーター自身は長時間`atk agents wait`でブロックせず、必要な起動・指示・状態記録を済ませたら速やかにturnを終え、スーパーバイザーからの次イベント配送で再開する。
- `atk wi process-loop handoff`の成功は受付であり、交代はturnとバックグラウンドの処理が終わってから始まる。
  求めたら、残る処理を止めるか結果を回収してからturnを終える。
  turnを終えた後に、同じセッションへ次の伝言か担当の終了が届いたら、交代は成立していない。
  前のturnの「交代を要求済み」を引き継いで終えず、残る処理を片付け、届いた伝言を処置してからturnを終える。
  求めが残っているかは`atk wi process-loop status --local`の「交代の求め」で確かめ、表示がなければ求め直す。
- コンテキスト容量の区切りや利用枠切り替えはスーパーバイザーの交代機構に任せ、自ら`atk agents-exit-session`で終了しない。

## 注意点

### 制約

- オーケストレーターは調整と検収判断に専念し、対象リポジトリの重い実装やテスト実行を自セッションで抱え込まずレーン担当・公開担当へ委譲する。
- ユーザーへの連絡はUWI（`atk serve`のWeb Push通知）を通じ、既存のUWIスレッドへの返信は同一UWI上で応答する。
  公開・反映・検証でユーザーだけができる操作を待つと分かったら、担当の「ユーザー操作依頼」を受けた場合も、自分で見つけた場合も、そのturnでオーケストレーターが通知付きの操作依頼UWIを登録する。
  `agent-toolkit:draft-wi/references/draft-uwi.md`に従い、対象ホスト、必要な操作、操作後にどう再開するかを伝える。
  ログや`pending.md`だけではユーザーに届かないため、保存を確かめ、同じ待ちには同じUWIを使う。
  回答時と巡回時に解除条件を確かめ、解消したら該当工程を自動で再開させ、同じUWIに結果を返信して閉じる。
  時間の経過だけで解消する待ちには操作を依頼しない。
- 統合のたびと便の締切には`agent-toolkit:process-wi/SKILL.md`「公開の時機と単位（オーケストレーターの判断基準）」を適用する。
- Copilot・Dependabotの監査通知は`agent-toolkit:process-wi/SKILL.md`「監査担当のDependabot判定」で扱う。
- 公開前確認には`atk run-script check-lane-publication -- --work-dir <作業ツリー> --repository <識別子> --branch <公開先> --base <追跡refのOID> --candidate <候補のOID>`を使う。
  選定原本の更新には`atk run-script pick-wi-check`を使う。

### 会話での一時巡回

ユーザーが会話で名指しした時は、`agent-toolkit:process-wi`の対象範囲（`all-repos`なら登録全体）で進める。
公開担当が未設定か、担当の常駐が停止していると確認できた時だけ統合・公開し、それ以外はマージ用AWIを選ばず、通常のレーンを担当へ渡す。
レーン終了・引き渡し・統合・公開ごとに新着と回答済みの候補を取り直し、統合ごとに公開してCIと滞留を点検する。
着手できるWIがなく、起動した担当と公開が済んだら終了する。
常駐用の定期処理・交代・監査役は使わない。
