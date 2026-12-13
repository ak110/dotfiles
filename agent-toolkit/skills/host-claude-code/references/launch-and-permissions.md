# Claude Codeの起動方法と権限

このファイルは、Claude Codeを`ant`（Messages API）、`claude -p`、Agent SDKのどれで起動するかと、ツール・権限・MCP・設定・認証の指定を選び、起動形ごとの挙動を確かめる手順を定める。
起動形を取り違えると、限定したつもりのツールやhookが実際には有効なまま検証や委譲が実行されるためである。

単発のAPI照会は`ant`、CLIでファイルやツールを使うなら`claude -p`、アプリからセッションとイベントを制御するならAgent SDKを使う。

| 判断する項目 | `ant`（Messages API） | `claude -p` | Agent SDK（Python） |
| --- | --- | --- | --- |
| ツールの登録 | リクエストの`tools`。クライアント側ツールの実行は呼出元が担う | `--tools`で組み込みツールを選ぶ | `ClaudeAgentOptions.tools`で組み込みツールを選ぶ |
| 事前許可・権限モード | Claude Codeの権限モードは適用しない | `--allowedTools`で確認を省く許可、`--permission-mode`でモードを指定する | `allowed_tools`、`permission_mode`で指定する |
| MCP | 明示的にAPIのMCPコネクタを使う場合はリクエストで指定する。ローカル設定は読み込まない | `--mcp-config`で指定し、`--strict-mcp-config`でその指定に限る | `mcp_servers`で渡す。設定由来のMCPも調べ、限定するときは`extra_args`で`strict-mcp-config`を渡す |
| 設定・hook | Claude Codeの設定・hookは読み込まない | `--setting-sources`で読込元を選ぶ。`--bare`は自動検出なども省く別の起動形 | `setting_sources`で読込元を、`hooks`でSDKから渡すhookを指定する |
| 認証 | APIの認証を使う | 通常起動と`--bare`で認証の探し方が異なる | 使用するCLI・プロバイダーとSDKの認証要件に従う |

事前許可はツールを登録・除外する指定ではなく、許可ルールだけでは使用可能なツールを限定しない。
設定の読込元を指定しても管理側の設定まで無効になるとはみなさない。
`--bare`を既存の起動へ一律に足さない。
指定の詳細は[CLIリファレンス](https://code.claude.com/docs/en/cli-reference)と[Agent SDKリファレンス](https://code.claude.com/docs/en/agent-sdk/python)で使用中のバージョンに照らす。

CLI・SDKの更新が起動・設定の読込・権限に影響し得るときは、一時リポジトリにダミーのファイル、MCP、マーカーだけを残すhookを用意し、比較する起動形ごとにCLIとSDKのバージョン、オプション、終了結果を記録する。
実ユーザーのホーム・設定・認証情報は複製しない。
対応するダミーのAPI応答か認可済みの隔離認証を使う。
初期化イベントの`tools`、`mcp_servers`、`permissionMode`に加え、実際の読取結果と、ダミー設定を有効にした対照／除外したときのhookマーカーの有無を確認する。
認証などで実行できない起動形は未確認として、他の起動形の合格を流用しない。
