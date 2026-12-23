# 巡回の選定とレーン運用

常駐ループにおける候補選定、モデル配分、レーン進行管理の基準を定める。

## 選定

- 割り当ては、`atk wi process-loop candidates --pull`が示す「次の割り当て」に従い、添えられたコマンドをそのまま実行する。
  実行したら表を取り直し、「次の割り当て: なし」になるまで続ける。
  「割り当ての列」は、巡回する全リポジトリの着手できる通常のAWIを`high`・`normal`・`low`の順、同じ段では登録の古い順に並べたもので、依存でつながるWIは1組にしてある。
  順番を選び直さないのは、着手できるのに後から来たWIに追い越され、48時間以上始まらないWIが出ていたためである。
  書き込む範囲の重なりは、同じリポジトリの割り当てをレーンに分ける時の判断にだけ使う。
- 示されたWIを割り当てから外すのは次の3つの時だけとし、外したら表を取り直す。
  - 待つ条件をWIに付ける（先行WI、決まった時刻、`atk wi edit <WI> --recheck`）。
  - 見送りで閉じる（下のツールのWIの基準に当たらない時を含む）。
  - 同じ所を変えている別の場所に任せる（1件につき1回だけ）。
- 「すぐ処置するもの」（回答済みのUWI、マージ用AWI、担当がいない処理中のWI）は、列を待たずに処置する。
  自由記入のある回答済みUWIは、割り当ての前に`agent-toolkit:manage-wi/references/records.md`「回答済みUWIの取り込み」で調べて返事をするかを決める。
- `high`のAWIは、着手できるようになってから1時間以内に担当が動き始めるようにする。
  `agent-toolkit:manage-wi/references/wi-fields.md`「優先度」の条件に当たらなければ、`atk wi edit`で`normal`に戻す。
  確認・観測・連絡だけでコードを変えないものは、レーンの空きと件数のまとめを待たず、レーンの外の担当に渡す。
  担当への依頼に、最初に`atk wi start-processing <WI>`で所有を引き継ぐことを書く（引き継がないと、担当が動いていないと毎回知らされる）。
  コードを変えるものは、追加を受けられるレーンか次に空くレーンに、最初に入れる。
- ツールのWI（`agent-toolkit:draft-wi/SKILL.md`「作業中の不具合の登録区分」）は、レーンに入れる前に同じ節の基準で見て、直す費用より損失が大きいものだけをレーンに入れる。
  当たらないものは、理由を書いて`atk wi reject`で閉じる。
  実装を始めたものは続ける。
- 〔変〕は本文だけでなく先行の状態による区別の変化も示すので、前の判断を見直す。
- 候補の取得の失敗を候補0件と誤認しない。
  個別確認は`atk wi list --jsonl --state=processable --selection-candidates --target-repo=<絶対パス> --target-branch=auto --pull`を使う。
  語句検索は`atk wi grep --state=processable <語>`を使う。
- 別の場所のprocess-loopが同じ所を変えていれば、そちらのレーンに任せてよい。
  割り当てる前に、処理中のWIの表題と所有者を`atk wi list --state=processing --target-repo=<作業ツリー> --skip-pull --no-jsonl`で読む。
  候補と同じ機能・画面・ファイルを変えるWIの`owner`が別の場所の`process_loop`か`delegate`で、自分の場所に重なるレーンがなければ、`judgment selection`の判断を`別の場所に任せる: <場所>`で始めて記録する。
  そのWIは割り当ての列から外れ、次のキューの再判定で列に戻る。
  相手の場所が稼働中と`atk wi process-loop status`で確かめられない時（停止・応答なし）と、処理中の一覧を読めない時は、任せずに割り当てる。
  待たせるより、後で競合を直す方が損失が小さいためである。
  `conversation`・`user`が持つWIと、`cooldown_until`のある観測待ちのWIは重なりに数えない。
  `high`のAWI、処理中の先行のレーンへ足すWI、「すぐ処置するもの」は任せられない（記録が断られる）。
  任せるのを1回に限るのは、重なりを理由に待たせ続けると、多くと重なるWIほど順番が来ないためである。
- 選定結果は`atk wi process-loop judgment selection --file <JSON>`でまとめて記録し、外部条件待ちの再確認設定には`atk wi edit <WI> --recheck`を使う。
- 改善受付の未処置分は`atk run-script improvement-intake -- list --undecided`で確認する。
  処置は`atk run-script improvement-intake -- decide --id <受付ID> --status <区分> --reason <根拠>`で記録する。
  製品の改善点は、既存のWIとの重複を確かめてAWIにする。
  ツールの改善点は、ツールのWIの基準に当たるものだけをAWIにし、ほかは`--status discarded`で閉じる。
  ペース保護を理由に保留にしない。
  保留（`--status waiting`）にする時は、見直しの時機を失わないよう`--review-at`か`--review-event`を付ける。

## レーンの進め方

- 各turnでは`atk wi process-loop status --local`と`atk wi process-loop snapshot`で実績・滞留工程を確認し、律速になっている工程（レビュー待ち・統合待ち・公開待ち）を優先して解消する。
  放置されたWI（「目的関数」）が示されたら、同じturnで担当を付けるか、付けない理由に応じてWIに待つ条件を付けるか閉じる。
  2か所以上で動く時、処理中のWIの放置は持っている場所に、未着手のWIの放置は公開担当の場所に届く。
  止まっているレーンがあれば、そのレーンの工程別の所要と待ちから原因を特定する。
  採用の件数が少ないことは、原因分析・伝言・起票の理由にしない。
  原因分析と起票は、どの場所も自分のレーンについてだけ行い、起票の前に既存のWIと重ならないか確かめる。
  対処しても止まるなら`agent-basics:bugfix`で分析し直す。
- 通常のAWIを複数まとめるときは、レーン担当（`exec`）を起動する。
  `atk run-script lane-run -- --record <所有登録>`を使えるのは全件がマージ用のとき（`--model`なし）か、通常1件のとき（`--model`を指定）に限る。
  通常1件の`lane-run`は統合できる場所（そのリポジトリの公開担当の場所）に限る。
  ほかの場所では始める前に断るので、`exec`で起動し、レーン担当がレビューの後に自分で`atk lane handoff`で渡す。
  方針確認の対象（`agent-toolkit:draft-wi/references/awi-specification.md`「方針確認の印」）で未合意のAWIは`lane-run`を使わず`exec`へ渡し、`agent-toolkit:process-wi/references/lane.md`「着手と詳細化」で合意を確かめる。
  `kind: bug`の通常のAWIも、`lane-run`のレビューは困りごとが残る経路を追わず、モデルも`review_models`に従わないため、`lane-run`を使わず`exec`へ渡す。
  ユーザーコメントのある通常のAWIも、`lane-run`の担当には是正の原因と再発防止を調べる手順が届かないため、`exec`へ渡す。
  常駐・定期の仕組みを新しく足すか、仕組みが動く数・場所・主体を変える通常のAWIも、`lane-run`の担当には`agent-toolkit:implement/SKILL.md`「手戻りの大きい判断の事前確認」の案を見せない洗い出しが届かないため、`lane-run`を使わず`exec`へ渡す。
  定期追従のAWI（`source: periodic-followup`）も`lane-run`を使わず`exec`へ渡す。
  完成条件が求める確認記録の保存先が、`lane-run`の実装担当には変更できない作業ツリーの外（private-notes）にあるためである。
  起動の`固有指示`に、`followup-procedure.md`に従い、作業の前に確認記録を読み、全項目の判定を`atk run-script followup-record`で保存して同期するまでが担当の範囲だと書く。
  担当が`followup-record`の読み取りか保存の失敗を報告した時は、オーケストレーターが記録を読んで渡し、返った判定を自分で保存・同期してから統合へ進ませる。
- Claudeの週次枠のペース保護が働く間も、待たせるのは新しい作業だけとし、着手済みの作業の仕上げは解除を待たずに起動する。
  取り込み待ちのマージ用AWI、統合待ちのレーン、公開は仕上げに当たる。
  `high`のAWIは新しい作業でも待たせず、Claude以外の候補があればそれで、なければ仕上げと同じ指定で始める。
  起動には`claude_quota_override="<理由>"`（`lane-run`では`--quota-override <理由>`）を付ける。
  基準は`agent-toolkit:delegate/SKILL.md`「利用枠の配分」にあり、枠の上限に達した時はこの指定でも起動できない。
- レーン担当の終了時とキューの再判定時は、未割当の候補がなくても、一部を統合したレーンを含めて残りのWIを確認する。
  `atk lane delete --list --summary`が示す処理中のWIを、`atk agents list`の担当の状態、WIの所有者と再開記録に照らす。
  稼働中や引き継ぎ中の担当がいるWIは、その担当に任せる。
  担当の不在を確認したら、今進められるWIは元のレーンで再開を手配する。
  先行待ちや公開後の観測などで待つWIは、再開する担当と条件を記録する。
  両方が決まっていればその担当に任せる。
- 担当の状態が分からない時は、二重起動やリースの誤解除を防ぐため、所有者の稼働を確かめるまで割り当てとリースを保つ。
  孤立した作業リースを回収する必要がある時だけ、実プロセスの不在を確認した上で`atk wi return-to-inbox <WI> --force-lease <理由>`で解放する。

- キューの再判定が届くたびに、`atk config usage`で利用枠の残りと工程別の候補を前回の割り当て時と比べる。
  交代直後などで前回値が分からなければ、現在の枠と候補で見直す。
  前回値がない、枠が戻った、候補のエンジンが変わった、のいずれかなら同じturnで`lane_reason`のうち枠の都合の部分だけを消すか書き直し、残りの段取りは保つ。
  枠が足りない間も、始められる分はWIを選び直さず「次の割り当て」から始める。
  枠の都合はWIごとに書かず`lane_reason`に一度だけ書く。
- `agent-toolkit:draft-wi/SKILL.md`「作業中の不具合の登録区分」の登録の区分3に当たる不具合だけは、判断を`low`で始める。
  記録と同時にWIの`priority`が`low`になる。
  変わらなかった理由が返ったら確認し、ユーザー由来や機能追加を自動で`low`にしない。
  後から操作の負担や損失が分かったら、`atk wi edit`で`priority: normal`に戻す。
