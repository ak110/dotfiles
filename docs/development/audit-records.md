# 監査記録

監査記録を対象のスキル・機能別に下の各ファイルへ収録する。

記録の収録対象は、エージェント向け文書（`agent-toolkit`の規範文書・タスク文書と本リポジトリのプロジェクトスキルなど）の条文、それを実装するコード（コメントとdocstring）および設計記録が根拠とする観測である。
そのうち対象の挙動を現物で観測して確かめたものについて、確認した日付と観測したバージョンに加え、再検証の手段も保持する。
条文の側には観測事象だけを置き、記録のH2見出しで索引する。
条文が前提とする挙動と異なる観測を得た場合は、その条文が指すH2見出しを読む。
記載された手段で再検証してから、条文の失効を判定する。
H2見出しは索引元の条文が指す文字列と一致させる。
索引元の条文を移設し、または索引元の節名を改める改訂では、同じ改訂で記録のH2見出しと索引元の参照を併せて改める。
監査記録は`agent-toolkit`の配布物に含まれない。
索引を辿れるのは、本リポジトリの作業ツリーを持つ主体に限る。

H2見出しは`<索引元のパス>：<節名>：<日付>`の形で書き、索引元のパスを持たない記録は`<題名>：<日付>`とする。
同じ見出しが重なる場合は日付の後に「（1）」「（2）」を付ける。
H2は索引元のパスの文字コード順に並べ、同じパスでは日付の昇順とする。
パスを持たない記録はパスを持つ記録の後に題名の文字コード順で置き、同じ題名では日付の昇順とする。
日を持たない日付（`2026年8月`など）はその月の最初に置く。
記録を追加するときは、この並び順の位置へ置く。

- [プロジェクトの実行環境](audit-records-project-environment.md)
- [プロジェクトの検証](audit-records-project-verification.md)
- [agents_server](audit-records-agents-server.md)
- [Antigravity](audit-records-antigravity.md)
- [フックの起動と終了](audit-records-hooks-lifecycle.md)
- [WIとレビュー表](audit-records-wi.md)
- [CIの状態とログ](audit-records-commit-ci.md)
- [観測と実行結果](audit-records-investigation.md)
- [Git識別子と履歴](audit-records-commit-history.md)
- [検証環境の同期](audit-records-commit-environment.md)
- [委譲の起動と文脈](audit-records-delegation.md)
- [委譲の待機と結果回収](audit-records-delegation-waiting.md)
- [検索](audit-records-search.md)
- [規範の文体と配置](audit-records-agent-documents.md)
- [フックの公開契約](audit-records-hooks-protocol.md)
- [依存管理](audit-records-dependencies.md)
- [言語とテスト](audit-records-languages.md)
- [ファイル編集](audit-records-editing.md)
- [MCPサーバー](audit-records-mcp.md)
- [セッション記録](audit-records-session-records.md)
- [外部資料の取得](audit-records-fetch-sources.md)
- [Codexの入出力とプラグイン](audit-records-codex.md)
- [報告の送達と終了](audit-records-completion.md)
- [プロジェクト指示](audit-records-project-instructions.md)
- [会話圧縮](audit-records-compaction.md)
- [利用上限と再開](audit-records-usage-limit.md)
- [commitの打ち切りと復元](audit-records-commit-timeout.md)
- [規範の点検](audit-records-norm-review.md)
- [規範の試行](audit-records-norm-trials.md)
- [網羅検査の追従履歴](audit-records-interleavings.md)
