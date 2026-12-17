# OpenCode CLI backendの設計記録

[設計記録の索引](design.md)から参照する、OpenCode CLI backendの記録である。

OpenCode 1を一般の委譲先engineとして追加し、工程別の直接候補列へ参加させる。
ユーザーが求めたQwenなどの利用を、既存のClaude・Codexのモデル設定と独立して切り替えるためである。
既存の5つのエンジン順と初期値を保ち、OpenCodeは工程別モデルキーへ候補列を直接指定して選ぶ。
`orchestrate_model`は保存と環境変数の両方の指定方法でopencodeを拒否する。

`opencode.py`がコマンドとイベント解釈を所有し、Antigravityと共通のプロセス所有・継続・停止・ログ追記は`cli_turn.py`へ集約する。
同じライフサイクルを別実装へ複製する案は、停止・再開の修正を両方へ繰り返すため採らなかった。
engine別のJSONを共通実行処理へ埋め込む案も、イベント仕様の変更理由が異なるため採らない。
各backendのコマンド、開始ID、イベント反映、CLI終了の検収と規範配送だけを分ける。
Antigravityの既存テストを共通化の回帰試験として使う。

終了コード0とアシスタント本文で完了を確定し、errorイベント・非0終了・本文なしは失敗とする。
turnには経過時間の上限を置かず、Antigravity・Claude・Codexと同じく、委譲元の進捗点検と明示的な中断・停止で終える。
稼働を始めた後（2turn目以降かモデルの出力の観測後）の失敗では候補を除外しない。
ただし利用上限（errorイベントの`APIError`のHTTP 429）とモデルの拒否は、Antigravityと同じく出力の後でも除外する。
後任の起動でも、前任のturnの番号と出力の観測を同じ判定へ渡す。

共通規範・委譲先規範・ユーザー規範を開始と再開の本文へ連結する。
スキルをホストへ自動登録する機構は追加せず、plugin rootから明示的に読めるようにする。
配送範囲は`agent-toolkit:atk-mode/references/agent-documents.md`「配送範囲表」と`start`の説明へ同じ内容を載せる。
CLI自身によるプロジェクト規範の読み込みは未確認として扱う。

ネイティブイベントはそのまま保持し、CLIが出力しないturn入力・cwd・要求モデルは`agent_toolkit_input`行で補う。
この要求モデルを実行先で観測したモデルとはみなさない。

導入は両OSで公式に提供するnpm手段を使い、既存の工程依存でNode.js準備と他CLIのnpm移行の後に実行する。
未導入時だけ導入し、失敗は他の取得工程と同じく警告へ留める。

候補列の`opencode:<provider>/<model>[@<effort>]`は、モデル内の`/`を保持し、`@`より後をOpenCodeの`--variant`へ渡す。
