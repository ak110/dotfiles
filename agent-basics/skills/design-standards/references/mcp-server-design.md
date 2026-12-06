# MCPサーバーの設計指針

MCP（Model Context Protocol）のツールを設計・変更・レビューする時は、対象のMCP仕様のリビジョンとホストを確かめ、「仕様が要求する契約」とホスト固有の制限を適用する。
Function hooksなどホスト独自のツールでは、ホストの契約で応答し、説明、引数、入力検証、エラー応答の指針を使う。
対象のリビジョンの必須要件は公開契約として守り、開発元の推奨は適用条件とQCDに照らして選ぶ。
硬い制約の判定は原則4に従う。
MCP仕様のリビジョンやホストのバージョンで変わる事実は一次資料で確かめる（原則3）。
粒度と応答量は、実利用での完遂率・選択精度を保ちながら、トークン量と呼び出し回数が少なくなるように決める。

## 典拠

MCP仕様は現行のバージョン`2026-07-28`を対象とし、使うSDKが対応する仕様のバージョンを実装の前に確かめる。
初期化を伴うバージョン（`2025-11-25`以前）の相手との互換は、[Versioning and Compatibility](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning)の「Backward Compatibility」に従う。

- 仕様: [Tools](https://modelcontextprotocol.io/specification/2026-07-28/server/tools)、[Schema Reference](https://modelcontextprotocol.io/specification/2026-07-28/schema)、[Resources](https://modelcontextprotocol.io/specification/2026-07-28/server/resources)、[Prompts](https://modelcontextprotocol.io/specification/2026-07-28/server/prompts)、[Transports](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports)
- 開発元の推奨: [MCP Security Best Practices](https://modelcontextprotocol.io/docs/2026-07-28/tutorials/security/security_best_practices)、[Anthropic: Writing effective tools for agents](https://www.anthropic.com/engineering/writing-tools-for-agents)
- 公式プラグイン`mcp-server-dev`の`build-mcp-server/references/`: [tool-design](https://github.com/anthropics/claude-plugins-official/blob/main/plugins/mcp-server-dev/skills/build-mcp-server/references/tool-design.md)（説明・注釈・構造化出力）、[server-capabilities](https://github.com/anthropics/claude-plugins-official/blob/main/plugins/mcp-server-dev/skills/build-mcp-server/references/server-capabilities.md)（進捗通知・中断・elicitation・sampling）
- 同じ配下のリモートHTTPサーバーと配備の資料（`auth`、`remote-http-scaffold`、`deploy-cloudflare-workers`）
- 採用する時だけ読む`mcp-server-dev`のスキル: `build-mcpb`（実行環境を同梱した配布形式）、`build-mcp-app`（チャット画面内に表示するUI）
- ホスト固有: [Anthropic: Introducing advanced tool use](https://www.anthropic.com/engineering/advanced-tool-use)（Claude Developer PlatformのBeta機能）、[Claude Code: Connect Claude Code to tools via MCP](https://code.claude.com/docs/en/mcp)

`mcp-server-dev`は有効化しなくても[GitHubの同じ配下](https://github.com/anthropics/claude-plugins-official/tree/main/plugins/mcp-server-dev/skills)から読める。
`build-mcp-server`の冒頭の「Anthropic Directory hard requirements」はAnthropic Directoryへ提出するサーバーだけの審査条件であり、本書の推奨から除く。

## 仕様が要求する契約

- `inputSchema`は有効なJSON Schemaの`object`型とし（`null`は不可）、引数の無いツールも`{"type": "object", "additionalProperties": false}`を明示する（仕様の推奨）。
- `outputSchema`を宣言したツールはスキーマに合う構造化データを`structuredContent`に入れて返し、互換のため同じJSONを文字列化したテキストも返す（後者は仕様の推奨）。
- 未知のツールとリクエスト形式の不備はJSON-RPCのプロトコルエラー、入力検証の失敗・外部APIの失敗・業務ロジックのエラーは`isError: true`のツール実行エラーで返し、モデルが引数を直して再試行できる具体的な情報を含める。
- `tools/list`はページネーションに対応し、`listChanged`を宣言したサーバーは一覧の更新を購読したクライアントへ通知する（後者は仕様の推奨）。
- サーバー側で全ての入力を厳格に検証し、アクセス制御、呼び出し頻度の制限、出力の無害化を実装する。
- `ToolAnnotations`はクライアントへのヒントで認可と入力検証の代わりにならないため、読み取り専用や非破壊の性質はサーバーの処理で保証する。
- stdioトランスポートでは標準出力をMCPメッセージだけに使い、ログは標準エラー出力へ出し、外部コマンドを実行するサーバーは子プロセスの標準出力を取り込むか切り離す。
- Streamable HTTPでは全ての接続で`Origin`ヘッダーを検証し、ローカルのサーバーはlocalhostだけで待ち受けて全ての接続を認証し（後者は仕様の推奨）、認可情報やトークンを扱う設計はSecurity Best Practicesの攻撃手法と対策で確かめる。
- Toolsはモデルが呼ぶ操作、Resourcesはホストが取り込む参照情報、Promptsはユーザーが選ぶ定型であり、モデルが選ぶ必要の無い静的な資料や定型文はToolにしない。

## 設計の推奨

本節の項目は努力目標とする。

### ツールの粒度

関連する一連の操作や続けて呼ばれる処理は目的が明確な少数のツールへまとめ、必要な権限と副作用の境界をツールの境界と一致させる。
タスクに要る能力を先に定め、それを満たすツールで始めて不足が分かった時に足す構成も比べ、資料の取得・検証・認可など完遂に要る能力を保つ（ツールの少なさは目的から外す）。
`action`や`mode`などの列挙値の引数で複数の操作をまとめる時は値をenumで定義し、操作ごとの必須・禁止の引数を説明文と実行時の入力検証の両方に書き、必須の引数や副作用が大きく違う操作は別のツールに分ける。

### ツール注釈

`ToolAnnotations`で副作用をホストへ伝え（自動承認、確認の表示、再試行の判断に使う）、全てのツールに`title`を付ける。
`readOnlyHint`、`destructiveHint`（追加だけなら`false`、削除・上書き・中断なら`true`。省略は`true`扱い）、`idempotentHint`は仕様の定義どおりに付ける。

### 発見と説明

ツール名、名前空間（複数の外部サービスの同種の操作に共通の接頭辞）、引数名、説明文は他のツールと役割を区別できる言葉で書き、選択の前提となる暗黙の知識を説明し、誤用しやすい入れ子の引数や独自の記法には呼び出し例を添える。
説明文は今呼ぶべきかとどの引数で呼ぶかの判定基準として書き、複数のツールを組み合わせる手順は、全ての呼び出しの前に読み込まれる説明文から外して作業手順書やスキルの文書に書く。

### 単体での利用

基本の呼び出しは説明文と引数スキーマだけで引数を決められる設計にする（server instructionsは取り込まれない場合があり、docstringなど送信されない説明はモデルに届かない）。
説明文は、ホストが切り詰める場合に備えて重要な情報を冒頭に置く。
引数の説明とスキーマには意味、書式、省略時の動作、他の引数との依存を書き、取り得る値が決まる引数はenum、必須の引数はスキーマで必須にする。
server instructionsにはサーバーの機能の全体像とツールを選ぶ基準を書き、詳細な手順は補助の資料へ置く。

### 応答

応答には、モデルが次の行動を判断するのに要る情報と後続の呼び出しに要る識別子を過不足なく含め、取得の範囲と詳細度を引数で指定でき、省略時の動作を明確にする。
成功応答で次の行動を案内する文は後続の全ての場面で成り立つ1つの規則にし、場合分けを並べる時は列挙に無い場面の扱いも書き、同じ行動を定める規範と同じ形にそろえる。
応答を途中で切り詰めた時は、省略した旨と続きを取得する具体的な方法を応答に含める（伝えずに切り詰めると、モデルは一部を全体の結果と誤認する）。
実行時のエラーメッセージはwriting-standardsの「プログラムの出力メッセージ」に従い、どの入力をどう直すかを具体的に示す。

### 大規模なツール群

ツールの定義数や中間結果の量がコンテキストを圧迫する環境では、ホストの動的なツール検索・遅延読込と、コード実行によるツール呼び出しと中間結果の集約を、削減できる呼び出しの費用と増える工程の費用で比べて採否を決める。
サーバー側はツール検索で当たるようにツール名、説明文、instructionsを整える。

### 評価

ツールの粒度と説明文は、実際の利用場面の複数ステップの課題で、完遂率、誤選択、呼び出し回数、応答量、所要時間を比べて調整し、記事のベンチマークの値は一事例として扱う。
能力を段階的に足す構成では、初期の能力で完遂できる課題と途中で不足が分かる課題を含め、必要なツールを足して同じ完了条件へ届くかを確かめる。

入力のつまずきは、分類、候補、比較の順に扱う。

1. 入力エラーを未知のツール・フィールド、必須項目の不足、型・形の不一致に分けて認可拒否・実行失敗と区別し、例外の型や検証エラーの種別など機械が読める値で記録して、集計と警報をエラー文の文面に依存させない。
   SDKが捨てた宣言外の引数は件数だけを記録し、入力値、認証情報、未加工のエラー文は記録しない。
2. 頻出する分類のツールと、所要時間の分布（中央値と上位の分位）が大きいツールに、説明文、入力スキーマ（別名、enum、厳格なオブジェクト形）、エラー文の改善候補を挙げる。
3. 着手の閾値と採用する改善幅を試行前に記録し、同じ評価系列で前後を比べ、届かなければ取り消すか別の候補へ替える。

初回成功率（初回成功の系列数／系列数）と回復率（初回の入力エラー後に成功した系列数／初回が入力エラーの系列数）は、再試行を明示的に対応付けられる隔離評価クライアントの系列だけで数え（サーバーの呼び出しIDで別の呼び出しを結ばない）、観測窓、系列不明の件数、定期実行と対話の別、対象経路を添える。

呼び出しの理由の引数は、運営者が呼び出し側のセッション記録を読めない場合だけ候補にし、同じ課題で理由の有無を比べ、原因の切り分けに役立ったか（理由は呼んだ後の作文でありうる）と、入力の増加・書き忘れ・記入の負担で決める。
測定を続けるかは結果で決め、続けるなら既存の定期の振り返りへ載せる案を先に比べ、新しい定期実行は既存の周期では遅すぎる根拠がある時だけ作る。

## ホスト固有の条件

Claude Codeを対象に含める時は次を設計条件にし、他のホストの制限は各ホストの一次資料で確かめる。

- Claude Codeでは、初期の説明文とinstructionsの既定の上限は4,096文字、ツール検索後の説明文の上限は16,384文字である。
  既定の設定へ配布する場合は、初期の説明に必要な内容が4,096文字以内に収まるようにする。
  設定が異なる環境では、その上限でも必要な説明が残るかを確かめる。
  2.1.280以降は環境変数`CLAUDE_CODE_MAX_MCP_DESCRIPTION_LENGTH`で両方の上限を同じ値へ変えられる（[公式の説明文の上限](https://code.claude.com/docs/en/mcp#change-the-description-length-limits)）。
- ツール検索が有効な時、セッション開始時に読み込まれるのはツール名とserver instructionsだけであるため、instructionsに扱うタスクの種別、ツールを検索すべき場面、主な機能を書く。
- `readOnlyHint: true`と`idempotentHint: true`のツールは、接続断などで実行済みの可能性がある失敗の後にも再試行され、`readOnlyHint: true`のツールは並行して呼ばれることもある。
- MCPツールの出力が10,000トークンを超えると警告が出て、デフォルトでは25,000トークンに制限される（環境変数`MAX_MCP_OUTPUT_TOKENS`で変更できる）。
  大きなデータを返す必要があるツールは、`tools/list`の`_meta["anthropic/maxResultSizeChars"]`で上限を引き上げられる（画像を返すツールは対象外）。
