# 委譲先の起動の本文とhookの案内の参照の確認: 対象と結果の読み方

Claude CodeとCodexの両構成で採取する対象と、不成立に数えない参照を示す（手順は`.claude/skills/verify/SKILL.md`「委譲先の起動の本文とhookの案内の参照の確認」）。

採取は`scripts/capture_startup_bodies.py`が行い、子のCLIだけを偽物に置き換えて本文の組み立ては実装のまま通す。
名前が`*_test.py`でないため、通常のpytestの収集とCIの対象にならず、ファイルを明示したときだけ実行される。
対象は次の3つである。

- hook: SessionStartのClaude Codeの`startup`・`compact`とCodexの`startup`、UserPromptSubmitの代表発話
- `atk run-skill`: 目的文と、その起動入力で始めたSessionStart（claude・codex）
- agents_serverの公開`start`: 全役割のtask起動と`delegate`・`explore`・`write`（claude・codex）

失敗した試験は、不成立の参照を`NOFILE`（ファイルがない）、`NOSECTION`（見出しがない）、`NOITEM`（「節」の「項目」の項目が節の見出しにも箇条にもない）、`NOPATH`（絶対パスがない）の一覧で示す。
本文ごとの採取結果は`<B>/<名前>.txt`、検査結果は`<B>/<名前>.refcheck.txt`にある。
参照の実在は、検証対象のworktreeの`agent-toolkit/`・`agent-basics/`にあるファイルで判定する。
絶対パスは、worktree、pytestの一時領域、ホームの配下だけを調べる。
次は不成立に数えず、`.refcheck.txt`に`EXCLUDED`の行で示す。

- 未作成の引き継ぎ記録先（`（新規）`を伴うパス）。
  委譲先が初めて書くときに作られる。
- `atk run-skill`の起動入力の行。
  受理する作業名の一覧（旧い名前を含む）で、参照でない。
- Codexの起動の本文に埋め込まれる`~/.claude/rules`の本文。
  実行ホストの配布状態に依存し、検証対象のworktreeのファイルでない。
  pytestの隔離ではホームが空のため通常は現れない。

試験の一時パスは試験の終了で消えるため、参照の判定は各試験の中で行う。
pytestの一時領域は、プラグインが作成プロセスの終了後に回収する。
