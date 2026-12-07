"""`atk`のコマンド木へサブコマンドの登録をこのモジュールだけで行う。

親の一覧へ表示する要約と、そのコマンド自身の`--help`へ表示する説明の双方を必須入力とする。
argparseは追加設定が無ければ前者だけを設定でき、各コマンドの`--help`が自分の目的、対象、前提、後始末を
示さない状態を許すため、登録する際に双方を要求する。
定型の見出しと組み込みヘルプの説明も日本語へそろえ、折り返しでは識別子を分割しない。
"""

# ruff: noqa: E501

from __future__ import annotations

import argparse
import sys
import textwrap
import typing
from collections.abc import Sequence
from typing import Any

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.help_wi_attachments import ATTACHMENT_HELP
from agent_toolkit._atk.help_workflow import WORKFLOW_HELP

ROOT_DESCRIPTION = "WIキュー、処理対象WI一覧、レビュー指摘管理表、一時領域と委譲セッションを操作する。\n\n目的: agent-toolkitのWIキュー、処理対象WI一覧、レビュー指摘管理表、managed-tempと委譲支援を1つのコマンドから操作する。\n利用場面: ユーザーとエージェントが、AWIの投入から計画、実装、保存までの一連の作業を進めるとき。\n対象と出力: サブコマンドを指定しない場合はコマンド一覧を標準出力へ書き、何も変更しない。実際の読み書きは各サブコマンドが行う。`AI_AGENT`・`CODEX_CI`・`CLAUDECODE`・`CURSOR_AGENT`のいずれかが設定されたエージェント環境では、標準出力と標準エラーを分けて保持する。標準出力と標準エラーの合計がUTF-8で49152バイトを超える場合は、大きい方のストリームを（残りも単独で49152バイトを超えればそれも）生成側が新規managed-tempへ保存し、標準出力には`保存先: <絶対パス>`・`行数: <N>`、標準エラーには`標準エラー保存先: <絶対パス>`・`標準エラー行数: <N>`を返す。49152バイトを超える量を保存した場合は、続けて推定トークン数と範囲を選んで読む注意を`注意: `で始まる1行で返す。結果をファイルとして受け取る呼び出し（FILENAMEを2件以上指定するか`--all`を指定した`atk wi show`、`atk run-script session-review-evidence`の`--user-events`、`atk review-audit pending`）は短い標準出力も保存する。保存後は、`--user-events`が`kind`が`user`の行ごとに`発話: record=<record> line=<line> <本文の冒頭>`を、保存先と行数の案内を含む49152バイト以内なら全件書く。超える場合は全件数と保存順の先頭最大20件、保存ファイルから発話を抽出する方法を返す。`session-review-evidence`の`--grep`・`--tool-calls`は長い結果を保存した場合だけ、記録位置・kind・存在するrole/tool・改行を空白にした本文の先頭160文字を1件1行で続けて書く（短縮時は`…`、該当なしは`一致: 0件`）。一致が20件を超える場合は、全件数・kindとrole/tool別の件数・記録別の件数に続けて保存順の先頭20件だけを書き、残り件数と保存先から読む方法を示す。`--summary-only`と`--fixed-string`はこの一覧の対象外とする。これらを除き、合計が49152バイト以下の出力は直接表示する。`--help`の表示と、`atk info`のように結果を表示して終わるサブコマンドも同じ量で判定する。引数の誤りは標準エラーへ直接書き、終了コード2で終わる。`atk serve`、`atk wi process-loop`の常駐、`atk agents logs --follow`は対象外とし、自身で49152バイト以内の要約を書く`atk agents wait`は標準出力を保存せず、合計が超える場合は標準エラーだけを保存する。エージェント環境でない場合は出力を変えない。保存先は最終更新から7日で自動削除される。\n前提: private-notesを扱うサブコマンドは`atk config get private_notes`が返すリポジトリを使う。\n復元・後始末: 本コマンド自身は状態を残さない。各サブコマンドの後始末はそのコマンドの`--help`に示す。"
ROOT_EPILOG = "各コマンドの詳細は`atk <コマンド> --help`で表示する。階層コマンドではさらに`atk <コマンド> <サブコマンド> --help`を使う。\n\n実行例:\n\n  atk wi list\n  atk config show"
ROOT_EPILOG += "\n\n保存したファイルは、ハーネスの読取（Read）か`sed -n '<開始行>,<終了行>p' -- <絶対パス>`で、示した行数を範囲に分けて読む。"
ROOT_EPILOG += "\n全文を保存したatk wi showは、ユーザー専用の記入欄（ユーザーコメント・回答）がある項目と保存先での開始行を全件示し、記入欄が無い項目は件数を示す。"

ROOT_EPILOG += """

目的から操作を探す（ここでは実行しない）:
  利用枠を確かめる: atk config usage --help
  結果・通知を待つ:
    通常の委譲元は atk agents wait --help。MCPのlist・showは状態照会であり、結果回収ではない。
    process-loopのオーケストレーターはスーパーバイザーの伝言を受け取る。atk agents waitは使わない。
    レーン担当が自分の委譲先を待つ場合は通常の委譲元と同じ。自身の相の報告は atk lane report --help。
  レーンを作る: atk lane create --help で入力を調べる。process-loopのオーケストレーターは
    atk wi process-loop exec -- lane create … で作る。process-wiのレーン準備は
    agent-toolkit:process-wi を参照。レーン担当や通常の委譲元というだけでは作成役にならない。
  レーンを統合する: atk lane integrate --help。process-loopではオーケストレーターの統合許可と
    承認HEADを受けたレーン担当が実行する。オーケストレーター・通常の委譲元は担当に代わって統合しない。

役割の定義: agent-toolkit:process-loop、agent-toolkit:delegate/roles/exec.subagent.md、
通常の委譲は agent-toolkit:delegate。MCPはホストに登録されたツールと入力スキーマを調べる。
この一覧にない操作も各サブコマンドのヘルプで探せる。登録・認可・対象の状態は実行環境で確認する。
"""

CONNECTION_GUIDE_URL = "https://github.com/ak110/dotfiles/blob/master/docs/guide/claude-code-connections.md#接続の使い分け"
"""Claude・Codexの接続の使い分けの説明と条件ごとの設定例を載せたガイドの節。

ガイドはプラグインの配布物に含まれないため、リポジトリの`master`ブランチの公開URLを案内する。
"""

CONNECTION_GUIDE_NOTICE = (
    f"接続（サブスクリプション・APIクレジット・従量課金API）の使い分けの説明と設定例: {CONNECTION_GUIDE_URL}"
)
"""`atk config`と`atk config set`のヘルプへ載せる案内行。"""

HELP: dict[str, dict[str, str]] = {
    **WORKFLOW_HELP,
    "atk config usage": {
        "summary": "利用枠・回復時刻とCodexのリセット権の在庫を確認する",
        "description": "利用枠・回復時刻とCodexのリセット権の在庫を確認する。\n\n目的: 残量、回復時刻、最終観測、Codexのリセット権の在庫、委譲の保護の状態を表示する。\n利用場面: 利用上限の回復やリセット権の在庫を確認するとき。\n対象と出力: ローカルの観測を表示する。--refreshで観測を更新する。resetの消費や許可の変更は行わない。\n前提: 更新するengineへのログインが必要。\n復元・後始末: 観測は状態ディレクトリへ保持する。",
        "epilog": "実行例:\n\n  atk config usage\n  atk config usage --refresh\n  atk config usage --json",
    },
    "atk config temporary": {
        "summary": "通常設定に重ねる一時指定を操作する",
        "description": "通常設定に重ねる一時指定を操作する。\n\n目的: 工程モデル・接続順・速度・待機方針を期限付きで上書きする。\n利用場面: 緊急時の追加課金接続などを一時的に指定するとき。\n対象と出力: ローカルの単一の上書き集合を操作する。通常設定は保存し直さない。\n前提: set、clear、showを指定する。\n復元・後始末: clearで解除する。期限後は最新の通常設定へ戻る。",
        "epilog": "実行例:\n\n  atk config temporary show\n  atk config temporary clear",
    },
    "atk config temporary set": {
        "summary": "1つの一時設定を変更する",
        "description": "1つの一時設定を変更する。\n\n目的: KEYをVALUEで一時指定する。\n利用場面: 通常設定を保ったまま次の起動へ別の値を適用するとき。\n対象と出力: 上書き集合へ追加し、--untilを集合全体の期限にする。保存値と期限を表示する。--json、エージェント環境、標準出力が端末でない場合は保存値と実効値をJSONで返す。稼働中のturnは切り替えない。\n前提: 値は通常設定と同じ書式。期限は時差付きISO 8601で指定する。\n復元・後始末: temporary clearで解除する。期限の省略時は明示解除まで維持する。",
        "epilog": "実行例:\n\n  atk config temporary set codex_fast_mode true\n  atk config temporary set claude_code_mode false --until 2030-01-01T12:00:00+09:00",
    },
    "atk config temporary clear": {
        "summary": "キーの一時指定、または全ての一時指定を解除する",
        "description": "キーの一時指定、または全ての一時指定を解除する。\n\n目的: 通常設定の適用へ戻す。\n利用場面: 緊急運用や一時的な変更を終えるとき。\n対象と出力: 指定したキーの一時値を除き、キーを省略した場合は全て除く。保存値と期限を表示する。--json、エージェント環境、標準出力が端末でない場合は保存値と実効値をJSONで返す。通常設定は変更しない。\n前提: なし。\n復元・後始末: 再指定にはtemporary setを使う。",
        "epilog": "実行例:\n\n  atk config temporary clear",
    },
    "atk config temporary show": {
        "summary": "一時指定と適用期限を表示する",
        "description": "一時指定と適用期限を表示する。\n\n目的: 保存値と期限・実効値を確認する。\n利用場面: 通常設定との違いや期限切れを確かめるとき。\n対象と出力: ローカルの一時指定と期限を表示する。--json、エージェント環境、標準出力が端末でない場合はJSONで返す。\n前提: なし。\n復元・後始末: 読取だけのため不要。",
        "epilog": "実行例:\n\n  atk config temporary show",
    },
    "atk info": {
        "summary": "実行環境とpluginの位置・バージョンを表示する",
        "description": "実行環境とpluginの位置・バージョンを表示する。\n\n目的: atkが参照する実行環境を診断する。\n利用場面: 起動したディレクトリ、pluginのバージョンまたは設定の所在を確かめるとき。\n対象と出力: 現在ディレクトリ、実行ファイル、plugin rootとバージョン、設定ファイルと状態ディレクトリの所在を標準出力へ書く。\n前提: なし。\n復元・後始末: 読み取りだけを行うため不要。",
        "epilog": "実行例:\n\n  atk info",
    },
    "atk status": {
        "summary": "リポジトリ横断の進行と要対応を表示する",
        "description": (
            "リポジトリ横断の進行と要対応を表示する。\n\n"
            "目的: WI・レーン・委譲・公開と共有検証枠を一度に照会する。\n"
            "利用場面: 担当なしや停滞、公開中と稼働中のバージョンの差を確かめるとき。\n"
            "対象と出力: エージェント環境はJSON、人は要約。取得できない範囲は未確認に分ける。\n"
            "前提: 既定はローカル読取のみ。`--pull`を指定した場合だけprivate-notesを同期する。\n"
            "復元・後始末: `--pull`の同期のほかに作業状態を変更しない。"
        ),
        "epilog": "実行例:\n\n  atk status\n  atk status --target-repo github.com/owner/repo",
    },
    "atk setup-project": {
        "summary": "プロジェクトの指示ファイルを移行し共有スキルをリンクする",
        "description": "プロジェクトの指示ファイルを移行し共有スキルをリンクする。\n\n目的: Claude CodeとCodexが同じプロジェクト規範とスキルを読めるようにする。\n利用場面: プロジェクトの指示ファイルをAGENTS.mdへ統一するとき。\n対象と出力: 現在ディレクトリの指示を移行し、共有スキルのリンクを作成する。cleanでは配置済みリンクと、以前に複製した規範（`.claude/rules/agent-toolkit/`・`.claude/rules/agent-basics/`）を削除する。\n前提: 予期しない指示ファイルとリンク先は変更せず失敗する。\n復元・後始末: cleanで共有リンクと複製済み規範を削除できる。移行した指示ファイルはGit履歴から復元できる。",
        "epilog": "実行例:\n\n  atk setup-project\n  atk setup-project --clean",
    },
    "atk wi": {
        "summary": "AWIとUWIのキューを操作する",
        "description": "AWIとUWIのキューを操作する。\n\n目的: 対象リポジトリごとのAWIとUWIを、投入、参照、状態遷移、編集、`atk wi process-loop`の各サブコマンドで扱う。\n利用場面: ユーザーが改善要求を投入するとき。エージェントが未処理のキュー項目を確認して処理するとき。\n対象と出力: private-notesのキューのファイルを読み書きする。`atk wi commit`はprivate-notesの作業ツリー全体の未コミット変更を確定する。サブコマンドを指定しない場合はサブコマンド一覧を標準出力へ書き、何も変更しない。\n前提: `atk config get private_notes`が返すリポジトリが存在すること。対象リポジトリはカレントディレクトリのGit remoteから決まる。\n復元・後始末: ファイルを変更するサブコマンドは変更をcommitする。未コミットの変更が残る場合は`atk wi commit`で確定する。",
        "epilog": '実行例:\n\n  atk wi list --type=uwi --answered=no --summary-only\n  atk wi show <WIのファイル名>\n\n合成の出力例（現在の値ではない）:\n\n  {"filename":"<WIのファイル名>","summary":"# 承認するか？"}\n\n実値の取得:\n\n  atk wi list --type=uwi --answered=no --summary-only',
    },
    **ATTACHMENT_HELP,
    "atk serve": {
        "summary": "WI・処理対象WI一覧・セッションのWebサーバーを起動しログを表示する",
        "description": "WI・処理対象WI一覧・セッションのWebサーバーを起動しログを表示する。\n\n目的: ワークアイテム、処理対象WI一覧、セッションをブラウザーから扱うWebサーバーを起動し、運用ログを参照する。\n利用場面: ユーザーがAWIの投入、編集、採否、処理対象WI一覧とセッションの閲覧をブラウザーで行うとき、または障害を調査するとき。\n対象と出力: 通常は指定したホストとポートで待機し、private-notesを読み書きする。`logs`はuser serviceのjournal直近100行を表示し、`--follow`では追従する。`notify`は`--title`の題名と`--url`の画面のパス（`/process-loop`など`/`で始まる）をWeb Pushで購読済みの全端末へ送り、送れた端末の数を表示する。題名はロック画面に出るため詳細を入れない。\n前提: 待受のホストとポートは、オプション、環境変数`AGENT_TOOLKIT_SERVE_HOST`と`AGENT_TOOLKIT_SERVE_PORT`、`atk config`の`serve_host`・`serve_port`の順に解決する。参照元も`atk config`の`serve_*`キーで指定する。ログ表示にはjournalctlが必要である。\n復元・後始末: 停止はそのプロセスの終了で行う。ブラウザーから行った変更はprivate-notesへcommitする。",
        "epilog": "実行例:\n\n  atk serve --port=28766\n  atk serve logs --follow\n  atk serve notify --title オーケストレーターから確認がある --url /process-loop",
    },
    "atk config": {
        "summary": "XDG関連パスとモデル設定を確認・変更する",
        "description": "XDG関連パスとモデル設定を確認・変更する。\n\n目的: 設定、状態、データの各ディレクトリ、private-notesの解決結果、モデル設定（工程別の直接候補列）を確認し、変更できる設定を更新する。サブコマンドを省略した場合はshowと同じ動作をする。\n利用場面: 委譲先のモデルを切り替えるとき。コマンドが参照するパスを確認するとき。\n対象と出力: 設定ファイルと環境変数を読み取り、解決結果を標準出力へ書く。set・エンジン順の切り替え時に設定ファイルを更新する。\n前提: 設定ファイルはXDGの設定ディレクトリ配下に置く。存在しない場合は各設定の初期値を表示する。設定ファイルにある知らないキー（廃止したキーを含む）は無視する。\n復元・後始末: `set`または`engine-order`で変更した値は`set`で元の値へ戻す。",
        "epilog": "実行例:\n\n  atk config show\n  atk config get private_notes\n\n" + CONNECTION_GUIDE_NOTICE,
    },
    "atk config show": {
        "summary": "XDG関連パスとモデル設定を一覧表示する",
        "description": "XDG関連パスとモデル設定を一覧表示する。\n\n目的: XDG関連パス、モデル設定、Codexの速度、Claude・Codexの接続・予算・保護設定などを`<キー> <値>`で1キー1行ずつ表示する。モデル設定はexecute・review・review_fast・chores・chores_fast・orchestrate・cli・writeの8工程の順に並べる。実行系の一覧にないモデル名やeffortでも、保存した値を表示する。各キーの受理値と初期値は`atk config set --help`に示す。`claude_usage_limit_wait`と`codex_usage_limit_wait`は各engineの利用上限で解除を待つ方針である。\n利用場面: 現在の設定値を確認するとき。サブコマンドを省略した場合も同じ動作をする。\n対象と出力: 設定ファイルと環境変数を読み取り、標準出力へ一覧を書く。通信や設定の書き換えは行わない。確定できない項目は表示せず、原因と次の操作を標準エラーに示して終了2で返す。端末で表示する場合、Codexの速度がautoなら、このホストでの最後の委譲起動時の判定と時刻を標準エラーに表示する。記録がなければ起動時に判定する旨を示す。\n前提: 設定ファイルが未作成の場合も各設定の初期値を表示する。系列名の解決は委譲の起動時に行う。\n復元・後始末: 読み取りだけを行うため不要。",
        "epilog": "実行例:\n\n  atk config show",
    },
    "atk config get": {
        "summary": "1件以上の設定値を取得する",
        "description": "1件以上の設定値を取得する。\n\n目的: 指定した設定キーの値を指定順に1行ずつ出力する。モデル設定は系列名を含む設定値を返す。\n利用場面: シェルから`private_notes`などの解決値またはモデル候補の設定値を取得するとき。\n対象と出力: 設定ファイルと環境変数を読み取り、標準出力へ値だけを書く。未知のキーは終了コード2で理由を示す。\n前提: KEYは`atk config show`が出力するキーと同じ名前で指定する。系列名の解決は委譲の起動時に行う。\n復元・後始末: 読み取りだけを行うため不要。",
        "epilog": "実行例:\n\n  atk config get private_notes",
    },
    "atk config snapshot": {
        "summary": "設定画面の取得に使う設定一覧をJSONで出力する。",
        "description": "設定の保存値・実効値と編集情報を取得する。\n\n目的: 設定画面の表示データを取得する。\n利用場面: SSH先の設定取得を診断するとき。\n対象と出力: 実行先の設定と編集情報を標準出力へJSONで書く。\n前提: SSH先でatkを起動できること。\n復元・後始末: 通常の読取では不要。",
        "epilog": "実行例:\n\n  atk config snapshot",
    },
    "atk config update": {
        "summary": "設定画面から受け取った設定操作を適用する。",
        "description": "設定画面の操作を反映する。\n\n目的: 設定画面から受け取った操作を実行する。\n利用場面: SSH先の設定を保存するとき。手で値を変更するときはsetなどを使う。\n対象と出力: 実行先の設定を変更し、結果を標準出力に書く。\n前提: 設定操作を表すUTF-8のJSONオブジェクト1件を標準入力へ渡す。\n復元・後始末: 保存値は以前の値に再設定する。一時設定はconfig temporary clearで解除する。",
        "epilog": "実行例:\n\n  atk config update",
    },
    "atk config set": {
        "summary": "変更可能な設定値を更新する",
        "description": "変更可能な設定値を更新する。\n\n目的: 変更できる設定値を更新して設定ファイルへ保存する。\n利用場面: 8工程のモデル候補・推論の深さ、agents_serverのCodexの速度、Claude・Codexの接続認証・従量課金週次予算・Code Mode・Claude週次ペース保護・Codex週次の取り置き、`atk serve`の待受と接続先を切り替えるとき。\n対象と出力: 工程別モデル・Code Mode・Codexの速度などの共有キーはprivate-notesの`atk-config.json`へ保存する。private-notesが無い場合とホスト固有キー（接続先・資格情報・従量課金の週次予算、`claude_worker_quota_guard`、`claude_worker_quota_margin_percent`、`codex_worker_quota_guard`、`codex_worker_quota_margin_percent`、`serve_port`など）は`config.json`へ保存する。指定値が実効値にならない場合は優先元を示して終了2で返す。ホストだけ一時的に変えるには`atk config temporary`を使う。\n前提: KEYは変更できるキー。接続順は役割別の固定規約とする。全工程（委譲先と`orchestrate_model`）は1巡目に全候補のサブスクリプション（Claude委譲先は`credits,subscription`、agyは自身の認証）を試し、どの候補も起動できない時だけ2巡目で予算内の`payg`を使う。Codexはクレジットの接続を使わない。従量課金の許可と週次上限はClaude用の`claude_payg_weekly_budget_usd`とCodex用の`codex_payg_weekly_budget_usd`（どちらも初期値`0`、数値USD、または`unlimited`。それぞれの製品の今週の使用額だけと比べる）で制御する。`claude_worker_quota_guard`（初期値`true`、端末ごとの設定）はClaudeの週次枠の見込み使用率が閾値（100から`claude_worker_quota_margin_percent`を引いた値）を超えた時にClaudeのサブスクリプション接続による新規起動を止めるかを制御する（工程別設定の他の候補と予算内の従量課金による起動は止めない）。`claude_worker_quota_margin_percent`（初期値`10`、端末ごとの設定、0以上100未満の数値）はその余裕幅（%）で、初期値では90%を超えた時に止める。5時間枠の見込みでは止めない。`codex_worker_quota_guard`（初期値`true`、端末ごとの設定）はCodexの週次枠の使用率が取り置きの閾値に達した時に、Codexのサブスクリプション接続による新規起動と新しいturnを止めるかを制御する（他の候補と予算内の従量課金は止めない）。`codex_worker_quota_margin_percent`（初期値は空文字列、端末ごとの設定）はその閾値を100から差し引く幅（%）で、空文字列ならプランごとの値（promaxなら95%、proなら87.5%、proliteなら75%、それ以外は下限の50%）を使う。`claude_code_mode`（初期値`true`）は対話Claude CodeのCode Modeを制御する。`codex_payg_provider`はCodexの`config.toml`に定義したprovider ID 1つ（`openai`も可）を受理し、初期値は空。切替の規則と条件ごとの設定例はガイドに示す（URLは末尾を参照）。`claude_usage_limit_wait`と`codex_usage_limit_wait`は各engineの利用上限で解除を待つ方針であり、never（待たない）、five-hour（5時間上限だけ待つ）、always（全ての利用上限で待つ）を受理する。両方の初期値はfive-hour。`codex_fast_mode`は`auto`・`true`・`false`を受理する。各工程の`*_model`は`<claude|codex|agy>:<model>[/<effort>]`または`opencode:<provider>/<model>[@<effort>]`をASCIIカンマで区切る。effort省略時はmedium。`orchestrate_model`はopencodeを受理しない。Codexの`astra`・`sol`・`terra`・`luna`は起動時に同系列の最新バージョンへ解決し、バージョン付き完全IDは固定する。`serve_host`は待受ホスト、`serve_port`は1〜65535の待受ポート（初期値はLinux等28766、Windows28876）、`remote_hosts`はSSH接続先名のJSON文字列配列を受理し、`atk serve`の次回起動から反映する。\n復元・後始末: 元の値へ戻す場合は同じコマンドで以前の値を設定する。Codexのprovider IDは空文字列を設定して解除する。",
        "epilog": "実行例:\n\n  atk config set execute_model codex:sol/high,claude:opus[1m]/medium\n  atk config set codex_payg_weekly_budget_usd 30\n  atk config set claude_code_mode false\n\n"
        + CONNECTION_GUIDE_NOTICE,
    },
    "atk config add": {
        "summary": "配列設定へ要素を1件追加する",
        "description": "配列設定へ要素を1件追加する。\n\n目的: 配列全体を指定せずVALUEを追加する。\n利用場面: SSH接続先名を1件追加するとき。\n対象と出力: config.jsonへ保存する。既存の要素なら変更せず成功する。\n前提: 現在の配列設定はremote_hosts。配列以外はsetを案内して終了2。\n復元・後始末: removeで要素を削除できる。",
        "epilog": "実行例:\n\n  atk config add remote_hosts remote-host",
    },
    "atk config remove": {
        "summary": "配列設定から要素を1件削除する",
        "description": "配列設定から要素を1件削除する。\n\n目的: 配列全体を指定せずVALUEを削除する。\n利用場面: SSH接続先名を1件外すとき。\n対象と出力: config.jsonへ保存する。不在なら現在の一覧を示して終了2。\n前提: JSON文字列配列の設定を指定する。配列以外はsetを案内して終了2。\n復元・後始末: addで要素を戻せる。",
        "epilog": "実行例:\n\n  atk config remove remote_hosts remote-host",
    },
    "atk config repos": {
        "summary": "repositoryの編集可否とprocess-loop対象・検証OS・系統を管理する",
        "description": "repositoryの扱いを管理する。\n\n目的: repositoriesのJSON mapを操作する。\n利用場面: 編集可否、process-loop対象、検証OS、継続して作業が入るブランチ（系統）を登録するとき。\n対象と出力: ユーザー単位のconfig.jsonを読み書きする。\n前提: 識別子はoriginの正規化URL、originなしは元repositoryの絶対パス。worktreeも同じ扱いとなる。未登録は編集不可。\n復元・後始末: setで以前の属性へ戻し、removeで登録を削除できる。",
        "epilog": "実行例:\n\n  atk config repos list\n  atk config repos add example.org/team/repo --edit awi",
    },
    "atk config repos add": {
        "summary": "未登録repositoryを追加する",
        "description": "未登録repositoryを追加する。\n\n目的: REPOを--edit allow|awi|denyで登録する。\n利用場面: 編集可否を初めて設定するとき。\n対象と出力: ユーザー単位のconfig.jsonを更新する。\n前提: cloneのないURLも登録できる。ローカルパスならoriginを解決する。pathは任意だがprocess-loop対象では同じrepositoryの実在するworktreeが必要。platformsはlinux,windowsのカンマ区切りで、省略時は両方を対象とする。--branchesはoriginに実在するブランチ名のカンマ区切りで、--default-branch（系統を省略したWIの宛先）が必要。--merge-fromは<取り込む側>=<取り込み元>で、取り込む側のリリース前に取り込み元のマージを求める。系統の登録にはpathが必要。系統ごとにWIの宛先とprocess-loopの処理対象が分かれる。\n復元・後始末: repos removeで登録を削除できる。",
        "epilog": "実行例:\n\n  atk config repos add <リポジトリのパス> --edit allow --process-loop --platforms windows\n  atk config repos add <リポジトリのパス> --edit allow --process-loop --branches release-1.x,main --default-branch main --merge-from main=release-1.x",
    },
    "atk config repos set": {
        "summary": "登録済みrepositoryの指定属性を変更する",
        "description": '登録済みrepositoryの属性を変更する。\n\n目的: 指定した属性だけを更新して他の属性を保持する。\n利用場面: 編集可否・ローカルパス・検証OS・系統を変えるとき。\n対象と出力: private-notesに同期先がある場合、パス以外の属性は共有設定へ、パスはこの端末のconfig.jsonへ保存する。別の端末で登録済みのrepositoryは--pathだけでこの端末のcloneを関連付ける。パスはcwd起点の絶対パスへ正規化し、originが登録と違うcloneは拒否する。\n前提: 登録済みの識別子を指定する。--no-process-loopで対象から外す。--branches ""で系統の登録（default_branchの系統と取り込み元を含む）を外す。登録から外した系統を宛先に持つWIはblocked_reason=branch-unregisteredで着手不能になる。\n復元・後始末: 同じ操作で以前の値を設定できる。',
        "epilog": "実行例:\n\n  atk config repos set example.org/team/repo --edit deny --no-process-loop\n"
        "  atk config repos set example.org/team/repo --path <リポジトリのパス>",
    },
    "atk config repos remove": {
        "summary": "repository登録を削除する",
        "description": "repository登録を削除する。\n\n目的: 未登録時の扱い（編集不可）へ戻す。\n利用場面: repositoryを登録対象から外すとき。\n対象と出力: config.jsonの登録を削除する。不在は終了2。\n前提: 登録済みの識別子を指定する。\n復元・後始末: repos addで登録を戻せる。",
        "epilog": "実行例:\n\n  atk config repos remove example.org/team/repo",
    },
    "atk config repos list": {
        "summary": "リポジトリの登録内容を一覧表示する",
        "description": "リポジトリの登録内容を一覧表示する。\n\n目的: edit・path・process_loop・platformsと、系統を登録したrepositoryのbranches・default_branch・merge_fromを確認する。\n利用場面: 編集や設定変更の前に扱いを確認するとき。\n対象と出力: 人の端末では編集可否・巡回対象・検証OSと登録属性を表示する。--json、エージェント環境、標準出力が端末でない場合は従来のJSON mapを返す。\n前提: 登録がなければその旨を表示する（JSONでは空のmap）。\n復元・後始末: 一覧表示だけなら不要。",
        "epilog": "実行例:\n\n  atk config repos list",
    },
    "atk config engine-order": {
        "summary": "工程別モデル候補列のエンジン順を確認・一括で切り替える",
        "description": "工程別モデル候補列のエンジン順を確認・一括で切り替える。\n\n目的: 現在の`execute`・`review`・`review_fast`・`chores`・`chores_fast`・`orchestrate`の6キーに定義されたモデル名とeffortを保ったまま、各工程のエンジンの並び（Claude・Codex・agy）を一括保存し、`write_model`と非モデル設定を保持する。現在の候補列に無いエンジンやモデルは追加しない。`show`の指定時と引数の省略時は、保存せずに5つのエンジン順の並び替え結果を表示する。\n利用場面: 工程ごとのClaude/Codex/agyの優先順位を一括で切り替えるとき。切り替える前に各エンジン順が保存する値を見比べるとき。\n対象と出力: エンジン順の名前を指定した実行だけが工程別候補列を保存し、保存した各キーと値を標準出力へ表示する。`show`の指定時と引数の省略時は設定ファイルを書き換えない。エンジン順ごとに`<名前>:`の行と、保存対象の各キーの`<キー>: <値>`を半角空白2文字で字下げした行を標準出力へ書く。未知の名前は終了コード2で終わり、受理する値を標準エラーへ表示する。\n前提: 引数は`show`、または`codex-balanced`、`codex-near-primary`、`codex-primary`、`claude-balanced`、`claude-primary`のいずれかのエンジン順の名前を指定するか、省略する。\n復元・後始末: 個別に元の値へ戻す場合は`atk config set`を使う。並行して稼働するセッションへも新しい値が波及する。`show`と省略時の表示は状態を残さない。",
        "epilog": "実行例:\n\n  atk config engine-order show\n  atk config engine-order codex-balanced",
    },
    "atk wait-background": {
        "summary": "バックグラウンド実行の終了か期限まで待つ",
        "description": "バックグラウンド実行の終了か期限まで待つ。\n\n目的: 背景のBashや組み込みのAgentだけを待つメインと、期日が待機上限より前にある経過時間の義務を持つメインを、完了通知に加えて期限でも起こす。\n利用場面: Claude Codeで`run_in_background=true`のBashとして起動する。委譲を待つ`atk agents wait`と並べて起動してもよい。\n対象と出力: 指定した出力ファイルのいずれかの末尾に終了状態の行（`[exited with code N]`）が現れたら、そのパスと終了コードをJSONで1行出力して終了コード0で返る。期限までに現れなければ終了コード3で返る。出力ファイルを省略すると期限だけで返る。期限は`--timeout`と`atk agents wait`の待機上限の短い方である。\n前提: 出力ファイルは起動の結果が示した実在の絶対パスで渡す。\n復元・後始末: 読み取りだけを行うため不要。終了コード3では、対象が未終了で期日の義務も無ければ同じコマンドを再発行する。",
        "epilog": "実行例:\n\n  atk wait-background /tmp/claude-1000/project/session/tasks/abc123.output\n  atk wait-background --timeout 600",
    },
    "atk weekly": {
        "summary": "週次の作業を実行し、OSのスケジューラへ定期確認を登録する",
        "description": "Claudeの週間上限に連動する週次作業を実行し、OSのスケジューラへ定期確認を登録する。\n\n目的: 有効な週次作業をClaudeの週間上限のリセットから12時間後に始まる週枠ごとに1回だけ実行する。\n利用場面: `run`は`atk serve`の定期の判定とOSのスケジューラが呼ぶ。`atk serve`を常駐させないホストでは`install`で定時起動を登録し、不要になれば`uninstall`で解除する。\n対象と出力: `run`は最新の週枠で結果のUWIが未保存の作業のうち、このホストで有効なもの（メタ分析、外部情報の調査、設計の点検、画面の巡回）を前景で1件ずつ`atk run-skill`の経路で実行する。リセットを確認できない間は自動起動を見送る。確認できた場合、到来済みの枠のうち最新の1回だけが対象になる。`install`はLinuxでは`atk-weekly.service`と`atk-weekly.timer`をsystemdのユーザー設定へ書いて有効にし、Windowsではタスクスケジューラへ`agent-toolkit-weekly`を登録し、15分ごとに週次の起動条件を確かめる。以前の登録は`install`の再実行で更新する。\n前提: `install`はPATHのうちプラグインの一時配置以外の`atk`か、`--atk-command`の絶対パスを登録する。Linuxの登録はinstall時のPATHを固定する。\n復元・後始末: `uninstall`で登録を解除する。`run`の実行記録は状態ディレクトリの`session-review/weekly/`に残る。",
        "epilog": "実行例:\n\n  atk weekly run\n  atk weekly install\n  atk weekly uninstall",
    },
    "atk agents": {
        "summary": "委譲sessionの待機・通知・一覧・詳細・記録表示を行う",
        "description": "委譲sessionの待機・通知・一覧・詳細・記録表示を行う。\n\n目的: `agents_server`が保持する委譲sessionをCLIから待機、通知または診断する。\n利用場面: バックグラウンドタスクでの終了待機、委譲元への即時通知、保持中sessionの調査を行うとき。\n対象と出力: `wait`は結果を受領する正式な手段、`notify`は実行中通知、`list`と`show`は共有状態ファイルの診断の手段として動作する。\n前提: `wait`と`notify`は対象sessionと同じルートセッションで実行する。直接端末の`list`は有効な全ルートを統合し、`show`はsession IDが一意な場合に所有ルートを解決する。\n復元・後始末: `wait`が回収した結果ファイルと通知ファイルは削除される。追加の結果受領操作は不要である。",
        "epilog": "実行例:\n\n  atk agents wait\n  atk agents list\n  atk agents show <session_id>\n  atk agents logs <session_id> --follow\n  atk run-script cost-metrics -- --only mcp --since YYYY-MM-DD  # MCPの件数・結果（invalid_inputなど）・所要（p95_msなど）",
    },
    "atk agents wait": {
        "summary": "委譲先sessionの終了時の結果と実行中通知を待って回収できた全件を出力する",
        "description": "委譲先sessionの終了時の結果と実行中通知を待って回収できた全件を出力する。\n\n目的: `agents_server`が出力する終了時の結果または実行中通知を待ち、1回の巡回で回収できた全件を標準出力へ書く。委譲先の結果を受け取る主体が残らないまま作業を終えるのを防ぐ。\n利用場面: 委譲先の完了を待ち、結果または実行中通知を受領するとき。完了通知で同じセッションへ再開でき、ホストが背景機能を公開する待機は、対象の種類・件数によらずバックグラウンドタスクで起動する。通知による再開が無い環境とCodexの公開回収は、`agent-toolkit:delegate/references/delegation-waiting.md`「待機区間の構成」に従う。\n対象と出力: 自身の書込主体が所有する結果ファイルと通知ファイルのうち未案内のものを読み、1件1行のJSON Linesで書く。案内済みの終了と通知は後の待機を終わらせない。通知は送信時刻順に本文を返す。所有移譲を受けた担当は、移譲前の経路に残る未案内の分を引き取り、終了が確認できた場合は終了statusを返す。回収行は待機対象の識別子の昇順に並び、`session_id`と、起動時に指定した`label`を持つ。応答待ちは`status: awaiting_reply`の別行で返す行に添え、それだけでは待機を終わらせない。この行は`session_id`と経過秒数を含む`next_action`だけを持つ。終了行は、本文をエスケープを含まないUTF-8のMarkdownとして書いたファイルの絶対パスを`agent_message_path`に持つ。本文ファイルは終了ごとに1つで、会話が分かる場合はセッションのmanaged-tempの`agents-wait/<session_id>.md`（同じsessionの次の終了は`<session_id>-<N>.md`）、分からない場合は呼び出しごとのmanaged-temp内に置く。後続の工程へはこのパスを渡す。人の端末では終了行が同じ本文を`agent_message`にも持つ。最初の待機で起動中sessionと未回収結果を登録簿へ固定し、再発行でも終了時の結果の案内まで対象ごとの待機所有権を保持する。案内した行の鍵と本文の所在は委譲の木のrootごとの`wait-journal/journal.jsonl`（追記記録。古い行は鍵だけを残して畳む）に残り、標準出力を失った時は末尾の行の`row`の`agent_message_path`から本文を読む。未案内の結果と通知は案内の記録への追記まで元の待ち行列に残るため、途中で停止しても失われない。出力の後・記録の前に停止した場合に限り、次の待機が同じ項目をもう一度案内する。終了を確認できない担当は、結果がなく通知だけを回収した場合に`status: running`を返す。引き取った担当について終了は確認できても結果を取り出せない場合は、次の操作を示す。CodexのAPI再試行が600秒を超えて続く対象も、同じ再試行につき1度だけ`status: running`と後任の起動を示す`next_action`で返す。`status: running`の行、待機上限で終わった行、失敗または中断で終了した行は、次に行う操作を`next_action`項目に持つ。エージェント環境の標準出力では、失敗・中断・交代の`次の操作:`と対象の`session_id`を本文と終了行より先に示す。続けて、通知を含む場合は通知件数と送信元session IDを、終了を含む場合は終了件数と、終了行ごとに`終了行:`で始まる1行を書き、終了以外の行（`status: running`など）は通知を除いた1行のJSONで続ける。この行は`session_id`、`label`、`status`、`agent_message_path`の順で始まり、終了行が持つ残りの項目（`error`と`next_action`を含み、`agent_message`と`notices`を除く）を`<項目>=<値>`で続ける。空白を含む値と文字列以外の値は改行を含まないJSONで書く。通知の行の後には通知の本文を、各終了行の直後には`agent_message_path`の本文を、`本文開始: session_id=<識別子>`と`本文終了: session_id=<識別子>`の行で囲んで続ける。本文を加えた標準出力全体が49152バイトを超える本文と、読めない本文ファイルは表示せず、終了行の`agent_message_path`から読む。通知を含む場合は全通知の本文を同じ区切りの行で囲んで本文ファイルと同じ場所の1ファイルへ書き、`通知本文ファイル: <絶対パス>`の1行で所在を示してから、上限に収まる通知の本文だけを続ける。次の操作、見出し、通知本文ファイルの行、終了行、終了以外の行は本文より先に上限へ算入し、通知の件数が増えても必須の行は増えない。通知本文ファイルを書けない場合は、全通知の本文を上限に関わらず標準出力へ続け、標準エラーへ警告と次の操作を書く。標準出力だけで、どの依頼が終了したか、本文、失敗の原因と次の操作まで得られる。本文ファイルは残るため、後続の工程と後続のセッションの判断の入力にできる。\n前提: 待機するsessionを起動した`agents_server`と同じルートセッションで実行する。環境と別名索引からルートを解決できない入れ子MCP起動では、起動応答の`root_session_id`を`--root-session-id`へ渡す。明示値は形式、状態ディレクトリの実在および確認済みのルートsessionとの一致を検証する。待機の成立は、応答のいずれかの行が待機対象の`session_id`を持ち終了statusであることで判定する。待機対象の行が現れない応答は、その対象が未終了であることを示す。`status: running`では同じターン内に同じコマンドを再発行し、終了statusまで待機を継続する。待機対象登録が破損している場合は、その登録を解放して理由を標準エラーへ書き、非0で終了する。ルートsessionとの対応を確認できず一覧が空の場合は、CLIが解決したrootを標準エラーへ書き、MCPの`list`を1回呼び出してから同じコマンドを再実行するよう案内する。対応を確認済みで待機対象が無い場合は、理由を標準エラーへ書き、待機せず終了コード10で終わる。保持中sessionが1件以上ある場合は待機開始から上限秒数まで待ち、上限に達しても終了を回収できなければ終了コード3で終わる。上限はプロンプトキャッシュの保持期間と実行ホストから導出し、保持期間`1h`で1740秒、`5m`で270秒、Claude Codeを確認できないホストで270秒とする。Claude Codeで`CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`の場合は、この上限と540秒の小さい方を使う。Bashの`timeout=600000`を指定して前景で結果を回収する。委譲先セッションでも同じ値を使う。終了コード3の`status: running`の行は、取得できれば担当の開始からの経過秒数を`seconds_since_start`に持ち、`next_action`は各対象の開始からの経過を示す。経過を見込みと比べ、見込みを超えていれば成果物の側（commit、CIのrun、出力ファイル）を観測して進め方を確かめてから同じコマンドを再発行する。対象不在の終了（終了コード10）では、応答待ちがあれば標準出力へその行だけを書き、それ以外は標準出力を空にする。同じコマンドを再発行せずに委譲元の応答を確認する。同じ書込主体の先行する待機が待機上限まで`wait-locks`を持ち続けた場合は、何も取り出さずに終了コード8で終わり、標準エラーが書込主体、対象、案内済みの記録の所在と次の操作を示す。未案内の結果は元の場所に残るため、同じコマンドを再発行する。結果本文のファイルを書けない場合は結果を待ち行列に残したまま理由を標準エラーへ書いて終了コード11で終わり、原因を解消して再発行すると同じ結果を受け取れる。本コマンドは自身の待機上限を持つため、`timeout`、パイプ、他のコマンドとの連結を付けず単独で発行する。回収は結果ファイルの削除を伴い、続行は終了コードで判定するため、パイプや連結は終了コードを覆い隠す。結果本文のファイルの書込が成功してから配送する。\n復元・後始末: 案内した結果ファイルと通知ファイルは、案内の記録への追記の後に待ち行列から削除される。結果を保持しない`stop`とsession登録簿での喪失確定も待機対象登録を解放する。登録簿が終了を示し、未回収の結果も保持中の状態も無い対象も同様に解放し、待機中に全対象がこの状態になった場合は、対象不在として終了コード10で終わる。終了statusとともに本文が届けば、追加の結果受領操作は不要である。まだ回収できない理由があるときは`next_action`に従う。",
        "epilog": "実行例:\n\n  atk agents wait\n  atk agents wait --root-session-id <起動応答のroot_session_id>",
    },
    "atk agents effort": {
        "summary": "自身または直接の子のeffortを1段上げ下げする",
        "description": "自身または直接の子のeffortを1段上げ下げする。\n\n目的: 同じ会話の次turnの推論量を調整する。\n利用場面: 成果や規範量に応じて推論量を調整するとき。\n対象と出力: orchestrateを除くtask/delegateの現在値と変更結果をJSONで返す。端では変更しない。\n前提: upまたはdownを指定する。対象ID省略時は自身、指定時は自身または直接の子だけを受理する。実行中turnは中断しない。自己変更時は現在turn終了後に1回再開する。受理段を確認できないモデルは理由を返す。\n復元・後始末: 逆方向の操作で戻せる。応答不明時は自動で再送せず、atk agents showで現在値を確認する。",
        "epilog": "実行例:\n\n  atk agents effort up\n  atk agents effort down <子のsession_id>",
    },
    "atk agents start": {
        "summary": "MCPツールstartと同じ操作で委譲先を起動する",
        "description": "MCPツールstartと同じ操作で委譲先を起動する。\n\n目的: agents_serverのMCPにつながらない間も、委譲先を起動できるようにする。\n利用場面: MCPの接続を失ったか、別の管理領域へつながってMCPツールが失敗するとき。\n対象と出力: 引数のJSONオブジェクトをMCPツール`start`へそのまま渡し、MCPと同じ結果の本文を標準出力へ書く。結果がエラーなら終了コード1を返す。結果は`atk agents wait`で受け取る。\n前提: 引数の定義は`--schema`で確かめる。呼出元の会話と管理領域は、MCPの転送プロセスと同じ規則で、このCLIの環境と配布物から決まる。管理サービスが起動していなければ実行しない。\n復元・後始末: 応答を失った時は再発行せず、`atk agents list`で起動の有無を確かめる。",
        "epilog": "実行例:\n\n  atk agents start --schema\n  atk agents start --arguments-file /abs/start.json",
    },
    "atk agents start-submit": {
        "summary": "MCPツールstart_submitと同じ操作で、要求IDを付けた起動を1回だけ受け付けさせる",
        "description": "MCPツールstart_submitと同じ操作で、要求IDを付けた起動を1回だけ受け付けさせる。\n\n目的: 起動の応答を失っても同じ担当を二重に起動せず、同じ要求の記録から起動した担当を特定できるようにする。\n利用場面: process-loopのスーパーバイザーなど、再起動や再試行をまたいで同じ起動を照会する呼出元が担当を起動するとき。\n対象と出力: 引数のJSONオブジェクト（request_idとstartと同じarguments）をMCPツール`start_submit`へそのまま渡し、受付の記録（request_status）を標準出力へ書く。起動の完了は待たない。結果がエラーなら終了コード1を返す。\n前提: 引数の定義は`--schema`で確かめる。request_idは呼出元が起動前に決めて保持するUUID v4で、記録は呼出元の会話ごとに持つ。\n復元・後始末: 応答を失った時は別のIDで起動し直さず、`atk agents start-status`で同じIDを照会する。",
        "epilog": "実行例:\n\n  atk agents start-submit --schema\n  atk agents start-submit --arguments-file /abs/submit.json",
    },
    "atk agents start-status": {
        "summary": "MCPツールstart_statusと同じ操作で、要求IDの起動結果を照会する",
        "description": "MCPツールstart_statusと同じ操作で、要求IDの起動結果を照会する。\n\n目的: 受け付けた起動と引き継ぎの成否を、起動の応答を失った後も同じ記録から確かめられるようにする。\n利用場面: `atk agents start-submit`で受け付けた起動か、`handoff_from`の引き継ぎ（要求ID `handoff-<前任のsession_id>`）の結果を確かめるとき。\n対象と出力: 引数のJSONオブジェクト（request_idだけ）をMCPツール`start_status`へそのまま渡し、request_status（not_found、pending、started、failed、unknown）と、startedならsession_idを標準出力へ書く。結果がエラーなら終了コード1を返す。\n前提: 起動を受け付けさせた会話と同じ呼出元の会話で実行する。\n復元・後始末: 読み取りだけで、記録を変えない。",
        "epilog": '実行例:\n\n  atk agents start-status --arguments=\'{"request_id": "<UUID v4>"}\'',
    },
    "atk agents send-message": {
        "summary": "MCPツールsend_messageと同じ操作で委譲先へ追送する",
        "description": "MCPツールsend_messageと同じ操作で委譲先へ追送する。\n\n目的: agents_serverのMCPにつながらない間も、委譲先へ指示を送れるようにする。\n利用場面: MCPの接続を失ったか、別の管理領域へつながってMCPツールが失敗するとき。\n対象と出力: 引数のJSONオブジェクトをMCPツール`send_message`へそのまま渡し、MCPと同じ結果の本文を標準出力へ書く。結果がエラーなら終了コード1を返す。\n前提: 引数の定義は`--schema`で確かめる。呼出元の会話と管理領域は、MCPの転送プロセスと同じ規則で決まる。\n復元・後始末: 配送の成否が未確定と表示された時は再送せず、`atk agents show <session_id>`で確かめる。",
        "epilog": "実行例:\n\n  atk agents send-message --arguments-file /abs/message.json",
    },
    "atk agents kill": {
        "summary": "MCPツールkillと同じ操作で実行中turnを中断する",
        "description": "MCPツールkillと同じ操作で実行中turnを中断する。\n\n目的: agents_serverのMCPにつながらない間も、委譲先の実行中turnを中断できるようにする。\n利用場面: MCPの接続を失ったか、別の管理領域へつながってMCPツールが失敗するとき。\n対象と出力: 引数のJSONオブジェクトをMCPツール`kill`へそのまま渡し、MCPと同じ結果の本文を標準出力へ書く。結果がエラーなら終了コード1を返す。\n前提: 引数の定義は`--schema`で確かめる。\n復元・後始末: 中断した担当の結果は`atk agents wait`で受け取る。",
        "epilog": '実行例:\n\n  atk agents kill --arguments=\'{"session_id": "<session_id>"}\'',
    },
    "atk agents stop": {
        "summary": "MCPツールstopと同じ操作で終了済みsessionを破棄する",
        "description": "MCPツールstopと同じ操作で終了済みsessionを破棄する。\n\n目的: agents_serverのMCPにつながらない間も、終了済みの委譲sessionを破棄できるようにする。\n利用場面: MCPの接続を失ったか、別の管理領域へつながってMCPツールが失敗するとき。\n対象と出力: 引数のJSONオブジェクトをMCPツール`stop`へそのまま渡し、MCPと同じ結果の本文を標準出力へ書く。結果がエラーなら終了コード1を返す。\n前提: 引数の定義は`--schema`で確かめる。\n復元・後始末: 破棄したsessionは継続できず、未受領の終了結果も破棄される。結果は先に`atk agents wait`で受け取る。",
        "epilog": '実行例:\n\n  atk agents stop --arguments=\'{"session_id": "<session_id>"}\'',
    },
    "atk agents notify": {
        "summary": "自分を起動した委譲元へ本文を1件送る",
        "description": "自分を起動した委譲元へ本文を1件送る。\n\n目的: 委譲先が自身のturnを終了せずに委譲元へ本文を1件届ける。委譲元の判断が要る事項を、委譲先の作業を止めずに早く届ける。\n利用場面: 想定外事象、エスカレーションまたは続行できない理由を完了報告より前に通知するとき。\n対象と出力: 環境変数から通知先と送信元を解決し、通知ファイルを1件作成する。\n前提: `AGENT_TOOLKIT_OWNER_SESSION`を保持する委譲先で実行し、本文を`--body`か`--body-file`で渡す。\n復元・後始末: 委譲先を起動した主体が`wait`の結果で受け取ると通知ファイルは削除される。非0で終了した場合は同じ事象を完了報告へ含める。",
        "epilog": "実行例:\n\n  atk agents notify --body='チェックに使うコマンドが未導入で実行できない'",
    },
    "atk agents list": {
        "summary": "保持中の委譲sessionを識別・活動情報とともに一覧表示する",
        "description": "保持中の委譲sessionを識別・活動情報とともに一覧表示する。\n\n目的: 委譲sessionの識別子、名前、モデル、状態と親子関係を一覧表示する。\n利用場面: 識別子を失ったsessionの回復または残作業の調査をするとき。\n対象と出力: 共有状態ファイルを読む。人の端末では、表示するsessionを持つrootと、活動記録のPID・作成時刻が生存を示すrootを見出しにしたツリーを表示し、各session IDの右側へラベルと`engine:model/effort`、直近の行動または進捗（利用上限の解除待ちとAPI再試行はその状態）、経過時間、コンテキスト使用量と状態を並べる。コンテキスト使用量は委譲先の直近のモデルのコンテキストのトークン数（累計課金量ではない）で、`53.5k/5%`のように小数1桁の`k`と、上限が分かる場合は整数の使用率で示す。上限が不明なら使用量だけ、使用量が不明なら使用量を省く。端末幅が狭い場合はsession IDを省略せず右側の説明を短くする。`--watch`は人の端末で約2秒ごとに一覧を描き替え、Ctrl-Cで終了する。エージェント環境と端末以外への出力では`--watch`を拒否する。エージェント環境では同じroot配下のsessionを1行のJSONで返す。エージェント向け一覧は識別子、状態、ラベル、直近操作、結果保留、初回とturnの開始時刻、活動の経過とAPI失敗の診断を返す。コンテキスト使用量は人の端末の表示だけに含め、エージェント環境の出力には含めない。実行条件と委譲プロンプトは`atk agents show`が返す。\n前提: オプション省略時は未回収結果を持たない終了済みsessionを除く。エージェント環境でルートsessionとの対応を確認できず一覧が空の場合は、MCPの`list`を1回呼び出してから再実行する。\n復元・後始末: 読み取りだけを行うため不要。",
        "epilog": "実行例:\n\n  atk agents list\n  atk agents list --include-terminated\n  atk agents list --watch",
    },
    "atk agents show": {
        "summary": "指定した委譲sessionの詳しい状態を表示する",
        "description": "指定した委譲sessionの詳しい状態を表示する。\n\n目的: 1件の委譲sessionの起動条件と現在状態を診断できる形で表示する。\n利用場面: 起動本文、作業場所、モデルまたは停滞状況を調査するとき。\n対象と出力: 共有状態ファイルから指定sessionを読み、単一のJSON文書として標準出力へ書く。`AI_AGENT`・`CODEX_CI`・`CLAUDECODE`・`CURSOR_AGENT`のいずれかが設定されたエージェント環境では空白を含めない1行で書き、それ以外の環境では字下げして書く。コンテキスト使用量を除き、いずれの環境でも値は同じである。活動は`seconds_since_activity`、API失敗は種別、HTTP状態、経過時間を返す。エージェント環境でない場合だけ、観測済みのコンテキスト使用量と上限を`context_tokens`と`context_window`で返し、不明な値の項目は省く。\n前提: 対象と同じルートセッションで実行し、完全なsession識別子を指定する。\n復元・後始末: 読み取りだけを行うため不要。",
        "epilog": "実行例:\n\n  atk agents show <session_id>\n\n実値の取得:\n\n  atk agents list",
    },
    "atk agents logs": {
        "summary": "Claude CodeとCodexのセッション記録を表示・markdown出力する",
        "description": (
            "Claude CodeとCodexのセッション記録を表示・markdown出力する。\n\n目的: 保存済みセッションの発話と操作を読み、markdownへ出力する。\n"
            "利用場面: 1件の経過を調べるか、複数の記録をまとめて保存するとき。\n"
            "対象と出力: Claude Codeの親・サブエージェント、Codex、agents_serverが保存したAntigravity・OpenCodeの出力を扱う。"
            "形式を省略した場合は時刻・種別・本文をtextで表示する。"
            "text表示は`--verbose`を付けない場合に会話の流れを要約し、ツール呼び出し・成功したツール結果・思考を除いて各本文を2000文字で切り詰める。"
            "`--verbose`は全イベントを全文で表示する。どちらも項目の間に空行を1行置く。`--format markdown`では会話とツールの詳細を描画する。"
            "`--all`と`--project-dir`はClaude Codeの親とCodexの記録を一括選択し、`--output-dir`は1件1ファイルへ保存する。\n"
            "前提: ローカルのセッション記録の読取権限を持つ。Antigravityを直接起動した会話DBは対象外。"
            "`--follow`は単一IDのtext表示でだけ使い、Ctrl-Cで終了する。`--verbose`はtext表示でだけ使う。\n"
            "復元・後始末: 出力ファイルは上書きせず、不要ならユーザーが保存先から削除する。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk agents logs <session_id>\n"
            "  atk agents logs <session_id> --verbose\n"
            "  atk agents logs <session_id> --format markdown\n"
            "  atk agents logs --all --format markdown --output-dir <保存先の絶対パス>\n"
            "  atk agents logs --project-dir <プロジェクトの絶対パス> --latest 3 --format markdown\n"
            "  atk agents logs <session_id> --follow\n\n実値の取得:\n\n  atk agents list"
        ),
    },
    "atk agents-exit-session": {
        "summary": "現在の対話CLI本体を識別して終了を要求する",
        "description": "現在の対話CLI本体を識別して終了を要求する。\n\n目的: 現在の対話CLI本体だけへ安全に終了を要求する。\n利用場面: 完了報告後に現在のセッションを自律終了するとき、または未完了成果を保存して同じセッションIDの再開を予約した後に再起動するとき。\n対象と出力: プロセス祖先、実行ファイルおよび開始情報が現在の対象と一致するかを再度確認する。同じセッションIDの保存済み再開予約がある場合は、ターンの完了を待たず一致した単一PIDへ終了要求を送る。予約は消費せず、完了とも記録しない。それ以外のFunction hooksが読み込まれたClaude Codeでは`exit_requested`を返し、ターンの完了後に`/exit`を実行する。未読込のClaude CodeとCodexでは一致した単一PIDへ従来の停止方式で要求する。標準出力へ機械可読な実行記録を返す。\n前提: 呼び出し元の入力からPIDやsession識別子を受け取らず、現在の対話CLIを祖先から識別する。\n復元・後始末: 識別できない環境では停止しない。対話CLIでの終了操作だけを条件付きで案内する。",
        "epilog": "実行例:\n\n  atk agents-exit-session\n  atk agents-exit-session --after-completion  # 対象の対話起動で送達済みの完了報告がある場合だけ /exit を要求する",
    },
    "atk lane": {
        "summary": "レーン資源の作成と回収を管理する",
        "description": "レーン資源の作成と回収を管理する。\n\n目的: 専用worktree・branchを、リポジトリ・統合先ごとの固定の枠（lane-01〜上限）と、その枠を使うWIの割当で登録し、使い終えた資源を持ち主の会話に依らず回収する。\n利用場面: process-wiとprocess-loopのレーンを準備・統合・回収するとき、残存資源を再回収するとき。\n対象と出力: createは準備済み資源とrecord_path、表示番号display_lane、deleteはremoved・retainedとresult_pathをJSONで返す。登録は状態ディレクトリのlanes/<リポジトリと統合先の識別子>/へ置き、回収結果は専用資源の外のmanaged-tempへ保存する。delete --listは全ての登録を読み、削除しない。delete --lane <割当識別子>は指定した割当だけを同じ条件で回収する。\n前提: 書き込む操作（create・integrate・recover・delete --discard）は、割当のWIを別の会話がリース中なら拒否する。操作する会話は環境から解決し、--session-idで指定もできる。\n復元・後始末: 利用が終わった割当をdeleteで回収する。通常終了時はagents-exit-sessionが同じ条件で回収する。保持した対象は結果の理由を解消してdeleteを再実行する。",
        "epilog": "実行例:\n\n  atk lane create --repo <リポジトリの絶対パス> --base-branch develop --lane lane-01 --selection-file <選定YAMLの絶対パス>\n  atk lane delete",
    },
    "atk trial-worktree": {
        "summary": "試行用worktreeを所有者と処分条件の登録付きで作成・回収する",
        "description": "試行用worktreeを所有者と処分条件の登録付きで作成・回収する。\n\n目的: レビュー・検証・測定・評価のために一時的に作るworktreeと専用ブランチを、作成時に所有者と処分条件へ対応付け、使い終えたら回収する。\n利用場面: 対象worktreeを変えずに別のHEADで検証・測定するとき、レーン内の群に分けて実装するとき。レーン本体（atk lane create）、レーン外の隔離実装、ユーザーが任意に作るworktreeには使わない。\n対象と出力: createはmanaged-temp内に作成し、id・path・refをJSONで返す。finishは処分の可否を照合してGitで除去し、path・removed・reasonをJSONで返す。登録は状態rootの.sweep/trial-worktrees/へ置く。\n前提: 所有者は祖先の対話CLI本体（取得できなければ--owner-pid）。無視対象のファイルは試行の生成物として捨て、追跡ファイルの変更・未追跡ファイル・合成コミットは--discardを指定した時だけ捨てる。\n復元・後始末: 所有者の終了や中断で残った試行は、managed-tempの日次掃引とatk lane deleteが同じ判定で再試行する。--holdの試行は所有者の終了後もfinish --consumedまで保持する。Gitのロック、稼働中の利用、記録後の変更、別のworktreeやrefからの参照がある試行は保持する。",
        "epilog": "実行例:\n\n  atk trial-worktree create <managed-temp内の絶対パス> --repo <元のworktree> --base <完全OID>\n  atk trial-worktree finish <id> --expected-path <作成先の絶対パス>\n  atk trial-worktree finish <id> --discard --expected-path <作成先の絶対パス>",
    },
    "atk trial-worktree create": {
        "summary": "試行用worktreeを作成して所有者と処分条件を登録する",
        "description": "試行用worktreeを作成して所有者と処分条件を登録する。\n\n目的: Gitの共通ディレクトリ、作成先、初期OID、専用ref、所有者を、worktreeの作成前に登録する。\n利用場面: レビュー対象HEADや測定用の基点を、元のworktreeを変えずに取り出すとき。\n対象と出力: --branchを指定すると専用ローカルブランチrefs/heads/atk-trial/<id>を作り、省略するとdetachedで作る。--discardを指定すると、finishを経ずに残った場合も試行内の変更を捨てて回収してよいと登録する。id・path・refをJSONで返す。\n前提: 作成先はmanaged-temp内の未存在のパスで、親ディレクトリが存在すること。別のworktreeや既存の試行と重ねない。\n復元・後始末: 使い終えたらfinishで回収する。作成の途中で中断した場合も、登録から作成した範囲だけを再試行で回収する。",
        "epilog": "実行例:\n\n  atk trial-worktree create <managed-temp内の絶対パス> --repo <元のworktree> --base <完全OID>\n  atk trial-worktree create <managed-temp内の絶対パス> --branch --hold\n  atk trial-worktree create <managed-temp内の絶対パス> --base <完全OID> --discard",
    },
    "atk trial-worktree finish": {
        "summary": "試行用worktreeの使用を終え、処分条件を満たせば回収する",
        "description": "試行用worktreeの使用を終え、処分条件を満たせば回収する。\n\n目的: 所有者の使用終了を記録し、Gitの登録・refと稼働中の利用を照合してから、Gitでworktreeを除去し専用refを削除する。\n利用場面: 試行の消費工程（検証、結果の受領、採点など）が全て終わったとき。\n対象と出力: path・removed・reasonをJSONで返す。回収できなかった場合は終了コード1とし、保持の理由をreasonに示す。\n前提: --discardは試行の中の追跡ファイルの変更・未追跡ファイル・未統合の合成コミットを捨ててよい時だけ指定する。--discardで記録した状態から後で変わった内容は保持する。--holdで作った試行は--consumedが必要。\n復元・後始末: 保持された試行は理由を解消して同じfinishを再実行するか、日次掃引の再試行に任せる。",
        "epilog": "実行例:\n\n  atk trial-worktree finish <id> --expected-path <作成先の絶対パス>\n  atk trial-worktree finish <id> --consumed --discard --expected-path <作成先の絶対パス>",
    },
    "atk worktree-stash": {
        "summary": "worktree固有refへ変更を退避する",
        "description": "worktree固有refへ変更を退避する。\n\n目的: 複数のworktreeが共有する`refs/stash`を直接操作せず、退避物をworktree固有のrefへ記録して安全に扱う。\n利用場面: 並行して別のworktreeが動く環境で、承認された退避が必要になったとき。\n対象と出力: 現在のworktreeの未コミット変更と未追跡ファイルを`refs/worktree/<ラベル>`へ記録し、またはそのrefを削除する。共有する`refs/stash`は変更しない。\n前提: カレントディレクトリがGitの作業ツリーであること。private-notesの作業ツリーでは実行しない。\n復元・後始末: 復元は`git stash apply --index refs/worktree/<ラベル>`で行い、不要になったrefは`atk worktree-stash drop`で削除する。",
        "epilog": "実行例:\n\n  atk worktree-stash save --label <ラベル>\n  git stash apply --index refs/worktree/<ラベル>\n  atk worktree-stash drop refs/worktree/<ラベル>\n\nprivate-notesリポジトリの作業ツリーは本コマンドの対象にしない。private-notesの未コミットのキュー操作は`atk wi commit`で確定する。",
    },
    "atk worktree-stash save": {
        "summary": "現在worktreeの変更をworktree固有refへ退避する",
        "description": "現在worktreeの変更をworktree固有refへ退避する。\n\n目的: 現在のworktreeの未コミット変更と未追跡ファイルを、worktree固有のref`refs/worktree/<ラベル>`へ記録し、共有する`refs/stash`からは取り除く。\n利用場面: 複数のworktreeが並行する環境で退避が必要なとき。通常の`git stash push`は全worktreeが共有する`refs/stash`を動かすため用いない。\n対象と出力: Git共通ディレクトリの固定ロックを取得し、退避を作成してworktree固有refへ記録し、作成した共有stashを取り除く。記録したref名を標準出力へ書く。退避の対象が無い場合と同じ名前のrefが既にある場合は終了コード2を返す。\n前提: `--label`はrefとして有効な文字列で指定する。private-notesリポジトリの作業ツリーでは実行できない。\n復元・後始末: `git stash apply --index refs/worktree/<ラベル>`で復元し、不要になったら`atk worktree-stash drop refs/worktree/<ラベル>`で削除する。途中で失敗した場合は退避物を削除せず、復旧に使う識別子を標準エラーへ書く。",
        "epilog": "実行例:\n\n  atk worktree-stash save --label=before-rebase",
    },
    "atk worktree-stash drop": {
        "summary": "指定した退避を削除する",
        "description": "指定した退避を削除する。\n\n目的: worktree固有refまたは共有stashの退避物を、固定ロック下で現在指しているOIDを解決してから削除する。\n利用場面: 復元済み、または不要と判断した退避物を取り除くとき。\n対象と出力: Git共通ディレクトリの固定ロックを取得し、指定した識別子が現在指すOIDを解決する。worktree固有refは解決したOIDを条件に削除し、その間に他の処理がrefを書き換えていた場合は削除せず失敗する。共有stashは`git stash drop`で削除する。削除した識別子を標準出力へ書く。識別子が存在しない場合は終了コード2を返す。\n前提: 識別子は`refs/worktree/<ラベル>`か`stash@{<番号>}`の形式で指定する。private-notesリポジトリの作業ツリーでは実行できない。\n復元・後始末: 削除した退避物は復元できない。復元が必要な内容は、削除の前に`git stash apply`で取り出す。",
        "epilog": "実行例:\n\n  atk worktree-stash drop refs/worktree/before-rebase",
    },
}

HELP["atk agents"]["description"] += (
    "\n操作の分担: 開始はMCPサーバーagents_serverのstart、追送はsend_message、実行中turnの中断はkill、"
    "終了済みsessionの破棄はstopを呼び出す。引数は各MCPツールの公開説明で確認する。"
    "MCPにつながらない間は、同じ操作を`atk agents start`・`send-message`・`kill`・`stop`で行える。"
    "操作権限の要求・取消はpermissions、ユーザー画面への本文表示はsend_to_user、"
    "表示前の確認はsend_to_user_preflight、"
    "会話圧縮の予約はcompact_conversation、同一会話への変更反映予約はapply_runtime_changesを使う。"
    "`handoff_from`で一時操作を引き継いだ子の通知・終了結果はcollect_handoffで回収する（所有を引き取った子は対象外）。"
    "終了した前任の子や孫の所有の引き取りはtransfer_ownershipで行う。"
    "これらはMCPにつながっている会話そのものに作用するため、CLIから実行できない。"
    "CLIはwaitで自分が起動した子と所有を引き取った子の待機・回収、notifyで委譲元への通知、"
    "listで一覧、showで詳細、logsで記録の表示を行う。"
)
HELP["atk lane integrate"]["description"] += (
    "\n検証の再利用: manifestの任意のverification_recordsへ保存済み実行記録JSONの絶対パス配列を渡す。"
    "同じcleanなHEAD・argv・cwd・Pythonと環境の実行条件で終了0となり、両出力が保存されている成功だけ再利用する。"
    "範囲検証が候補外から読むファイルや内側で呼ぶ実行ファイルは、任意のverification_input_filesへ絶対パスの配列で渡す。"
    "入力の変化と同定不能時は範囲検証を再実行する。"
    "条件差・欠損・未完了・失敗した検証は実行する。--restart-reviewは最新統合先へ追随し検証して統合する。"
    "\n並行する統合: merge・検証・最終化は同じレーンの操作だけを排他し、統合先HEADの一致の確認とfast-forwardだけを"
    "同じ統合先への全レーンで直列にする。統合先が準備の時点から進んでいた場合は統合先を変えず、"
    "target_advancedを返して終了1とする。同じ入力に--restart-reviewを付けて現在HEADで再開する。"
    "その実行がGit統合の後の最終化で止まったら、--restart-reviewを外して同じmanifest・--reviewed-headで再開する。"
    "\n競合の解消: mergeが競合で止まったら両側の要求を保って解消しmerge commitを作成する。"
    "新しい解消差分を影響するWIへ記録し、レビュー後に現在HEADと--restart-reviewで再開する。"
    "\n担当集合: 初回と再開の両方で、メインが保持する現在の合意済み書込担当一覧の実session ID全要素を"
    "--writer-sessionへ1件ずつ反復指定する。--session-idは割当のWIのリースと照合する操作する会話を指す。"
    "担当の追加・交代後は合意済み一覧を更新し、再開にも更新後の全要素を渡す。"
    "\n処置済みWI: manifestの任意のprocessed_wisへ、今回の統合で処置したWI名をwisの中から重複なく渡す。"
    "未着手のWIと部分統合後も処理を続けるWIは入れず、処置が無ければ空配列とする。省略するとwisの全件を処置済みとする。"
    "選定にはこの集合だけを統合済みと記録し、レーンの全WIが統合済みになった時だけレーンも統合済みとする。"
    "Git統合後と選定の記録後は変更できない。"
    "\n選定への追加: 受理済みの入力で同じ統合を再開する時は、同じレーンへ後から割り当てられたWIをmanifestへ足さず、"
    "受理時のWIだけを処置して追加分は次の割当に残す。--restart-reviewと新しい統合では現在の割当と照合する。"
    "\nWI本文の版: manifestの任意のwi_revisionsへ、今回処置する通常AWIのファイル名と着手時に読んだ本文の版"
    "（`atk wi show --revision-only <ファイル名>`のrevision）の対応を渡す。合成候補では取り込む全レーンの分をまとめる。"
    "fast-forwardの直前に`atk wi show --expect-revisions`で1回の同期で照合し、再開でも照合し直す。"
    "不一致なら統合先を変えないので、`atk wi show --with-revision <ファイル名>`で現行本文を取り直して再計画・再レビューの要否を決める。"
    "wisの採否のargv（`atk wi adopt`・`atk wi reject`）にも`--expect-revision <同じ版>`を付ける。"
    "\nリポジトリの検証: 統合先か候補のcommitのpyproject.tomlが[tool.agent-toolkit.lane-integration]のverification（argv配列）を持てば、"
    "Git統合を伴う統合でCLIが末尾に統合先の完全OIDを付けて候補のworktreeで毎回実行する。"
    "manifestの検証が成功してもこれが失敗すれば統合先を進めない。"
    "依頼やmanifestの書き方に依らないため、レビューの検証記録の照合など統合の前に必ず通す検査をここへ置く。"
    "argvに--verification-manages-slotがあればコマンド自身が共有枠を取り、無ければCLIが取る。"
)
HELP["atk wi add"]["description"] += (
    "\n冷却期限: 通常AWIは--cooldown-untilへタイムゾーン付きISO 8601日時を指定し、"
    "初回保存から期限を持たせる。複数の--body-fileへ同じ期限を保存する。"
    "空・不正日時・タイムゾーンなし、UWI・--batchとの併用は拒否する。"
    "\nfrontmatter: UWIのtype・scope・question_type・choicesは引数と同値なら受理し、不一致は保存前に拒否する。"
    "cooldown_untilなどの予約キーは本文で指定できない。廃止済みのキー（confirmationなど）は通常投入時に保存しない。"
    "--batchによる移行・復元では原文を保持する。"
    "作業完了報告は`--question-type post-approval`で表題（H1）を`# 報告:`で始め、inboxへ回答待ちとして保存する。"
    "報告には質問の根拠（判断材料の2行）を求めない。`--question-type report`は回答を求めない通知で、adoptedで保存する。"
    "run-skillの実行中（AGENT_TOOLKIT_RUN_SKILL_IDがある）に`source: run-skill`の作業完了報告を新しく保存する時、"
    "本文にrun_skill_reportが無ければ`run_skill_report: true`を補い、成功出力に示す。本文の明示値は優先する。"
    "scopeは補わないので、起動時と同じ範囲を指定する。"
    "\n保留での保存: --holdはAWIをholdへ保存し、inboxを経ずに自動処理の対象から外す。"
    "`atk wi unhold`でinboxへ戻す。UWI・--batch・--process-wi-timingとの併用は拒否する。"
    "\n単回実行の対象: --process-wi-timingはprocess-wiの単回実行で、AWIを実行の対象へ加える（this-run）か"
    "キューに残す（next-run）かを指定する。常駐のprocess-loopには対象の区切りが無いため指定せず投入し、指定は警告して無視する。"
)
HELP["atk worktree-stash save"]["description"] += (
    "\nGC保護: 作成した退避はworktreeとラベルごとの共有refでも保護し、その成立後に今回の共有stashだけを取り除く。"
    "共有保護に失敗した場合は共有stashを保持する。"
)
HELP["atk worktree-stash drop"]["description"] += (
    "\n共有保護の回収: 固有refを先に削除してから対応する共有保護を削除する。"
    "途中失敗で共有保護だけ残った場合も同じ識別子で再試行できる。他worktreeの同ラベル退避は変更しない。"
)
HELP["atk worktree-stash"]["description"] += (
    "\nGC保護と回収: saveは退避を共有refでも保護する。"
    "復元後のdropは固有refと対応する共有保護を回収する。update-dotfilesはpull前に旧update-dotfiles退避を保護し、"
    "今回の退避だけ復元成功後に回収する。"
)
HELP["atk wi show"]["description"] += (
    "\n全文を保存した場合は、保存先・行数の後に、記入欄がある項目を"
    "`記入欄: <ファイル名> <見出し> あり 開始行: <N>`で示し、記入欄が無い項目は`記入欄なし: <N>件`で件数を示す。"
    "保存案内を含めて49152バイト以内なら全件を示す。"
    "超える場合は、記入欄がある項目の全件数・先頭最大20件・全件を保存した索引ファイルの絶対パスを返す。"
    "必要なファイル名を索引から探し、示された開始行から保存先の本文を読む。"
    "記入欄が無い項目が0件の場合は件数の行を書かない。"
    "見出しはAWIの`## ユーザーコメント`かUWIの`## 回答`、開始行は保存先での1始まりの行番号である。"
    "\n節の照会: --section H2は反復指定でき、指定したH2節の本文を読む。"
    "指定しない場合は本文全体を読み、--summary-onlyは要約だけを返す。"
)
HELP["atk wi add"]["description"] += (
    "\ntarget_repo: cwdのoriginと同値のURL、未登録のURLおよびローカルパスを受理する。"
    "cwdのorigin以外の登録remoteのURLは警告付きで受理する。"
)

HELP["atk wi verify-merge"]["description"] += (
    "\n\n作業ブランチがpush CIの対象外の場合:\n"
    "同じOIDの手動CIもpush起点のCIと同じに判定する。CI実行が無く、取り込み先のpushでCIが動くと確認できた時は、公開工程でCI成功を確認するよう情報行で示す。\n"
    "取り込み先でCIが動くと確認できない時は、対象OIDで行った同等の検証の記録を`merge_local_verification`へ絶対パスで指定する。\n"
    "記録には`target_repo`、`commit`、実際の`argv`、`exit_code`、出力の絶対パス`output`とSHA-256の`output_sha256`、独立コンテキストレビュー返却の絶対パス`review`を含める。\n"
    "独立コンテキストレビューは実行した検査の同等性を確かめ、未解決0件の対象OIDの返却へ、行頭の空白を除いた次の行を入れる。\n"
    "  同等検証記録SHA-256: <記録ファイルのSHA-256>\n"
)
HELP["atk wi show"]["description"] += (
    "\n\n外部更新後の取得:\n"
    "1. ユーザーからキュー項目の外部更新（回答、投入、コメント、編集、状態遷移など）を知らされたら強制同期して取得する。\n"
    "  atk wi show <ファイル名> --pull\n"
    "   項目を特定するための一覧も`atk wi list --pull`で取得する。\n"
    "   同期しても項目が無いか更新前のままなら、送信側の保存が終わっていない可能性がある。\n"
    "   次の確認時点を`agent-toolkit:delegate/references/delegation-waiting.md`「外部サービスの状態変化を待つ場合」で決める。\n"
    "   その時点で、特定済みなら`atk wi show <ファイル名> --pull`を、未特定なら同じ抽出条件の`atk wi list --pull`をやり直す。\n"
    "   同期の成功と更新内容の到達は分けて扱う。\n"
    "   通常の軽い参照、投入前の回答済みUWIとの整合確認、同期済みの候補の定期的な参照は、強制同期の対象から外す。\n"
    "   private-notesへの直接のGit操作は`agent-toolkit:manage-wi/references/states-and-dependencies.md`「対象リポジトリとprivate-notesの区別」に従う。\n"
    "2. 投入済みのWIへ着手する前にも、`agent-toolkit:draft-wi/references/wi-saving.md`「保存前の確認」の手順2で回答済みUWIとの整合を確かめる。\n"
    "3. 投入済みの項目は、目的、変更内容、原因分析、固有の補足条件から完成状態を導き、旧形式の節も読んで対象を確定する。\n"
    "   任意の節や引用位置の記録を省いた本文も、書かれた内容から着手できる。\n"
    "4. キューの原文の変化への追加の対策（原文のスナップショット、ハッシュや差分の比較、変化時の処理の遮断やUWI化）は設けず、既存の取得機能を使う。\n"
    "   検収のための一時的な原本の保存は、この対策と別に扱い、使ってよい。\n"
)
HELP["atk wi add"]["description"] += (
    "\n\nAWIの根拠を測定するとき:\n"
    "測定の後に、対象リポジトリの作業ツリーを測定前の状態へ必ず戻す。\n"
    "\n"
    "1. 環境変数、コマンドライン引数、別名の一時設定ファイルなど、Gitの追跡対象を変えない手段を優先する。\n"
    "2. 追跡対象を一時的に変える時は、測定の前に`git status --porcelain=v1`の出力と変更するファイルの内容を退避する。\n"
    "   変更するファイルか、測定で書き換わりうるパスに既存の差分がある時は、`atk trial-worktree create`で作った検証用worktreeの中で測定し、測定後に`atk trial-worktree finish`で回収する。\n"
    "3. 元の作業ツリーで測定した時は、変えたファイルを退避した内容で戻す。\n"
    "   `git -c submodule.recurse=false checkout`と`git clean`は、測定前に差分が無かったパスだけに実行し、初期化済みのサブモジュールのHEAD、ブランチ、作業内容を保つ。\n"
    "4. 測定後の`git status`が退避した測定前の状態と合わない時は、後続へ進まず、差分の内容と退避先のパスをユーザーへ報告する。\n"
)

for _command in ("atk wi list", "atk wi show", "atk wi grep"):
    HELP[_command]["description"] += (
        "\n重要フラグ: --important yesで重要項目、--important noで非重要項目へ限定する。"
        "--important allと省略時は全項目を対象とする。"
    )
HELP["atk wi show"]["description"] += "重要フラグの限定は--all指定時に適用する。"
HELP["atk config list"] = HELP["atk config show"]
HELP["atk config set"]["description"] += (
    "\n`--account <claude|codex>:<識別子>|current`は、`claude_worker_quota_guard`・`claude_worker_quota_margin_percent`・"
    "`claude_usage_limit_wait`（Claudeのアカウント）と`codex_worker_quota_guard`・`codex_worker_quota_margin_percent`・"
    "`codex_usage_limit_wait`・`codex_fast_mode`（Codexのアカウント）を、"
    "共有設定の`account_settings`の表のアカウントの行へ書く。`current`はそのキーのengineで直近に観測したアカウントを指す。"
    "`--account`と`--clear`でその行のキーを消し、従来の保存値へ戻す。行の無いアカウントは従来の保存値を使う。"
    "環境変数と一時指定は行より優先する。`account_settings`を直接書き換える操作もユーザーの指示がある時だけ行う。"
)
HELP["atk config get"]["description"] += (
    "\n`--account <claude|codex>:<識別子>|current`を付けると、アカウントごとの値を持てるキーについて、そのアカウントの実効値を返す。"
)

HELP["atk config set"]["description"] += (
    "\nパス型のserve_*とenvファイル設定は、空文字を保持し相対パスと~をcwd基準の絶対パスへ正規化する。repositoriesは識別子をキーとするJSON mapで、edit（allow/awi/deny、必須）・path（任意）・process_loop（真偽、省略時false）・platforms（linux/windowsの配列、省略時は両方）を持つ。全体setにもreposと同じ検証を適用する。"
)

HELP["atk wi grep"]["description"] += (
    "\n複数パターン: -e PATTERN・--regexp PATTERNを反復指定すると、各Python正規表現を独立に評価し、"
    "いずれかに一致する行を1回だけ出力・計上する。-Fと-iは全パターンへ適用する。"
    "位置引数PATTERNと-eは併用できないため、複数語はすべて-eで渡す。"
    "空パターンは各行に一致する。パターン未指定・-eの値欠落・不正な正規表現は終了コード2となる。"
)
HELP["atk wi grep"]["epilog"] += '\n  atk wi grep -F -e "worktree-stash" -e "stash-pop" --state=active'

_STATE_CHANGE_RESULT_LINE = "状態変更が成立した実行は標準出力の1行目へ`成功: `で始まる行を書く。非0で終了する実行は標準エラーへ`失敗: `で始まる行を書く。"
_VALUE_OUTPUT_RESULT_LINE = (
    "成功結果は標準出力の値と構造化データで返す。非0で終了する実行は標準エラーへ`失敗: `で始まる行を書く。"
)
_READ_ONLY_RESULT_LINE = "成功行は書かない。非0で終了する実行は標準エラーへ`失敗: `で始まる行を書く。"


BULK_TRANSITION_COMMANDS = (
    "atk wi start-processing",
    "atk wi hold",
    "atk wi unhold",
    "atk wi return-to-inbox",
    "atk wi adopt",
    "atk wi reject",
)

_BULK_TRANSITION_OUTPUT = "`--all`では`wi list`と同じ`--type`、`--status`、`--answered`および`--source`で候補を限定し、確認を求める場合だけ操作の前に候補を一覧表示する。"
_BULK_TRANSITION_PRECONDITION = "個別指定ではFILENAMEを1個以上、一括操作では--allと--target-repoを指定する。"


def _with_result_line(description: str, result_line: str) -> str:
    marker = "\n前提: "
    head, separator, tail = description.partition(marker)
    if not separator:
        return f"{description}{result_line}"
    return f"{head}{result_line}{separator}{tail}"


def _with_bulk_transition_help(description: str) -> str:
    marker = "\n前提: "
    head, separator, tail = description.partition(marker)
    if not separator:
        return f"{description}{_BULK_TRANSITION_OUTPUT}"
    return f"{head}{_BULK_TRANSITION_OUTPUT}{separator}{_BULK_TRANSITION_PRECONDITION}{tail}"


for _command in BULK_TRANSITION_COMMANDS:
    HELP[_command]["description"] = _with_bulk_transition_help(HELP[_command]["description"])


for _command, _result_line in (
    *((command, _STATE_CHANGE_RESULT_LINE) for command in _outcome.STATE_CHANGE_COMMANDS),
    *((command, _VALUE_OUTPUT_RESULT_LINE) for command in _outcome.VALUE_OUTPUT_COMMANDS),
    *((command, _READ_ONLY_RESULT_LINE) for command in _outcome.READ_ONLY_COMMANDS),
):
    HELP[_command]["description"] = _with_result_line(HELP[_command]["description"], _result_line)


class JapaneseHelpFormatter(argparse.HelpFormatter):
    def _format_usage(self, *args: Any, **kwargs: Any) -> str:
        return super()._format_usage(*args, **kwargs).replace("usage: ", "使い方: ", 1)

    def _split_lines(self, text: str, width: int) -> list[str]:
        return textwrap.wrap(text, width, break_long_words=False, break_on_hyphens=False)

    def _fill_text(self, text: str, width: int, indent: str) -> str:
        wrapper = textwrap.TextWrapper(
            width=width,
            initial_indent=indent,
            subsequent_indent=indent,
            break_long_words=False,
            break_on_hyphens=False,
        )

        return "\n".join(
            f"{indent}{line}" if line.startswith("  ") else wrapper.fill(line) if line else "" for line in text.splitlines()
        )


_MCP_ONLY_AGENTS_OPERATIONS = (
    "permissions",
    "send_to_user",
    "send_to_user_preflight",
    "compact_conversation",
    "apply_runtime_changes",
    "collect_handoff",
)


class GuidedSubcommandParser(argparse.ArgumentParser):
    @typing.override
    def _check_value(self, action: argparse.Action, value: Any) -> None:
        if action.dest == "agents_subcommand" and value == "send_message":
            raise argparse.ArgumentError(
                action, "CLIでの追送はsend-messageです。次の操作: `atk agents send-message --schema`で引数を確かめて実行する"
            )
        if action.dest == "agents_subcommand" and value in _MCP_ONLY_AGENTS_OPERATIONS:
            raise argparse.ArgumentError(
                action,
                f"{value}はMCP専用操作です。次の操作: MCPサーバーagents_serverの{value}の公開説明で引数を確認し、そのツールを呼び出す。"
                f"Codexではfunctions.execの中でtools.mcp__agents_server__{value}(...)を呼ぶ。"
                "名前と引数は同じexec内のALL_TOOLSで確かめる",
            )
        super()._check_value(action, value)

    @typing.override
    def parse_known_args(  # type: ignore[override]  # ty: ignore[incompatible-method-override]
        self,
        args: Sequence[str] | None = None,
        namespace: argparse.Namespace | None = None,
    ) -> tuple[argparse.Namespace, list[str]]:
        supplied = list(sys.argv[1:] if args is None else args)
        initial_values = vars(namespace).copy() if namespace is not None else {}
        parsed, remaining = super().parse_known_args(supplied, namespace)
        assert parsed is not None
        if remaining:
            if "--" in supplied:
                separator = supplied.index("--")
                trailing = remaining[1:] if remaining[0] == "--" else remaining

                if (
                    trailing
                    and supplied[-len(trailing) :] == trailing
                    and len(trailing) <= len(supplied) - separator - 1
                    and self._is_option_sequence(trailing)
                ):
                    if namespace is not None:
                        vars(namespace).clear()
                        vars(namespace).update(initial_values)
                    consumed = supplied[separator + 1 : -len(trailing)]
                    reordered = [*supplied[:separator], *trailing, *(["--", *consumed] if consumed else [])]
                    return self.parse_known_args(reordered, namespace)
            rejected = next((value for value in remaining if value != "--"), "--")
            if not rejected.startswith("-"):
                positionals = [
                    str(action.metavar or action.dest)
                    for action in self._actions
                    if not action.option_strings and action.nargs != argparse.PARSER
                ]
                accepted = "・".join(positionals) if positionals else "なし"
                self.error(f"余った位置引数: {rejected}。{self.prog}が受け取る位置引数は{accepted}")
            self.error(f"解釈できない引数: {remaining[0]}。{self._accepted_form()}")
        return parsed, remaining

    def _is_option_sequence(self, arguments: list[str]) -> bool:
        index = 0
        while index < len(arguments):
            name, separator, _value = arguments[index].partition("=")
            action = self._option_string_actions.get(name)
            if action is None:
                return False
            index += 1
            if separator:
                continue
            pattern = "".join("O" if self._parse_optional(value) else "A" for value in arguments[index:])
            try:
                index += self._match_argument(action, pattern)
            except argparse.ArgumentError:
                return False
        return True

    def _accepted_form(self) -> str:
        options = sorted(option for option in self._option_string_actions if option.startswith("--") and option != "--help")
        accepted = "・".join(options) if options else "なし"
        return f"{self.prog}が受理するオプションは{accepted}"


def _configure_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser._positionals.title = "位置引数"  # pylint: disable=protected-access
    parser._optionals.title = "オプション"  # pylint: disable=protected-access
    parser.add_argument("-h", "--help", action="help", help="このヘルプを表示して終了する")
    return parser


def create_root_parser(prog: str, *, description: str, epilog: str) -> argparse.ArgumentParser:
    return _configure_parser(
        argparse.ArgumentParser(
            prog=prog,
            description=description,
            epilog=epilog,
            formatter_class=JapaneseHelpFormatter,
            add_help=False,
        )
    )


def add_subcommands(
    parser: argparse.ArgumentParser,
    *,
    dest: str,
    required: bool = True,
    show_help_when_missing: bool = False,
) -> argparse._SubParsersAction:
    if show_help_when_missing and required:
        raise ValueError("show_help_when_missingにはrequired=Falseが必要です。")
    kwargs: dict[str, Any] = {
        "dest": dest,
        "required": required,
        "title": "位置引数",
        "description": "実行するサブコマンド",
        "parser_class": GuidedSubcommandParser,
    }
    if show_help_when_missing:
        parser.set_defaults(_help_parser=parser)
    return parser.add_subparsers(**kwargs)


def add_command(
    subparsers: argparse._SubParsersAction,
    name: str,
    *,
    summary: str,
    description: str,
    epilog: str | None = None,
    **kwargs: Any,
) -> Any:
    parser = subparsers.add_parser(
        name,
        help=summary,
        description=description,
        epilog=epilog,
        formatter_class=JapaneseHelpFormatter,
        add_help=False,
        **kwargs,
    )
    parser = _configure_parser(parser)
    parser.set_defaults(_help_parser=None)
    return parser
