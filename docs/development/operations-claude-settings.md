# 運用機能: Claude Codeの質問と出力設定

## 質問・ダイアログのタイムアウトの配布

`askUserQuestionTimeout`と`dialogExpiry`は、`share/claude_settings_json_managed.json`でどちらも`never`を配布する。
process-loopの会話のための上書きはない。

- `askUserQuestionTimeout`の対象は`AskUserQuestion`の選択質問だけで、権限確認や計画承認は自動継続しない。
  有限の値にしても、Remote Controlのbridgeが接続したセッションと、端末のフォーカスが`focused`の間は自動継続しない。
  `never`でも、REPL経由の質問は2時間後に`REPL execution exceeded its wall-clock limit`で中断した（2.1.331）。
- `dialogExpiry`の対象は、リモートクライアントへ転送された権限ダイアログとユーザーダイアログの待ちと、HELD状態のcross-sessionメッセージの承認待ちである。
  `AskUserQuestion`と、リモートクライアントが接続していないローカルの権限プロンプトは対象外である。
  期限を超えるとキャンセルか拒否として返り、エージェントはユーザーの拒否と区別できない。
  未設定（`5m`）では、Remote Controlを使う環境で離席が5分を超えると自動でキャンセルされるため、`never`を配布する。
- 環境変数`CLAUDE_CODE_USER_DIALOG_TIMEOUT_MS`は設定ファイルより優先される。

質問の自動継続についてのユーザーの決定は[確認と承認](concepts-confirmation-decisions.md#確認と承認)にある。
Claude Code 2.1.263のバイナリで確定し（2026年9月7日）、フォーカスの判定は2.1.319で再確認した（2026年11月7日）。
再検証では、`hasExternalRacer`を設定する箇所と自動継続の開始条件、`CLAUDE_AFK_TIMEOUT_MS`を参照する待機関数、`terminalFocus`を更新する入力処理、`dialogExpiry`の未設定時の値を解決する関数の呼び出し元を読む。

## Claude CodeのBash出力の上限

`share/claude_settings_json_managed.json`はClaude Codeの`bashOutputMaxChars`へ62,000を配布する。
値はCodexへ配布する`tool_output_token_limit = 20000`（`share/codex_config.toml`）をバイトへ換算したもので、1回のツール出力で受け取る量を両ホストでそろえる。
換算には1トークンあたり3.10バイトを用いる。
これは2026年9月29日にtiktoken 0.14.0のo200k_baseで`agent-toolkit/skills/`・`share/`・`rules/`配下のMarkdownを数えた最小値である。
20000トークンとの積は約62000バイトになる。
実行環境が付け加える分の余裕を引いた48KiB（49152バイト）は、最悪の比率でも約15900トークンに収まる。
再検証は同じ集合をo200k_baseで数え直し、1トークンあたりバイト数の最小値と`tool_output_token_limit`の積が62,000バイトと48KiBを上回るか確かめる。
`share/claude_settings_json_managed.json`はコメントを持てないため、値の理由は本節だけが保持する。

本体の設定スキーマにある`bashOutputMaxChars`の説明は次のとおりである。

```text
How many characters of a successful Bash or PowerShell command's output Claude receives inline (default 30000; values clamp to 4000-128000)
```

指定しない場合は50,000バイト（19,774文字）のファイルも退避されるため、比較はバイト数で行われる。
観測は2026年10月7日にClaude Code 2.1.291で、`claude -p --settings share/claude_settings_json_managed.json`へファイルを`cat`させて行った。
61,500バイトのファイルは全文で返り、63,000バイトのファイルは`<persisted-output>`で返った。
同じ形で上限の前後の大きさのファイルを`cat`させ、ストリームの`tool_use_result`の`persistedOutputPath`の有無で再検証する。
上限値の解釈が変わった疑いがある場合は、本体のバイナリから`bashOutputMaxChars`の説明と、BashツールとPowerShellツールの`maxResultSizeChars`が指定値を4,000から128,000へ収める関数を確かめる。
検索の手順は`.claude/skills/develop-dotfiles/SKILL.md`「ホスト本体のバイナリの検索」に従う。

## 配布する設定と除去する旧設定

ユーザーが設定を変える手順は[Claude Codeの利用ガイド](../guide/claude-code-guide.md#設定を変える)にある。

- 以前に配布していた`env.CLAUDE_AUTOCOMPACT_PCT_OVERRIDE`と`env.CLAUDE_CODE_AUTO_COMPACT_WINDOW`は、`/autocompact`より優先されて会話の途中で変えられないため、設定更新時に除去する。
- `/autocompact`が保存するモデルごとの`modelSettings.<モデル>.autoCompactWindow`は、設定更新時に値を問わず除去する（理由は`update_claude_settings.py`の`_strip_model_auto_compact_window`）。
  値ごとに害の有無を判定しないのは、自動圧縮が設定値より手前で始まり、開始位置が正確には決まらないためである。
  2026年12月10日には、名目400,000の上書きが残ったホストで、区切り（385,000）の手前の約378,773トークンで自動圧縮が起きた。
  会話の途中の`/autocompact`による変更は、次の設定更新まで有効である。
- 旧`CLAUDE_CODE_ENABLE_FUNCTION_HOOKS`はFunction hooksに不要になったため、設定更新時に除去する。
- `context7`は認証が必要なため推奨を廃止し、インストール済みなら自動で無効化する。
- `pyright-lsp`はClaude Codeがインストールを推奨するが、誤動作が発生するため無効にする。
- `claude-md-management`は`CLAUDE.local.md`を`.claude.local.md`と誤認し、`AGENTS.md`を走査しないため、インストール済みなら自動で無効化する。
