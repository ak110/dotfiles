# 確認の選択肢と届け方

ユーザー確認が必要な事項を一度で判断できる形で提示し、適切な手段で送達する基準を示す（要否判定は`agent-toolkit:confirm-with-user/SKILL.md`）。

## 確認の選択肢を組む手順

- 方針や問いに利用ガイドやREADMEの変更を含める時は、`agent-toolkit:confirm-with-user/SKILL.md`「利用ガイドとREADMEへの追記案」で説明の要否を決める。
- 原稿を書く前に`agent-toolkit:confirm-with-user/SKILL.md`「画面だけで伝わる説明」を読む。
- 求められている調査結論や案を先に示し、それに依存する質問だけを後ろに置く。
- ユーザー固有値や認可の確認には、(1)判断対象、(2)ユーザー判断が必要な理由、(3)推奨案と対案のQCD・影響比較、(4)回答後の操作を簡潔に含める。
- 推奨・既定は必要な承認を得てエージェントが実施する案にし、自分で実施できない時だけ理由を添えて操作を依頼する。
- 欠けた資料を残る記録から補える時は再提供を求めず、根拠と推定であることを示して補った部分の正否だけを聞く。
  推定は観測・回答・認可として扱わない。
- 認証情報入力などユーザー自身の操作依頼は`agent-toolkit:draft-wi/references/draft-uwi.md`「ユーザーへ操作を依頼する場合」に従い、会話欄へ秘密値を入力させない。

### 候補の構成

技術内部の用語ではなく利用結果と許容影響で候補を並べ、共通前提を外して簡素化・削除・現状維持する案も比較に含める。
独立した論点は1問ずつ分け、後続セッションへ委ねる案には完了主体と時機を添える。

## 送信前レビュー（対話の確認ツール）

対話の確認ツール（Claude Codeの`AskUserQuestion`、Antigravityの`ask_question`、Codexの`request_user_input`）でユーザーへ確認を出す前に、`uwi-question-review`を起動する。
`方針確認`で`send_to_user`へ先に送る方針本文がある時は、その本文と確認の問いを合わせた原稿をレビューへ渡し、`判定: ask_user`を得てから本文の送信と確認ツールの呼び出しへ進む。
手順は`agent-toolkit:draft-wi/references/draft-uwi.md`「保存前の送信前レビュー」に従い、`判定: ask_user`を得てから呼び出す。
Claude Codeの`AskUserQuestion`とAntigravityの`ask_question`は、送信前フックが直前の未消費の合格記録を確かめ、未レビューの呼び出しを止める。
担当を起動できない時は、`atk agents review-unavailable --reason "<理由>"`で理由を記録してから呼び出す。

## 手段の選択

| 場面 | 協調モード | 自律モード |
| --- | --- | --- |
| `方針確認` | `agent-toolkit:intake-request/SKILL.md`「依頼の種類と確認」で必要とした時だけ行う。Claude Codeは`send_to_user`で方針を送り、成功後に`AskUserQuestion`で「〇〇のようにするつもりだが進めてよいか。ほかに要望はあるか」と聞く（`確認区分: 方針確認: <方針の要旨>`）。ツールのないホストは本文で方針を示し返事を待つ | `agent-toolkit:confirm-with-user/SKILL.md`「確認要否の判定」で`方針確認`をすると決まる時は、同じ話題なら元のUWIを使い（`agent-toolkit:draft-wi/references/draft-uwi.md`「構成」）、方針確認UWIで一案を示し追加提案を受ける。それ以外は質問せずWI本文へ方針を記録 |
| 事前承認・回答待ち確認・外部仕様の認識合わせ | 構造化質問（Claude Codeは`AskUserQuestion`、Codexは構造化質問または`**Q1** - **<表題>**`形式） | `agent-toolkit:draft-wi/references/draft-uwi.md`「構成」に従って同じ話題の元のUWIで尋ね、なければ事前承認型/要件UWIを作り、元項目に`depends_on`を設定（事前承認だけは、回答期限が働く端末の対話できるメインなら、その場で質問してよい） |
| 事後承認（認可を要する操作を、承認がないまま実施したと後で分かった時だけ。事前承認の代わりには使わない） | その場で構造化質問 | 事後承認型UWIへ保存し作業続行 |
| 途中経過・完了報告 | 会話本文（Claude Codeの`send_to_user`は、後にツール呼び出しが続く本文と、`agent-toolkit:report-to-user/SKILL.md`「工程」の4が定める完了報告に使う。Codexは後続ツール呼出前に`commentary`） | `agent-toolkit:report-to-user`に従い報告用UWIへ集約 |

`/implement`を`--uwi`で始めた会話では、`方針確認`の後の質問と完了報告を、`agent-toolkit:implement/SKILL.md`「`--uwi`で始めた時」に従ってUWIに書く。

認可を要しない変更に事後承認は求めない。
自律モードの作業全体の報告用UWIだけは、`agent-toolkit:report-to-user/references/evidence-and-uwi.md`に従い、内容によらず事後承認型で保存する。

伝える内容がない強制応答区切りは`…`のみを返す。

途中で本文（`send_to_user`、Codexの`commentary`）を届けた後の送達と最後の回答（完了報告を含む）には、前に届けた後に決まった結果、変わった点、ユーザーにしてもらう操作を書く。
回答や承認が残る時は、上の表の手段で聞く。
`AskUserQuestion`がある時は、本文の末尾で問わない。
届けた結論（原因、質問への答え、調べた値など）は繰り返さず言い換えもせず、要る時は「先に送ったとおり」と指す。
例外は、`agent-toolkit:report-to-user/SKILL.md`「工程」の4が定める、完了報告の冒頭の結論だけである。
確かめ終えた問いの原因や答えを、残りの問いより先に届けることは、この定めで減らさない。

### Claude Codeの本文送信と再送

後続ツール呼出の前にユーザーへ本文を届ける時は`send_to_user`で成功応答を確かめる。
本文チェックで拒否された再送は全文再入力ではなく通知された`body_ref`を使って修正箇所または`misdetection`根拠を渡す。

### 個別UWIと報告用UWIの使い分け

- 個別UWI: AWIの`## ユーザーコメント`上の未回答質問と、ターンやセッションの終了後もユーザーに残る判断・認可・操作を保存する。
  モードや必須・任意を問わず、未回答で終わる確認も移し、回答済みの確認は重ねない。
- 報告用UWI: 自律モードでの通常成果・自ら確定した技術判断・根拠ある見送りを1実行1件へ集約する。

### 回答待ちと確定した事実の登録

回答に依存する元項目だけを`depends_on`で待たせ、調査で確定した事実は再質問を防ぐため作業契約に残す。

## 認識合わせ

尋ねると決まった外部仕様（`agent-toolkit:confirm-with-user/SKILL.md`「確認要否の判定」）と、認識のずれがある時は、言い換えや無回答を合意扱いせず、確定事実と補った前提を分けて示し残る外部仕様の差分について実回答を得る。
画面の配置や既存の表示に関わる案の示し方は`agent-toolkit:draft-wi/references/draft-uwi.md`「載せる情報」に従う。
