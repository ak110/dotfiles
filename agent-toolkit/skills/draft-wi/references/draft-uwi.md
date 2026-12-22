# UWIの本文の書式と事前判定

ユーザーが他ファイルを開かずに回答でき、同一スレッドで往復できるUWI書式と、自律モードでの質問保存前判定を示す。

## 構成

- **報告・通知UWI**: 報告は`--question-type=post-approval --body-file`、回答不要の通知は`--question-type=report --body-file`で1行目を`# 報告: <要点>`として保存する。
- **質問UWI**: `atk wi add --type=uwi --question-file <JSON絶対パス> --source=<source>`で1問1件のJSON（`question`・2択以上の`choices`・`[出所: ...]`付きの`reason`・`verification`・任意の`body`）を渡す。
- **スレッドでの往復**: 追加確認は`atk wi reply <UWI> --question-file`、連絡は`atk wi reply <UWI> --body-file`を使う。
  完了時は`atk wi adopt <UWI> --reply "<一言>" --answer-dispositions <JSON>`で閉じる。
  ユーザーの質問への答えは`atk wi reply`で返し、閉じる時機は`agent-toolkit:manage-wi/references/records.md`「回答後の状態遷移」に従う。

## 載せる情報

選択肢で決めるのは問いで尋ねたことだけにする。
別の要求を取りやめる判断や、未達のまま閉じる判断を選択肢の説明に混ぜない。

- `question`: 疑問文で書く。
  方針確認では、エージェントが決めた方針を1つだけ示し、追加提案を受ける。
  本文で推奨していても、技術案の選択や内部作業の起票判断をユーザーに求めない。
  ユーザーが決める事項（目的・要件・選好・認可）を尋ねるときは、その事項を1文で直接問う。
本書や他の手順が挙げる書く内容は、書き出しを決めた段落と行（`GLATasks:`など）を除き、漏れがないかを見直すための観点である。
項目の順に埋めず、当てはまらない項目は書かず、事情を知らない人に伝わる順と言葉で書く。
問いで何をどうするかの結論を示し、本文では、その判断の分かれ目になった理由を書く。
投稿などの資料をもとにした方針では、ユーザーが中身を覚えていない前提で、本文の最初に何の話かを短く示す。
調べた数値や変えないものの列挙は、結論を左右するものだけを残し、残りは添付する調査の記録に置く。
保存の前に問いと本文だけを読み直し、何をなぜどうするのかを一言で言い直せなければ、説明を足さずに書き直す。
WIの経緯（`atk wi show <WI> --history`）に残る別のセッションでのユーザーの決定も既決として扱う。
そのWIを名指しした決定は、それを含む一群への完了依頼より優先し、どちらが今の意向かを聞き直さない。
後からそのWIの再開を指示された場合は、再開の指示に従う。

判断・操作に必要な背景・推奨案・影響比較・停止条件だけに限定し、内部調査ログは載せず、Git管理外の秘匿値は値を伏せて所在と種類だけを書く。

## ユーザーへ操作を依頼する場合

エージェント自身が実行・確認できる操作をユーザーへ転嫁せず、ユーザー固有の秘密値入力・専用環境操作・認可だけに限定する。
端末操作を依頼する時はそのまま貼り付けて実行できるコマンドと期待出力を添える。

## 自律モードの質問を保存する前に

```text
起動対象: uwi-question-review.subagent.md
```

GLATasksの取り込みで方針を確かめるUWIは、AWIを作る前の確認をユーザーが指定しているため、この役割を起動せず、`status: ask_user`とその旨の`reason`を書いて保存する。

### 入力

<!-- input-contract:uwi-question-review:start -->
<!-- 生成元: skills/delegate/roles/uwi-question-review.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
委譲元のコンテキスト圧迫を防ぐため起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。

- 必須入力名: `質問原稿`、`根拠の所在`

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。
  - コンテキストの重複消費を防ぐため再依頼は変更差分だけを`prompt`で送り、初回の入力は再掲しない。

<!-- input-contract:uwi-question-review:end -->

- `質問原稿`: 保存予定の質問JSONの絶対パス。
- `根拠の所在`: 前提となる操作・制約・認可の参照箇所。
  人間由来のAWIの一部を見送るときは、求められた成果と内部手段を分ける。
  成果を保ったまま内部手順・規範の整理や検証規模だけを変えるなら、質問せずにQCDで決めて報告する。

<!-- return-contract:uwi-question-review:start -->
<!-- 生成元: skills/delegate/roles/uwi-question-review.subagent.md「出力」。手動編集しない。 -->
### 質問の事前判定の返却契約

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従い、次のいずれかの形式のみを返す。

```text
判定: ask_user
理由: <ユーザーにしかできない決定・操作、外部仕様の認識合わせ、または明示された一案の方針確認が必要な理由と根拠>
```

```text
判定: agent_decides
理由: <起草者が判断する事項と根拠>
```

```text
判定: rewrite
理由: <画面だけでは分からないことと、足すか書き直す箇所>
```
<!-- return-contract:uwi-question-review:end -->

`process-wi`・`process-loop`・`atk run-skill`で新規質問UWIを保存する前は、GLATasksの方針確認を除いて質問ごとに`uwi-question-review`を起動する。
認可の状態が違う対象（ホストや操作）は、起動の前に別の質問へ分ける。
まとめて判定すると、認可済みの対象まで`ask_user`になるためである。
認可済みの操作は尋ねずに自分で実行する。
返った判定に応じて次を行う。

- `ask_user`: 質問JSONの`frontmatter`に`"question_review": {"session": "<判定担当のsession_id>"}`を書いて保存する。
  判定と理由は`atk`が担当のセッションの記録から取り込むため、自分では書かない。
- `agent_decides`: 保存せず、理由に沿って自分で決める。
- `rewrite`: 理由が示す箇所を直し、同じ担当へ`send_message`で直した原稿の判定を頼む。

`question_review`は判定した原稿にだけ書く。
判定の後に質問・対象・選択肢を変えた時は、変えた質問ごとに判定し直す（1件を分けた時は、分けた質問の全部）。
担当を起動できない時は必須の問いだけ、`question_review`に`status: unavailable`と、`reason`に起動できない理由を書いて保存する。

報告の「要判断」の項目は、質問の原稿ではなく判断の材料として扱う。
先に`agent-toolkit:confirm-with-user/SKILL.md`「確認要否の判定」で分け、自分で決められるものは決めて進める。
