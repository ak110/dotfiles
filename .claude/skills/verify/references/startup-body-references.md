# 委譲先の起動本文とhookの案内の参照の確認

組み立て後の起動本文と案内に古い参照が残っていないことを、Claude CodeとCodex両構成で採取して確かめる手順である。

スキル・参照資料・役割文書の移動、改名、節名の変更の後に行う。
役割の起動入力に求める内容を変えたときも、その役割のClaude CodeとCodex両構成で起動本文を採取し、参照を確かめる。
起動本文と案内は実装が組み立てるため、組み立て後に残る古い参照は原本の検索では見つからない。
採取は`scripts/capture_startup_bodies.py`が行い、子のCLIだけを偽物に置き換えて本文の組み立ては実装のまま通す。
対象は次の3つである。

- hook: SessionStartのClaude Codeの`startup`・`compact`とCodexの`startup`、UserPromptSubmitの代表発話
- `atk run-skill`: 目的文と、その起動入力で始めたSessionStart（claude・codex）
- agents_serverの公開`start`: 全役割のtask起動と`delegate`・`explore`・`write`（claude・codex）

隔離はagent-toolkitのpytestのfixtureが行うため、`<sandbox>`の準備は要らない。

1. 結果の置き場所`<B>`を、セッションのmanaged-tempの中に`mktemp -d`で作る。
2. 検証対象のworktreeのルートで`VERIFY_OUT=<B> uv run --frozen pytest -p no:cacheprovider .claude/skills/verify/scripts/capture_startup_bodies.py`を実行する。
   名前が`*_test.py`でないため、通常のpytestの収集とCIの対象にならず、ファイルを明示したときだけ実行される。
3. 全件が成功し、不成立の参照が0件であることを確かめる。
   失敗した試験は、不成立の参照を`NOFILE`（ファイルがない）、`NOSECTION`（見出しがない）、`NOITEM`（「節」の「項目」の項目が節の見出しにも箇条にもない）、`NOPATH`（絶対パスがない）の一覧で示す。
   本文ごとの採取結果は`<B>/<名前>.txt`、検査結果は`<B>/<名前>.refcheck.txt`にある。
4. 不成立の参照は原本か組み立ての実装を直し、同じコマンドで0件になるまで繰り返す。

参照の実在は、検証対象のworktreeの`agent-toolkit/`・`agent-basics/`の原本で判定する。
絶対パスは、worktree、pytestの一時領域、ホームの配下だけを調べる。
次は不成立に数えず、`.refcheck.txt`に`EXCLUDED`の行で示す。

- 未作成の引き継ぎ記録先（`（新規）`を伴うパス）。
  委譲先が初めて書くときに作られる。
- `atk run-skill`の起動入力の行。
  受理する作業名の一覧（旧い名前を含む）で、参照でない。
- Codexの起動本文に埋め込まれる`~/.claude/rules`の本文。
  実行ホストの配布状態に依存し、検証対象の原本でない。
  pytestの隔離ではホームが空のため通常は現れない。

試験の一時パスは試験の終了で消えるため、参照の判定は各試験の中で行う。
確認を終えたら`rm -r -- <B>`で`<B>`を消す。
pytestの一時領域は、プラグインが作成プロセスの終了後に回収する。
