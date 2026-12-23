# 監査記録: 観測と実行結果

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## agent-basics/skills/check-execution/SKILL.md：読む出力：2026年10月3日

2026年10月3日、pyfltr 3.19.9でJSONLの要約と診断の粒度を確認した。
`uv run --frozen pyfltr run --commands=textlint --no-fix agent-toolkit/skills/delegate/roles/add-wi.parent.md`は終了コード0だった。
診断レコードはseverity=warningのメッセージを1件持ち、コマンド結果はsucceeded・diagnostics=1、要約の`commands_summary.needs_action.warning`は0、`diagnostics`は1だった。
導入済みパッケージの`pyfltr.output.jsonl._build_summary_record`も、commandのstatusを数える処理と診断の集計を分けていた。

再検証では導入済みのtextlintのバージョンを確認し、warningの診断を持つMarkdownへ同じ起動形を適用する。
JSONLのdiagnosticのmessages、commandのstatus・diagnosticsとsummaryの`commands_summary.needs_action.warning`を比較する。
出力の集計は同じ保存ファイルを使い、件数0だけから診断の不在を判断しない。

## agent-basics/skills/evidence-standards/SKILL.md：実行結果の検証：2026年10月9日

2026年10月9日、Codex CLI 0.162.0の公式ソース（タグ`rust-v0.162.0`）を読解した記録に基づく。
`codex-rs/exec/src/cli.rs`の`--ephemeral`と`codex-rs/exec/src/lib.rs`の適用はセッションの永続化を抑止する。
認証処理は`codex-rs/login/src/auth/manager.rs`と`codex-rs/login/src/auth/storage.rs`にあり、ChatGPTトークンの期限が5分以内か、最後のrefreshから8日を超える条件で更新し、認証ストレージへ保存する。
`--ephemeral`はこの更新・保存を抑止しない。
実機でrefreshを新たに起こす観測は行っていない。

再検証では同じ公式タグのCLIオプション、execへの適用、認証更新条件と保存処理を対応付けて読む。
実機で測定する場合は公開された状態隔離手段と通常認証の成立を先に確認し、同じ実体のmtimeなどを前後で比較する。
外部認証情報を隔離先へ複製しない。
通常利用と既存のテスト隔離へ一律の隔離を追加する根拠にはしない。

## agent-basics/skills/evidence-standards/SKILL.md：実行結果の検証：2026年10月18日（1）

観測した日付は2026年10月18日、バージョンはClaude Code 2.1.302である。
再検証では再開・分岐を伴わない新規の`claude -p`を空のmanaged-tempで起動する。
まず`--allowedTools Read`だけを指定して実行する。
次に`--tools "" --strict-mcp-config --mcp-config '{"mcpServers":{}}'`も指定して実行する。
両実行のstream-jsonの`system`/`init`にある`tools`と`mcp_servers`を比較する。

## agent-basics/skills/evidence-standards/SKILL.md：実行結果の検証：2026年10月18日（2）

観測した日付は2026年10月18日、バージョンはClaude Code 2.1.302とcodex-cli 0.163.0である。
`atk wi process-loop`と`atk run-skill`の可用性確認の固定プロンプトで、候補のモデルとeffortの通常起動と軽量起動を1回ずつ比べた。
Claudeの通常起動（`opus[1m]`・`medium`）は入力・キャッシュ作成・キャッシュ読取の合計が41,574トークン、`~/.claude/projects`の記録が1件増えた。
軽量起動の引数は`haiku`・`low`と次の指定である。
`--no-session-persistence --setting-sources "" --tools "" --strict-mcp-config --disable-slash-commands --system-prompt <文> -- <プロンプト>`を使った。
この起動は合計630トークン、記録の増加は0件で、`modelUsage`は`claude-haiku-5-5`へ解決された。
Codexの通常起動（`gpt-6.1-sol`・`medium`）は`turn.completed`の`input_tokens`が30,044、軽量起動（`gpt-6-luna`・`low`に`--ignore-user-config --ignore-rules`）は27,130だった。
`codex exec --model luna`はChatGPT認証で`The 'luna' model is not supported when using Codex with a ChatGPT account.`を返して終了コード1となった。
Codexは信頼されていないGit外のディレクトリでは`--skip-git-repo-check`なしの起動を拒否するため、Codexの計測は空のGitリポジトリをcwdにした。

再検証では空のmanaged-temp（Codexは空のGitリポジトリ）をcwdにして、両方の起動形を1回ずつ実行する。
Claudeは`result`イベントの`usage`の入力・キャッシュ作成・キャッシュ読み取りと`~/.claude/projects`の記録ファイルの有無を、Codexは`turn.completed`の`usage`と`CODEX_HOME`のrolloutの有無を比べる。

## agent-basics/skills/evidence-standards/SKILL.md：根拠と主張の一致：2026年12月19日

監査・簡素化・再点検の手順へ「全て列挙する」「大幅に簡素化できる箇所を全て指摘する」「回答を書いた後で読み返し、反例を探して直す」という文を足す案は採らず、現行の手順を保つ。
合成した10件（正例と対照の組）を`claude-haiku-5-5`の`low`で2回ずつ解かせたところ、現行相当は全件が正しく、文を足した版は1件ずつ誤りか漏れを出し、所要時間も42〜43秒から55〜57秒へ延びた。
実リポジトリでの探索、長い資料の調査、ほかのモデルでは確かめていない。
再検証は、コミット`339de525ea`の本書にある課題文と論点を使い、文の有無だけを変えて比べる。
