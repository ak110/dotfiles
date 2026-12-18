# 作業の引き継ぎと復元

守る結果: 追加入力の統合判断と会話の少量取得オプションを一貫させ、全量bundle生成なしに必要な発話範囲を取り出す。

## 統合の例

- 推奨案Aに指摘X・Y・ZZが出た場合: 案Aの利点と指摘X・Y・ZZを同一要求集合へ統合し、波及を確かめて案Aの維持・修正・代替案切替を全体適合で比べる。
- 要件が`A-b`から`c`、さらに`c'`へ訂正された場合: 要求Aの該当部を`c'`へ更新して残工程へ戻り、要求A全体の完成条件で検収する。
- 状況照会だけの入力の場合: 要求集合を変えず、応答後に元の未完了作業へ戻る。

## 会話の少量取得

```sh
atk run-script session-review-prepare -- --transcript <記録の絶対パス> --conversation-only --conversation-window --conversation-recent 30
```

対象記録は`--transcript`・`--codex-thread-id`・`--opencode-session-id`・`--agents-session-id`（session登録簿から全エンジンの記録を解決）から選び、一意解決不能時は非0で所在確認操作を示す。

- `--conversation-record <記録ID>`: 表示する担当記録を選ぶ（複数指定可）。
- `--conversation-since <ISO8601>`・`--conversation-until <ISO8601>`: タイムゾーン付き日時で期間を選ぶ。
- `--conversation-recent <正整数>`: 既知時刻レコードから直近件数を選ぶ。
- `--conversation-after <非負整数>`: 表示が返した位置より後を取得する（振り返り差分用の`--after <scope JSON>`とは別）。
- `--conversation-max-bytes <正整数>`: 少量文書全体のUTF-8上限を指定する（省略時16000バイト）。
- `--conversation-digest`: 発話と委譲元依頼を話者・本文で示し、委譲結果や他セッション連絡は`到着`行、最終発話後の直近ツール呼出は末尾要約で示す。
  圧縮後復元通知の形式であり、上限超の長文だけ中ほどを省略する（`--conversation-window`とは併用せず省略時上限30000バイト）。

会話専用取得は全量bundleを作らず、表示と原本の範囲・由来・未確認情報を保存する。
