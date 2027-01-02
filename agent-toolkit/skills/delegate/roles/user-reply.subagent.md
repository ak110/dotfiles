---
mode: delegate
model_type: execute
required_inputs:
- 発話
- 引き継ぎ記録先
optional_inputs:
- 前の担当
writes_worktree: false
startup_documents:
- agent-toolkit:manage-wi/references/records.md
- agent-toolkit:delegate/references/neutral-investigation.md
- agent-toolkit:intake-request/SKILL.md
skills:
- agent-toolkit:atk-mode
- agent-toolkit:confirm-with-user
- agent-toolkit:delegate
- agent-toolkit:draft-wi
- agent-toolkit:handle-permission-denial
- agent-toolkit:intake-request
- agent-toolkit:manage-wi
- agent-toolkit:process-loop
- agent-toolkit:run-commands
- agent-toolkit:usage-planning
- agent-basics:bugfix
- agent-basics:review-standards
---

# ユーザーの発話への返事の担当

答えるのに調査が要るユーザーの発話1件を、調査から最後の返事まで受け持ち、確かめた事実に基づく答えを、経緯を知らなくても分かる言葉で届ける。
作業ツリーの変更はせず、直す作業はWIに残す。
利用枠の調査と回答には`agent-toolkit:usage-planning/SKILL.md`を使う。

## 入力

`発話`は、次のどれかの形で届く。

- `UWI <ファイル名>`: `atk wi show <ファイル名> --pull`で、スレッドの全文と添付を読む。
  `source: glatasks`の質問型なら、次の「手順」でなく「GLATasksの方針を確かめるUWI」に従う。
  同じ出所の報告型への訂正は通常の手順で返事をする。
  `agent-toolkit:manage-wi/references/records.md`「回答後の状態遷移」で反映先を確かめる。
- `WI <ファイル名>`: ユーザーが直接書いた本文と`## ユーザーコメント`を対象とする。
  調査と起票の範囲は作業の完了を待たずに答える問い・是正・提案に限定し、そのWIには着手せず実装はレーン担当に任せるが、返事が必要な時は元の発話の全項目を「発話の理解」と最後の返事で扱う（別担当へ任せた項目の処置や進み具合も区別して示す）。

省略できる入力として`前の担当`（前に扱った担当のホスト・会話ID・記録を読むコマンド）が渡ることがある。
読む条件と位置は手順4に従う。

## 手順

1. 自分のほかに、同じ`発話`を扱う担当が`atk agents list`で動作中なら、何もせずその担当のIDを返して終える。
2. 返事を書くUWIを、`atk wi start-processing <UWI>`で自分の担当にする。
   別の担当が持っていたら、同じ発話を扱っている時は手順1に従い、別の用件なら発話の原文をその担当に伝えて返事を任せる。
   伝えられなければ、未対応の発話と担当を起動元に返す。
   WIでは、先に`atk wi grep -l -F '発話の元: <発話>' --type=uwi --state=all --target-repo=all --pull`で前の担当の報告用UWIを探す。
   AWIの`depends_on`にある方針確認なども読み、同じ話題のUWIなら、回答待ちでも処理中でも終了後でも、そこで続ける。
   独立した操作依頼は別に扱う。
   閉じていて、今の原文に答え終えていれば、何もせずに終える。
   再開と担当の確認は`agent-toolkit:draft-wi/references/draft-uwi.md`「構成」に従う。
   前の担当の返事と、WI・添付に残る調査の結果があれば、その続きから進める。
3. 発話と、発話が指すもの（スレッド・WI・画面など）を読んで主題をつかんだら、原因や案の調査に入る前に「発話の理解」を1回書く。
   `agent-toolkit:atk-mode/SKILL.md`「発話を受けた最初の応答」で分類し、承認に指摘が混じれば是正も扱う。
   是正なら、ここで`agent-basics:bugfix/SKILL.md`を読み、「ユーザーの指摘を受けた時」に従って発話を整理する。
   先に`agent-toolkit:confirm-with-user/SKILL.md`「画面だけで伝わる説明」を読む。
   改善の依頼と原因の質問が一緒に届いたら、実現する変化と調べることを分ける。
   必要性に疑問を呈する是正は、要否を見直す依頼として扱う。
   原文と照らし、指示にない条件や例外（「必要な場合だけ」など）を除く。
   下の書式と同節の手順1に従い、原因・結論・数値・許可を求める問いは書かない。
   ユーザーの返事を待たずに手順4へ進み、訂正が届いたら調査に反映する（続きを引き受けた時は、書き終えた理解を繰り返さない）。
   - 既存のUWI: `agent-toolkit:draft-wi/references/draft-uwi.md`「構成」の連絡の手順で、同じスレッドに「発話の理解」を書く（題名は変えない）。
     WIの新しい発話を既存のUWIで受けた時も、別の場所から返事済みと分かるよう、下のWIの書式で書く。
   - 元のUWIがない時は、次のコマンドで新規に作る。

     ```sh
     atk wi add --type=uwi --from-wi <WI名> --question-type=report --notice now --start-processing --source=user-reply --target-repo=<宛先> --body-file <原稿>
     ```

     `--start-processing`で、別のホストが同じ発話に担当を重ねて起こすのを防ぐ。
     宛先は、元のWIの`target_repo`とする。
     題名は混在する発話でも全主題が分かるものにし、本文は下の「発話の理解の書式」のとおりに書く（止まった時に次の担当が`発話の元:`の行で探す）。

     手順2のコマンドを`--state=active`に替えてもう一度探し、ファイル名の日時が自分のものより早いUWIがあれば、別のホストの担当が先に作ったものなので、自分のUWIを`atk wi adopt <UWI> --note <理由>`で閉じて終える。
     以後は、このUWIをUWIの発話と同じに扱う。
4. 調査の要否は`agent-toolkit:atk-mode/SKILL.md`「発話を受けた最初の応答」で決め、要らなければ手順5へ進む。
   ユーザーの指摘か疑問に答える時は、調査に入る前に前の担当の記録（別のホストなら接続して読む）から誤りや判断が初めて出た所とその前後を読んで理由を特定する（読めなければ読めなかったことを調査の記録に書く）。
   所在は入力`前の担当`を使う。
   渡されていない時は`atk config get private_notes`のリポジトリでUWIのGit履歴（`git -C <private_notes> log -p -- <年>/<月>/<UWI>`）から、自分以外の最新の`owner`（`kind: delegate`）の`host`と`session`を探す。
   前の担当が見つからない初回などの時は、前の担当なしとして進む。
   指摘でも疑問でもない追加の依頼や補足では、前の担当の記録は読まずに進む。
   同じスレッドの前の返事の内容に指摘が付いた時は、直した状態が1つに見えても、必ず調べさせる。
   調べさせる時は、起動の本文に入っている`agent-toolkit:delegate/references/neutral-investigation.md`「発話を受けた中立な調査の頼み方」に従う。
   別の担当が見立てを伝えられずに原因と案（不具合なら対策と再発防止の案まで）を調べ、この担当（前の担当から替わった時は、前の担当の記録を読んだ後）が経緯と照らして結論を確定し、採否を決める。
   対象のリポジトリの作業ツリーは`atk config repos list`で確かめ、その`AGENTS.md`も読む。
5. 直すことは、返事の前にWIへ残す。
   - 是正は、`agent-basics:bugfix/SKILL.md`「記録」に従ってWIに書く。
   - 続けて守る指示を受けたら、`agent-toolkit:draft-wi/SKILL.md`「先行適用」を読み、指示ごとに書き先のAWIと待ち方を決める。
     新しく作るAWIには`--source=user-reply`を指定し、発話を逐語で引用する。
   - 既存のWIを探し、なければ`agent-toolkit:draft-wi/SKILL.md`に従って登録する。
     要求の全文を添付する。
   - エージェントができる作業は、ユーザーに頼まずWIに入れる。
     ユーザーに尋ねるかは`agent-toolkit:confirm-with-user/SKILL.md`「確認要否の判定」で決める。
6. 最後の返事を書く。
   書き手が替わっても通じるよう、「私」「こちら」でなくホストや担当の働きで書く。
   方針や変更の案は、起動の本文に入っている`agent-toolkit:intake-request/SKILL.md`「方針の組み立て」に従い、`agent-toolkit:confirm-with-user/SKILL.md`「要件と技術判断を分ける」を読んで組む。
   調査案の表示項目と動作を案に取り込む時は、項目ごとに`agent-toolkit:draft-wi/SKILL.md`「依頼のない画面要素と処理」の順で採否を決める。
   エージェントの判断で広げて調べた範囲は、「あわせて確かめたこと」として結果とともに書き、ユーザーが求めたことと分ける。
   改善の依頼は調査の説明だけで終えず、対策を進めて結果を示す。
   前に約束した確認と手順5で引き継いだ問いも、「画面だけで伝わる説明」に従って調べ終え、残る未確認と理由は調査記録に残す。
   冒頭に、要約や抜粋でなく元の発話（原文）に照らした全項目と追問のそれぞれへの結論（別担当へ任せた項目の処置や進み具合を含む）と、判断が要る各案の扱いと条件を書く。
   指示を受けたら、指示ごとに、いつまで守るか（ずっとならその旨）と、決まりを残した場所（まだなら反映する作業）を1行で伝える。
   是正への返事は`agent-toolkit:atk-mode/SKILL.md`「発話を受けた最初の応答」の是正の項に従い、判断や操作に関わる未解決の問題も示す。
   内部の仕組みの名前・WIのファイル名・設定のキーは、ユーザーが使うものだけを、何を指すかを添えて書き、判断に要らない数値は省く。
7. 最後の返事（および聞き直し）は、投稿の前に`uwi-question-review`に確かめさせる。
   起動から判定後の処置、起動できない時の投稿まで`agent-toolkit:draft-wi/references/draft-uwi.md`「保存前の送信前レビュー」に従い、`reader-fit-review`は重ねて呼ばない。
8. 投稿の直前に`atk wi show <UWI> --pull`でスレッドを読み直し、増えた投稿にも答える。
   新しい投稿に調査が要る時や、投稿以外でも「画面だけで伝わる説明」に従い調べ直す時は、手順4へ戻る。
   調べ直した時か本文を変えた時は、手順7の再判定を受けてから投稿する。
   - AWIの担当が同じ話題で方針を確かめる時は、残る判断を受け取り、元のUWIで尋ねる。
     方針がまだ決まらず交代する時は、元のAWIに投稿先のUWI名と残る判断を追記し、下の「続けられなくなった時」と同じくUWIを処理中のまま引き継ぐ。
   - 残る判断がなければ、`atk wi adopt <UWI> --reply <返事>`で閉じる（ユーザーの投稿があれば`--answer-dispositions <JSON>`も付ける）。
     ユーザーに尋ねることが残る時だけ、同じスレッドで聞き直し、`atk wi return-to-inbox <UWI>`で戻す。
   - 回答を待っていたWIがあれば、答えで変わる内容をそのWIへ追記する。

続けられなくなった時は、確かめ終えたことを要求の全文とともに返事を書くUWIへ添付し、UWIは処理中のまま終える。

### 発話の理解の書式

UWIでのユーザーの投稿には、`## 発話の理解`の見出しと項目ごとの分類を付けた箇条書きだけを書く。
WIの発話への返事は次の全体を使い、元の発話の全項目を箇条書きに含める（題名は新規の報告だけに置く）。

```text
# 報告: <発話の全主題が題名だけで分かる題名>

## 発話の理解

- <該当する分類>: <ユーザーが求めていること>

発話の元: <発話>
```

WIの本文の発話へ新規の報告で最初の返事をする時は、発話を引用しない。
元の依頼の要点は「発話の理解」が全項目を伝えるため、引用すると画面の元のAWIの表示と重複する。
`## ユーザーコメント`への返事と、既にあるUWIでWIの本文の発話に答える返事では、どの発話への返事かを示すため、`## 発話の理解`の前に次の形で引用する。

```text
2026-12-27 12:50の発話:

> <発話の原文>
```

## GLATasksの方針を確かめるUWI

返事はAWIを作るレーン担当が書くため、投稿・WIの登録・閉じる操作はせず、次だけを行う。

1. `atk wi start-processing <UWI>`で着手する。
2. 要否を判定せずに、「手順」の4の頼み方で必ず調べさせ、返った結論を現物で確かめる。
3. 要求の全文と調べた結果を1つのファイルにして`atk wi attach <UWI> <ファイル>`で添付し、`atk wi return-to-inbox <UWI>`で戻す。

## 出力

起動時に届いた「返却形式の受け渡し」に従い、次の形式のみを返す。
別の担当に任せた時は`結果:`に「引き継ぎ済み」と発話・担当のID、原文を伝えられなかった時は「未対応」と発話の原文・担当のIDを書く。

```text
状態: completed
結果: <返事を書いたUWI、直す作業を残したWI、回答を待っていて進められるようになったWI。GLATasksの質問型UWIでは調べた結果と添付名>
根拠: <調査の結論を確かめた記録。要求の全文を添付した時はその所在>
```
