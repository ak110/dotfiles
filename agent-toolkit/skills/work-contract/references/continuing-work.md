# 作業の引き継ぎと復元

## 統合の例

- 推奨案Aに指摘X・Y・ZZが出た場合: 案Aの有効な利点と指摘X・Y・ZZを同じ要求の集合へ統合し、全体の流れと波及を確かめて、案Aの維持・修正・代替案への切り替えを全体への適合で比べる。
- 要件が`A-b`から`c`、さらに`c'`へ訂正された場合: 要求Aの一部を`c'`へ更新し、要求Aの残る工程へ戻って、要求A全体の完成条件で検収する。
- 状況照会だけの入力の場合: 要求の集合を変えず、応答の後は元の未完了の作業へ戻る。

## 原本から戻せない再開情報の例

照会できない未回収の実行ID、まだ参照のないGit管理外の成果物や未commitの作業の所在、未保存の判断・再開条件。

## 会話の少量取得

```sh
atk run-script session-review-prepare -- --transcript <記録の絶対パス> --conversation-only --conversation-window --conversation-recent 30
```

対象の記録は、同じコマンドの`--transcript`、`--codex-thread-id`、`--opencode-session-id`、`--agents-session-id`から選ぶ。
`--agents-session-id`は`agents_server`が起動した委譲先の`session_id`を受け取り、session登録簿から実行エンジン（Claude、Codex、OpenCode、Antigravity）とセッション記録を解決する。
登録や記録を一意に解決できない場合は非0で終わり、所在を確かめる操作を示す。

- `--conversation-record <記録ID>`: 表示する担当の記録を選ぶ（複数指定できる）。
- `--conversation-since <ISO8601>`・`--conversation-until <ISO8601>`: timezone付きの日時で期間を選ぶ。
- `--conversation-recent <正整数>`: 選んだ範囲の既知の時刻から直近の件数を選ぶ。
- `--conversation-after <非負整数>`: 表示が返した位置より後を取得する（既存の`--after <scope JSON>`が定める振り返り対象の差分とは別）。
- `--conversation-max-bytes <正整数>`: 少量文書全体のUTF-8の予算を指定する（省略時は16000バイト）。
- `--conversation-digest`: 指定した会話の発話と、委譲先の会話では委譲元から受けた依頼を、話者と本文で示す。
  会話圧縮後の復元通知が使う形式である。
  委譲先の結果と他のセッションからの連絡は、届いた位置に「到着」の行で担当・状態・記録位置と本文の冒頭を示す。
  最後のエージェント発話より後のツール呼び出しは、末尾に直近の一定数まで種類と対象を示す。
  それ以外のツール呼び出しと、発話の記録位置・時刻は省く。
  各印は次のユーザー発話までの記録を示し、全論点への回答を保証しない。
  ユーザー発話と委譲元の依頼は全文を示し、文書全体が上限を超える場合だけ長いものから中ほどを省いて、省いた字数を行内に示す。
  `--conversation-window`とは併用せず、上限は`--conversation-max-bytes`で指定する（省略時は30000バイト）。

会話専用取得は全量bundleを作らず、表示と原本の範囲・由来・未確認の情報を保存する。
