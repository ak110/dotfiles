# 助言の依頼と応答

委譲先は担当内で解けない技術的な論点だけを直上の委譲元に相談し、同じ失敗の反復や誤った選択による手戻りを避けて、担当と成果の責任を保ったまま作業を完遂する（原則7）。
委譲元は会話の抜粋から助言か引き取りを選ぶ。

## 依頼する委譲先

起動の本文に`kind="advice-request"`の通知を受けた委譲先だけが依頼できる（通知の有無は`agents_server`が委譲元と委譲先の実モデルの組で決める）。
依頼は、対処を変えても同じ失敗が続く時と、担当範囲の技術判断で複数案の優劣を決めきれず誤ると手戻りが大きい時に限る。
ユーザーの判断、認可・入力・権限の不足（続行できない区分で返す）、調査で確定できる事項、論点の無い承認の求めは、委譲元のコンテキストを費やすため依頼にしない。

1. `agent-toolkit:delegate/references/subagent.md`「確認事項の即時通知」の手段で1件送る（`send_message`は使わない）。
   本文は`助言依頼:`で始め、決めたい事項、試した対処と結果、自分の案を短く書く。
2. 助言に依存しない作業を続け、残りが無ければ`続行できない区分: owner_input`と助言を待つ旨の理由を返してターンを終える。
3. 助言は同じセッションへの新しい入力として届く。
   自分の観測と矛盾すれば、従う前にその観測を委譲元へ返す（原則3）。

## 応答する委譲元

助言依頼は直上の委譲元の`atk agents wait`の`notices`だけに届き、上位へ中継せずに扱う。

1. 委譲先の直近の会話を`atk run-script session-review-prepare -- --agents-session-id <session_id> --conversation-only --conversation-window`で抜粋して読む。
   足りない箇所だけを`atk agents show`などで補う。
   保存先は出力の`conversation_path`、上限は`agent-toolkit:work-contract/references/continuing-work.md`「会話の少量取得」に従う。
2. 助言か巻き取りかを`agent-toolkit:delegate/references/delegation-recovery.md`「継続と新規起動」で選ぶ。
3. 助言は`agents_server`の`send_message`で同じsessionへ送り、結論と根拠に委譲先が持たない事実を添え、矛盾する観測が返れば確かめて改める。

返す報告に含める項目: 決めたい事項、助言の結論と根拠、変えた作業と残る作業。
