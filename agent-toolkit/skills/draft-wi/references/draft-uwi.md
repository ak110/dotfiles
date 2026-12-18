# UWIの本文の書式と事前判定

ユーザーが他のファイルを開かずに判断・回答でき、異論や追加質問にも同一スレッド内で往復できるUWI書式と、自律モードの事前判定契約を示す。
起草・保存工程は`agent-toolkit:draft-wi/SKILL.md`、検収は`agent-toolkit:review-wi-draft/SKILL.md`を参照する。

## UWI本文の書式

### 構成

- **報告用UWIと通知**: 報告用UWIは`--question-type=post-approval --body-file`、回答不要の通知は`--question-type=report --body-file`で1行目を`# 報告: <一覧で識別できる要点>`として保存する。
  `post-approval`には`atk`が固定の問いと2択を付与するため本文への重複記載は省き、通知はユーザー確認まで`inbox`に保つ（返信時のみ`start-processing`→返事/聞き直し→`return-to-inbox`で対応する）。
- **質問UWIのJSON入力**: `atk wi add --type=uwi --question-file <JSON絶対パス> --source=<source>`（`--body-file`との併用はエラーとなる）で次のJSONを渡す。

```json
{
  "question": "一覧を日付順と名前順のどちらで並べますか？",
  "choices": [
    {"label": "日付順", "description": "新しく追加した項目が先頭に来る。"},
    {"label": "名前順", "description": "似た名前の項目が隣り合う。"}
  ],
  "reason": "[出所: なし] どちらの並びも機能と試験を満たすが、普段の使い方に合う順は試験では判定できない。",
  "verification": "不要（選好を尋ねる問いで、環境の状態を確かめずに答えられる）",
  "body": "問いの背景（省略可）"
}
```

- `question`は1問1件の疑問文1文、`choices`は2つ以上の`label`と結果`description`（事後承認`question_type: "post-approval"`時は省略）とする。
- `reason`は先頭`[出所: なし]`または`[出所: ユーザー要件: <所在と変更点>]`にユーザー固有理由と代替不成立観測を続け、`verification`は環境確認コマンドと出力（不要時は`不要（<理由>）`）、`body`は見出しなしの背景（自律作業では作業名と対象WI名・表題要旨を明記）とする。
- 既決事実・採用済みWIを先に確認し、独立な問いは別UWI・連動する問いは組合せ1問とし、実在する選定条件の裏付けがある選択肢だけで構成する。

### スレッドでの往復

UWIはスレッド形式で保存され、ユーザーの投稿は質問だけでも回答扱いとなって依存AWIの待ちを解くため、状態に応じて次の3操作を使い分ける（投稿本文は見出しなしの会話文とし、1件目置換の`atk wi edit --body-file`は後続投稿ゼロの報告差し替えだけに限定する）。

- **聞き直し**: 判断をまだ待つ時は`atk wi reply <UWI> --question-file <JSON絶対パス>`（`question`・`choices`・`reason`・`verification`・`body`のみ）で投稿して回答待ちへ戻し、新問いへの新しい回答を承認の基準とする。
- **返事**: 判断確定後の質問回答や待機不要の経過連絡は`atk wi reply <UWI> --body-file <本文絶対パス>`で投稿する（現在の回答待ち・回答済み状態を保つ）。
  以前の説明を訂正するときはその発言を短く引用して正しい内容を同スレッドで返し、問いや承認範囲も変わるときは訂正を背景に添えて聞き直す。
- **閉じる**: `atk wi adopt <UWI> --reply "<最後の一言>"`（または`reject`、旧形式UWIのみ`--note`）に`--answer-dispositions`を添えて閉じる。
  スレッド状態の判定仕様は`agent-toolkit:manage-wi/references/answer-transitions.md`「スレッド形式の判定と通知」に従う。

### 載せる情報

回答・是正依頼・結果把握・操作実行に役立つ理由・推奨・結果・停止条件だけに限定し、内部再開手順・調査経過・手動取消コマンドは省く（段落区切りは見出しでなく`成果:`等の書き出しで表す）。
事実は一次資料と観測で裏付け（推測判断は限界を示して是正推奨、未確認環境状態は未確認と明記）、Git管理外秘匿値は値を伏せて所在と種類だけを示す。

### ユーザーへ操作を依頼する場合

エージェントが到達可能かつ認可済みの操作や実施済み・到達可能環境で代替判定できる確認をユーザーへ転嫁する害を防ぐため、依頼は「ユーザーしか持たない値・操作結果」または「エージェント実施案への認可」だけに限定する（環境確認の質問も同じ基準で振り分ける）。
元WI完成条件の観測依頼では現行本文と自己観測の不足から必須結果だけをまとめて返信で回収できる形にする。
端末操作を求める場合は差し替え不要でそのまま貼り付けて実行できる環境別コマンドと期待出力を`body`・`verification`へ書き、返信は必要な結果だけを求める。

### 承認型ごとの内容

- **事前承認型**: 解釈相違やユーザー固有情報・各案の対外影響・推奨案・待機元項目名と範囲を書き分け、技術判断はUWIへ送らず自ら確定する。
- **事後承認型**: 回答を待たずに元作業を続け、対応内容・根拠・対外影響・未確認範囲と末尾の「`問題がある`選択時の是正記入案内1文」を書く（`## ユーザーコメント`質問への回答時は発生原因・変更内容・再発防止策を問いの語彙に合わせて直接答える）。

## 自律モードの質問を保存する前に

```text
起動対象: uwi-question-review.subagent.md
```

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

- `質問原稿`: これから保存するUTF-8原稿の絶対パス。
- `根拠の所在`: 前提となる操作・制約・認可の参照箇所。

<!-- return-contract:uwi-question-review:start -->
<!-- 生成元: skills/delegate/roles/uwi-question-review.subagent.md「出力」。手動編集しない。 -->
### 質問の事前判定の返却契約

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従い、次のどちらかの形式のみを返す。

```text
判定: ask_user
理由: <ユーザーにしか決められない事項またはユーザーだけが行える未実施の操作と根拠>
```

```text
判定: agent_decides
理由: <起草者が判断する事項と根拠>
```
<!-- return-contract:uwi-question-review:end -->

### 起動と検収

`process-wi`・`process-loop`（オーケストレーターと配下担当）・`atk run-skill`が新規の質問UWIを保存する前は、技術判断の質問化を防ぐため`uwi-question-review`を1回起動して`質問原稿`と`根拠の所在`を渡す（報告・事後承認・既存質問への返信には不要）。
`agent_decides`返却時はUWIを保存せず起草者が既存認可内で決めて「自ら確定した判断」へ記し、`ask_user`返却時のみ`frontmatter.question_review`へ`status: ask_user`と`reason`を入れて保存する。
起動不能時は`confirm-with-user`必須の問いだけ`status: unavailable`と理由を記して保存し、権限拒否の迂回や操作認可の代用には使わない。
