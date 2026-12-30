# 選定とレーン配分

オーケストレーター（単回実行のメインと常駐）が、処理可能なAWIを選び、割り当ての順を決め、レーンへ分けて準備する。

## 選定

- 候補は、常駐では`atk wi process-loop candidates --pull`、単回実行では次のコマンドの出力をファイルに保存して読む（CodexとAntigravityでは単独で呼び、示された保存先を読む）。
  新しく着手できるのは、`ready`が`true`で`state`が`inbox`のものだけである。

  ```sh
  atk wi list --jsonl --state=processable --selection-candidates --target-repo=<対象の作業ツリー> --target-branch=auto --pull
  ```

  単回実行の初回だけ`--snapshot-output <開始時集合のJSON>`を足し、登録全体では`--target-repo`と`--target-branch`の代わりに`--configured-repos`を付ける。
- 候補の順（`high`・`normal`・`low`、同じ段では古い順）に上から割り当て、余り枠のレーンを除き順番を選び直さない。
- 常駐では、「次の割り当て」のコマンドを実行し、本書「レーンの準備」に従って担当の起動か通知の確認を済ませ、表を取り直す。
  「なし」になるか枠がなくなるまで繰り返す。
  ClaudeかCodexに余る見込みの枠がある時の`low`と残作業のWIは、示されたコマンドでなく本書「余り枠のレーン」で割り当てる。
  利用枠がない時と、人数の上限で断られてから空くまでは、割り当てない（担当のいないレーンがWIを抱えるため）。
  負荷だけで断られた間は`high`だけを続け、断られたレーンの担当は、空いた時に、仕上げと`high`の次に頼み直す。
- 示されたWIを外すのは、待つ条件を付ける時（先行WI、決まった時刻、`atk wi edit <WI>`の、PyPIかnpmの新しいバージョンなら`--wait-release`、ほかは`--recheck`）、見送りで閉じる時、別の場所に1回だけ任せる時に限り、外したら候補を取り直す。
- 次は列を待たずに処置する。
  - 回答済みのUWI: 自由記入があれば、先に`agent-toolkit:manage-wi/references/records.md`「回答済みUWIの取り込み」で、専用の担当に任せるかを決める。
    末尾に`GLATasks:`の行がある`source: process-loop`のUWIは、`agent-toolkit:process-loop/references/upkeep.md`「GLATasksの取り込み」で続ける。
  - マージ用AWIと、担当がいない処理中のWI。
  - `公開後の確認`のAWI: レーンに入れず、`agent-toolkit:process-wi/references/integration.md`「公開後の確認」でまとめて1つの担当に渡す。
- レーンの外で返事やAWIへの回答の反映を任せるUWIと、`公開後の確認`やコードを変えない`high`のAWIには、担当を起動する直前に自分で`atk wi start-processing <WI>...`を実行し、着手に成功したWIだけに担当を起こす（別の場所も同じ候補を見ているため）。
  UWIは着手後に`atk wi show <WI>`で最新の投稿と添付を読み直し、聞き直しへの回答待ちなら起動せず、下の手順で戻す。
  「発話の理解」だけを投稿して止まった担当の仕事は次の担当に引き継ぐ。
  `source: glatasks`で要求の全文が添付済みなら、返事の担当を起こさず調査結果と添付名をレーン担当へ渡す。
  起動した担当は`atk wi start-processing`で所有を引き継ぐ。
  - 1件でも先に着手されていると、全件が断られるので、候補を取り直し、残ったWIで着手し直す。
  - UWIが回答待ちの時と担当の起動を断られた時は、`atk wi return-to-inbox <WI>...`で戻す。
    AWIには`--next-step '担当の起動を断られた。着手から始める'`を付け、frontmatterに`next_step`が残っていれば、上書きで消えないよう、その文に続けて書く。
    期日の延期に数えられる`--cooldown-until`と、1日候補から外れる`--recheck`は使わない。
- `high`は、着手できてから1時間以内に担当が動くようにする。
  コードを変えないものはレーンの外の担当に渡し、変えるものは追加できるか次に空くレーンの最初に入れる（`agent-toolkit:manage-wi/references/wi-fields.md`「優先度」に当たらなければ`normal`に戻す）。
- どの製品でも、エージェントが足した案は、実装中のWIと`surplus-improvement`も含めて、これからの保守の負担と効果を比べ（ツールのWIは`agent-toolkit:draft-wi/SKILL.md`「作業中の不具合の登録区分」も使う）、必要な分をレーンに渡す。
  一度の修正費だけでは見送らず、見送る案だけのエージェント由来のWIは理由を書いて`atk wi reject`で閉じる。
- 別の場所の`process_loop`か`delegate`が処理中のWIと同じ所を変える通常のAWIは、自分に重なるレーンがなければ、1回だけその場所に任せてよい。
  相手のWIは`atk wi list --state=processing --target-repo=<作業ツリー> --skip-pull --no-jsonl`で見て、任せる時は判断を`別の場所に任せる: <場所>`で始めて記録する。
  相手の稼働か一覧を確かめられない時、`high`、先行のレーンへ足すWI、すぐ処置するものは任せず、割り当てる。
- 〔変〕の付いたWIは、前の判断を見直す。
- 先行が未解消なら`atk wi set-dependencies`と`atk wi return-to-inbox`で戻す。
- 改善受付の未処置と見直し対象は`atk run-script improvement-intake -- list --undecided`で見る。
  処置を`decide --id <受付ID> --status <区分> --reason <根拠>`で記録する。
  製品の改善点は重複を確かめて（見直し前の保留は`list --open`）AWIにし、ツールの改善点は上の基準に当たるものだけをAWIにして、ほかは`discarded`で閉じる。
  保留（`waiting`）には`--review-at`か`--review-event`を付け、ペース保護を保留の理由にしない。

## 行き先の決定

「行き先を決めていないAWI」（ユーザーが「おまかせ」で足したもの）は、割り当ての前に行き先を決める。

1. `atk wi start-processing <WI>`で着手し、途中で止まった分は、元のAWIのファイル名を`atk wi grep`で探して続ける。
2. 話ごとに分け、行き先を`atk config repos list`から決める。
   決めきれなければ、一番近いリポジトリにする。
3. 行き先に同じ話の未着手のAWIがあれば`atk wi edit <既存のWI> --append --from-wi <元のAWI> --body-file <追記>`で`## 追記: <主題>`として足す。
   なければ、最初の1つは元のAWIを使い、残りは`atk wi add --target-repo=<リポジトリ> --source=process-wi --from-wi <元のAWI> --body-file <原稿>`で足す。
4. 足した先には、担当する話、元のAWIのファイル名、「## 行き先の判断」（理由）、元の本文の全文（「## ユーザー発言の逐語引用」）を書く。
   `confirm_plan`と添付は全部の先へ、`priority`は関わる先だけへ引き継ぐ（足すAWIでは`--confirm-plan`と原稿と同じディレクトリの添付、まとめた先では`atk wi attach`と`atk wi edit <WI> --body-file <原稿>`で付ける）。
5. 元のAWIは、本文を変えずに、先頭へ題名、末尾へ「## 行き先の判断」（リポジトリと理由、担当する話、ほかの話の置き場所）を足し、frontmatterに`target_repo`を書いて`atk wi edit <WI> --body-file <原稿>`で保存する。
   全部をまとめた時は、`target_repo`を同じにして`atk wi set-dependencies <WI> --add <まとめた先> --target-repo=<リポジトリ>`で待たせ、まとめた先が終わった後に採用で閉じると書く。
6. `atk wi return-to-inbox <WI> --next-step <次の一手>`で戻す。

## レーン分けと配分

- マージ用AWIは、公開へ進めない場所（`agent-toolkit:process-wi/SKILL.md`「取り込み・公開を行える場所」）と、マージキューを使うリポジトリでは選ばない。
  ほかでは、同じ`merge_branch`の全件を1人の担当に任せ、`agent-toolkit:process-wi/references/integration.md`「マージ用AWIの処理」で取り込む。
  候補の`merge_branch`を見て、取り込み待ちだけを探す時は`agent-toolkit:manage-wi/SKILL.md`「主な手順」の「一覧」を使う。
- ほかのAWIは、`low`も含めて1レーンに8〜12件をまとめる（1〜2件のレーンは、1件あたりの使用量が約5倍だった）。
  未割当が8件に満たない間は、稼働中のレーンへ足す。
  足せるレーンがなければ、枠が空いていれば新しいレーンで始め、埋まっていれば待つ。
  急ぎの修正、待つほど競合が増える変更、`high`は、8件未満でも別レーンにしてよい。
- 依存でつながるAWI、同じ計画を再開するAWI（`atk wi show`の計画名で分かる）、マージキューから戻され本文の「続きのブランチ」が同じAWIは、同じレーンに置いて先行から処理する。
- 書き込む範囲が重なるAWIは、最も重なるレーンへ束ねる。
  割り当てや取り込みを待つのは、先行の成果がないと実施できない時だけである。
- 多くのファイルを変える変更は、重なるほかの変更より先に取り込む。

### 担当を起動するモデル

割り当てた全部のWIの本文を見て決める。

- 全部のWIで、変え方が1つに決まり、担当が方式を選ばずに済む: `--step 'claude:sonnet[1m]/medium'`を付ける。
  候補が`execute_models`になくて断られたら、付けずに起動し直す。
- 1件でも当たらない: 付けない。

このために割り当てを組み替えない。
安いモデルで起動する時は、次の条件を`固有指示`に書く。
後から加わるWIで変え方を選ぶ必要があれば、変え方の決定と実装を`--step`なしで起動する`実装担当`（`exec`）へ任せ、WIへの保存、`方針確認`の合意、`投入前レビュー`はレーン担当が行う。

## 余り枠のレーン

`source`が`surplus-improvement`のWIと、改善の仕事（`agent-toolkit:process-loop/SKILL.md`「レーンの進め方」）として始めるWIを、サブスクの余った枠だけで進める。
選ぶ順は、常駐と単回実行のどちらも`agent-toolkit:process-loop/SKILL.md`「レーンの進め方」の着手の順に従う。

- 選ぶのは、ClaudeかCodexの枠が余る見込みの時だけとし、常駐では候補の表の「余る見込みの枠」に従う。
  単回実行では、通常のWI（`low`を除く）を先に始め、`atk config usage`で週の枠を見る。
  Codexは使用率が95%未満なら、通常のWIが残っていても選び、Claudeは通常のWIを全部割り当てた後、リセット時点の見込みが95%未満なら選ぶ。
  当たらなければ、`source`が`surplus-improvement`のWIは未着手のまま残し、`low`のWIは通常どおり「次の割り当て」で割り当てる。
- 通常のWIと別の新しい`--lane`を、`atk lane create`に`--subscription-only <claude|codex>`を付けて作り、担当をそのレーンの`cwd`で起動する。
  通常のレーンが埋まっていても作る。
- 着手済みの余り枠のWIが製品の枠切れで止まったら、ほかの製品（ClaudeかCodex）で仕上げる。
  止まった時だけでなく、元の枠のリセットを待つ間も、別の製品が上の条件で余るようになったら、新しい改善の仕事より先に次を行う。
  余る製品がなければ、作業ツリーと成果を残して待つ。
  1. 担当か、担当が起動した子が枠の回復を待って残っていれば、全部を`atk agents kill`で止める。
  2. 元の枠を待つ冷却期限を`atk wi edit <WI> --cooldown-until ''`で外す。
  3. 同じ`--lane`と`--wi`で、`atk lane create`に`--subscription-only <余る製品>`を付けて実行する。
  4. 同じ`所有登録`と前任の引き継ぎ記録を渡して、新しいレーン担当を起動する（前任への追送と`--handoff-from`は、元の製品に固定されているため使わない）。

  替えた製品の枠が続く間は、元の枠が戻っても替え直さない。
  替えた製品も枠切れになったら、余る製品（元の製品を含む）へ同じ手順で替える。

## レーンの準備

- 割り当ては`atk lane create`の`--wi`で登録し、変える時は同じ`--lane`で、残す全件と足すWIを指定し直す。
- 別のレーンへ移すのは、担当が実装を始めていないWIだけとし、元のレーンから外してから足す。
  元のレーンが空になる時は、元のレーンの作業ツリーで、`git log <統合先ブランチ>..HEAD`と`git status --short`の両方が空であることを確かめてから、`atk lane delete --lane <元のレーン> --discard`で回収する（`--discard`は成果を捨てる）。
  出力があれば移さない。
- 作る前に、対象リポジトリの開発手順で、開始時の基点と公開CIの条件を確かめる。
- 着手順を左右する期限などは、割り当てる前にWI本文に残す。
- `atk lane create`の結果で、始まったWIと担当への通知の結果を確かめる。
  出力の`not_started_wis`は、示された理由が解けるまで着手させず、`dropped_wis`は担当に渡さない。
  通知が届かなかった時や担当の有無が分からない時は、担当の状態を確かめ、始まったWIを伝え直すか担当を起動する。
  到達が未確認なら、出力の案内に従って受領を確かめ、未配送と分かるまで送り直さない。
  コマンドが中断して結果を失った時は、再実行しても着手済みのWIは通知されないため、所有登録と担当の受領を確かめ、未達のWIだけを伝える。
- WIを足した時は、着手順に影響しないWI外の事情がある時だけ、開始の通知が届いた後に担当へ別の伝言で知らせる。
- 出力の`record_path`を`所有登録`としてレーン担当へ渡す。
  専用worktreeでは共有Git設定やフックを書き換える初期化を避け、検証に要る依存と設定だけをそろえる。
- `方針確認`が未合意のAWIも、通常の`exec`へ渡して方針を確かめさせる。
