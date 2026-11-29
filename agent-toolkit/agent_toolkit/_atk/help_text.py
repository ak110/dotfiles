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
from agent_toolkit._atk.help_workflow import CI_REVIEW_TABLE_NAME_FORMAT as CI_REVIEW_TABLE_NAME_FORMAT
from agent_toolkit._atk.help_workflow import WI_REVIEW_TABLE_NAME_FORMAT as WI_REVIEW_TABLE_NAME_FORMAT
from agent_toolkit._atk.help_workflow import WORKFLOW_HELP

ROOT_DESCRIPTION = "WIキュー、処理対象WI一覧、レビュー指摘管理表、一時領域と委譲セッションを操作する。\n\n目的: agent-toolkitのWIキュー、処理対象WI一覧、レビュー指摘管理表、managed-tempと委譲支援を1つのコマンドから操作する。\n利用場面: ユーザーとエージェントが、AWIの投入から計画、実装、保存までの一連の作業を進めるとき。\n対象と出力: サブコマンドを指定しない場合はコマンド一覧を標準出力へ書き、何も変更しない。実際の読み書きは各サブコマンドが行う。`AI_AGENT`・`CODEX_CI`・`CLAUDECODE`・`CURSOR_AGENT`のいずれかが設定されたエージェント環境では、標準出力と標準エラーを分けて保持する。標準出力と標準エラーの合計がUTF-8で49152バイトを超える場合は、大きい方のストリームを（残りも単独で49152バイトを超えればそれも）生成側が新規managed-tempへ保存し、標準出力には`保存先: <絶対パス>`・`行数: <N>`、標準エラーには`標準エラー保存先: <絶対パス>`・`標準エラー行数: <N>`を返す。49152バイトを超える量を保存した場合は、続けて推定トークン数と範囲を選んで読む注意を`注意: `で始まる1行で返す。結果をファイルとして受け取る呼び出し（FILENAMEを2件以上指定するか`--all`を指定した`atk wi show`、`atk run-script session-review-evidence`の`--user-events`、`atk review-audit pending`）は短い標準出力も保存する。保存後は、`--user-events`が`kind`が`user`の行ごとに`発話: record=<record> line=<line> <本文の冒頭>`を続けて書く。`session-review-evidence`の`--grep`・`--tool-calls`は長い結果を保存した場合だけ、記録位置・kind・存在するrole/tool・改行を空白にした本文の先頭160文字を1件1行で続けて書く（短縮時は`…`、該当なしは`一致: 0件`）。一致が20件を超える場合は、全件数・kindとrole/tool別の件数・記録別の件数に続けて保存順の先頭20件だけを書き、残り件数と保存先から読む方法を示す。`--summary-only`と`--fixed-string`はこの一覧の対象外とする。これらを除き、合計が49152バイト以下の出力は直接表示する。`--help`の表示と、`atk info`のように結果を表示して終わるサブコマンドも同じ量で判定する。引数の誤りは標準エラーへ直接書き、終了コード2で終わる。`atk serve`、`atk wi process-loop`の常駐、`atk agents logs --follow`は対象外とし、自身で49152バイト以内の要約を書く`atk agents wait`は標準出力を保存せず、合計が超える場合は標準エラーだけを保存する。エージェント環境でない場合は出力を変えない。保存先は最終更新から7日で自動削除される。\n前提: private-notesを扱うサブコマンドは`atk config get private_notes`が返すリポジトリを使う。\n復元・後始末: 本コマンド自身は状態を残さない。各サブコマンドの後始末はそのコマンドの`--help`に示す。"
ROOT_EPILOG = "各コマンドの詳細は`atk <コマンド> --help`で表示する。階層コマンドではさらに`atk <コマンド> <サブコマンド> --help`を使う。\n\n実行例:\n\n  atk wi list\n  atk config show"
ROOT_EPILOG += "\n\n保存したファイルは、ハーネスの読取（Read）か`sed -n '<開始行>,<終了行>p' -- <絶対パス>`で、示した行数を範囲に分けて読む。"
ROOT_EPILOG += "\n全文を保存したatk wi showは、ユーザー専用の記入欄（ユーザーコメント・回答）がある項目と保存先での開始行を全件示し、記入欄が無い項目は件数を示す。"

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
        "summary": "利用枠・回復時刻とリセット権の在庫を確認する",
        "description": "利用枠・回復時刻とリセット権の在庫を確認する。\n\n目的: 残量、回復時刻、最終観測、リセット権の在庫と消費の案内を表示する。\n利用場面: 利用上限の回復やリセット権の在庫を確認するとき。\n対象と出力: ローカルの観測を表示する。--refreshで観測を更新する。--set-claude-reset-inventory JSONでClaudeの手動登録在庫を置き換える。resetの消費や許可の変更は行わない。\n前提: 更新するengineへのログインが必要。\n復元・後始末: 観測と在庫は状態ディレクトリへ保持する。在庫を空にするには--set-claude-reset-inventoryに[]を渡す。",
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
        "epilog": "実行例:\n\n  atk config temporary set codex_fast_mode true\n  atk config temporary set claude_worker_connections payg --until 2030-01-01T12:00:00+09:00",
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
        "description": "WI・処理対象WI一覧・セッションのWebサーバーを起動しログを表示する。\n\n目的: ワークアイテム、処理対象WI一覧、セッションをブラウザーから扱うWebサーバーを起動し、運用ログを参照する。\n利用場面: ユーザーがAWIの投入、編集、採否、処理対象WI一覧とセッションの閲覧をブラウザーで行うとき、または障害を調査するとき。\n対象と出力: 通常は指定したホストとポートで待機し、private-notesを読み書きする。`logs`はuser serviceのjournal直近100行を表示し、`--follow`では追従する。\n前提: 待受のホストとポートは、オプション、環境変数`AGENT_TOOLKIT_SERVE_HOST`と`AGENT_TOOLKIT_SERVE_PORT`、`atk config`の`serve_host`・`serve_port`の順に解決する。参照元も`atk config`の`serve_*`キーで指定し、旧`serve.toml`は自動で移行する。ログ表示にはjournalctlが必要である。\n復元・後始末: 停止はそのプロセスの終了で行う。ブラウザーから行った変更はprivate-notesへcommitする。",
        "epilog": "実行例:\n\n  atk serve --port=28766\n  atk serve logs --follow",
    },
    "atk config": {
        "summary": "XDG関連パスとモデル設定を確認・変更する",
        "description": "XDG関連パスとモデル設定を確認・変更する。\n\n目的: 設定、状態、データの各ディレクトリ、private-notesの解決結果、モデル設定（工程別の直接候補列）を確認し、変更できる設定を更新する。サブコマンドを省略した場合はshowと同じ動作をする。\n利用場面: 委譲先のモデルを切り替えるとき。コマンドが参照するパスを確認するとき。\n対象と出力: 設定ファイルと環境変数を読み取り、解決結果を標準出力へ書く。set・プリセット適用時と、旧設定が残る状態でのget実行時に設定ファイルを更新する。\n前提: 設定ファイルはXDGの設定ディレクトリ配下に置く。存在しない場合は各設定の初期値を表示する。旧段位9キーと用途別engine順5キーは、getと設定候補解決の初回に6工程へ一括合成し、廃止キーを除去する。共存する古い工程キーより合成値を優先する。旧接続設定キー（`claude_api_env_file`・`claude_orchestrator_api_only`・`claude_worker_api_first`・`claude_api_mode`・`codex_model_providers`）の保存値も同じ時点で接続設定の新キーへ移して削除する。廃止環境変数は対応する新しい環境変数へ置き換える。\n復元・後始末: `set`または`apply-preset`で変更した値は`set`で元の値へ戻す。旧設定がある場合はgetも移行結果を保存する。",
        "epilog": "実行例:\n\n  atk config show\n  atk config get private_notes\n\n" + CONNECTION_GUIDE_NOTICE,
    },
    "atk config show": {
        "summary": "XDG関連パスとモデル設定を一覧表示する",
        "description": "XDG関連パスとモデル設定を一覧表示する。\n\n目的: XDG関連パス、モデル設定、Codexの速度、Claude・Codexの接続設定などを`<キー> <値>`で1キー1行ずつ表示する。モデル設定はexecute・review・review_fast・chores・chores_fast・orchestrate・writeの7工程の順に並べる。参考一覧外のモデル名・effortも表示する。各キーの受理値と初期値は`atk config set --help`に示す。`claude_usage_limit_wait`と`codex_usage_limit_wait`は各engineの利用上限で解除を待つ方針である。\n利用場面: 現在の設定値を確認するとき。サブコマンドを省略した場合も同じ動作をする。\n対象と出力: 設定ファイルと環境変数を読み取り、標準出力へ一覧を書く。通信や設定の移行は行わない。旧設定は移行後の値を読み取りだけで求める。確定できない項目は表示せず、原因と次の操作を標準エラーに示して終了2で返す。端末で表示する場合、Codexの速度がautoなら、このホストでの最後の委譲起動時の判定と時刻を標準エラーに表示する。記録がなければ起動時に判定する旨を示す。\n前提: 設定ファイルが未作成の場合も各設定の初期値を表示する。系列名の解決は委譲の起動時に行う。\n復元・後始末: 読み取りだけを行うため不要。",
        "epilog": "実行例:\n\n  atk config show",
    },
    "atk config migrate-shared": {
        "summary": "ホストのローカル設定と共有設定を比較・移行する",
        "description": "保存値を比較し、採用する値を指定して共有へ移行する。\n\n"
        "目的: 移行前の値を本人や認可されたエージェントが比較し、同期後にだけローカル値を除く。`atk serve`の「設定」の「共有設定の選択」と同じ判定を使う。\n"
        "利用場面: 通常の起動・保存で自動で確定しなかった値を選ぶときや、今すぐ同期・比較したいとき。\n"
        "対象と出力: 比較は共有先を取得してから行い、人の端末では項目ごとの差と必要な選択、次のコマンドを表示する。--json、エージェント環境、標準出力が端末でない場合はJSON（format・revision・items・required）を返す。"
        "リポジトリの共有属性は項目ごとに比較する。pathとprocess_loopは端末に残し、同期未確認の値は除かない。"
        "環境変数や一時設定の値は出力しない。--applyは指定したリビジョンにだけ変更を適用する。\n"
        "前提: private-notesの同期先が必要。--keep-localの値は他のホストにも届く。\n"
        "復元・後始末: 同期を確認できない場合はローカル値を除かない。設定が変わった場合は比較からやり直す。",
        "epilog": "実行例:\n\n  atk config migrate-shared\n  atk config migrate-shared --json\n"
        "  atk config migrate-shared --apply <REVISION> --keep-shared review_model",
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
        "description": "変更可能な設定値を更新する。\n\n目的: 変更できる設定値を更新して設定ファイルへ保存する。\n利用場面: 7工程のモデル候補・推論の深さ、agents_serverのCodexの速度、Claude・Codexの接続（サブスクリプション・APIクレジット・従量課金API）の使い分け、`atk serve`の待受と参照元を切り替えるとき。\n対象と出力: 工程別モデル・使用順・Codexの速度などの共有キーはprivate-notesの`atk-config.json`へ保存する。private-notesが無い場合とホスト固有キー（`serve_port`など）は`config.json`へ保存する。未移行のローカル共有キーがあるときは`atk config migrate-shared`を先に使う。指定値が実効値にならない場合は優先元を示して終了2で返す。ホストだけ一時的に変えるには`atk config temporary`を使う。\n前提: KEYは変更できるキー。接続設定は次のとおり。ClaudeのAPI認証は`atk config get config_dir`が返すディレクトリの`claude-credits.env`・`claude-payg.env`へ種別ごとに置く。`codex_credits_provider`・`codex_payg_provider`はCodexの`config.toml`に定義したprovider ID 1つ（`openai`も可）を受理し、初期値は空。`claude_orchestrator_connections`・`claude_worker_connections`・`codex_orchestrator_connections`・`codex_worker_connections`は統括担当・委譲先の使用順で、`subscription`・`credits`・`payg`を重複なしでASCIIカンマ区切りに並べる。統括担当の初期値は`subscription,credits`、委譲先の初期値は`credits,subscription`で、`payg`は明記した役割だけで使う。エンジンごとに使用順やAPI認証を指定しなければ、親環境と通常の認証解決を使う。切替の規則と条件ごとの設定例はガイドに示す（URLは末尾を参照）。`claude_usage_limit_wait`と`codex_usage_limit_wait`は各engineの利用上限で解除を待つ方針であり、never（待たない）、five-hour（5時間上限だけ待つ）、always（全ての利用上限で待つ）を受理する。両方の初期値はfive-hour。待機対象外は既存の後続候補を評価し、候補が無ければ失敗理由を返す。`codex_fast_mode`は`auto`・`true`・`false`を受理する。初期値は`auto`で、対象契約のサブスクリプション接続を提供期間中だけ高速にする。各工程の`*_model`は`<claude|codex|agy>:<model>[/<effort>]`または`opencode:<provider>/<model>[@<effort>]`をASCIIカンマで区切る。effort省略時はmedium。開始時候補のeffortはchores・chores_fast・writeがlow、execute・review・review_fast・orchestrateがmedium。保存値は初期値変更では書き換えない。model内の/を保持し、OpenCodeのvariantは末尾の@で分ける。orchestrate_modelはopencodeを受理しない。Codexの`astra`・`sol`・`terra`・`luna`は起動時に同系列の最新バージョンへ解決し、バージョン付き完全IDは固定する。廃止した接続設定キーは移行先を案内する。`serve_host`は待受ホスト、`serve_port`は1〜65535の待受ポート（初期値はLinux等28766、Windows28876）、`serve_plans_root`は計画の参照元のパス（空文字列は未指定）、`remote_hosts`はSSH接続先名のJSON文字列配列を受理し、`atk serve`の次回起動から反映する。\n復元・後始末: 元の値へ戻す場合は同じコマンドで以前の値を設定する。Codexのprovider IDは空文字列を設定して解除する。接続設定の変更は新しい会話と、使用順から外した種別を使う会話の次の継続へ反映する。",
        "epilog": "実行例:\n\n  atk config set execute_model codex:sol/medium\n  atk config set review_model claude:sonnet[1m]/medium,codex:sol/medium\n  atk config set claude_worker_connections credits,subscription\n\n"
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
        "description": "repositoryの扱いを管理する。\n\n目的: repositoriesのJSON mapを操作する。\n利用場面: 編集可否、process-loop対象、検証OS、継続して作業が入るブランチ（系統）を登録するとき。\n対象と出力: ユーザー単位のconfig.jsonを読み書きする。旧process_loop_repositoriesは初回読取で同じ対象のallow・process_loop=trueへ移行する。既存登録と不整合なら上書きせず修正を案内する。\n前提: 識別子はoriginの正規化URL、originなしは元repositoryの絶対パス。worktreeも同じ扱いとなる。未登録は編集不可。\n復元・後始末: setで以前の属性へ戻し、removeで登録を削除できる。",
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
        "description": "リポジトリの登録内容を一覧表示する。\n\n目的: edit・path・process_loop・platformsと、系統を登録したrepositoryのbranches・default_branch・merge_fromを確認する。\n利用場面: 編集や設定変更の前に扱いを確認するとき。\n対象と出力: 人の端末では編集可否・巡回対象・検証OSと登録属性を表示する。--json、エージェント環境、標準出力が端末でない場合は従来のJSON mapを返す。旧設定がある初回は移行結果を保存する。\n前提: 登録がなければその旨を表示する（JSONでは空のmap）。\n復元・後始末: 一覧表示だけなら不要。",
        "epilog": "実行例:\n\n  atk config repos list",
    },
    "atk config apply-preset": {
        "summary": "工程別モデル候補列をプリセットで確認・一括設定する",
        "description": "工程別モデル候補列をプリセットで確認・一括設定する。\n\n目的: execute・review・review_fast・chores・chores_fast・orchestrateの6キーを一括保存し、write_modelと非モデル設定を保持する。`show`の指定時と引数の省略時は、保存せずに5プリセットの設定値を表示する。\n利用場面: 工程ごとのモデル候補列を一括で切り替えるとき。切り替える前に各プリセットが保存する値を見比べるとき。\n対象と出力: プリセット名を指定した実行だけが設定ディレクトリの`config.json`へ工程別候補列を保存し、保存した各キーと値を標準出力へ表示する。`show`の指定時と引数の省略時は設定ファイルを読み書きしない。プリセットごとに`<プリセット名>:`の行と、保存対象の各キーの`<キー>: <値>`を半角空白2文字で字下げした行を標準出力へ書く。未知の名前は終了コード2で終わり、受理する値を標準エラーへ表示する。\n前提: 引数は`show`、または`codex-balanced`、`codex-near-primary`、`codex-primary`、`claude-balanced`、`claude-primary`のいずれかのプリセット名を指定するか、省略する。\n復元・後始末: 個別に元の値へ戻す場合は`atk config set`を使う。並行して稼働するセッションへも新しい値が波及する。`show`と省略時の表示は状態を残さない。",
        "epilog": "実行例:\n\n  atk config apply-preset show\n  atk config apply-preset codex-balanced",
    },
    "atk weekly": {
        "summary": "日曜14時の週枠の作業を実行し、OSのスケジューラへ定時起動を登録する",
        "description": "日曜14時の週枠の作業を実行し、OSのスケジューラへ定時起動を登録する。\n\n目的: 週次のメタ分析と外部情報の調査を、ホストの現地時刻で日曜14時を単位とする週枠ごとに1回だけ実行する。\n利用場面: `run`は`atk serve`の定期の判定とOSのスケジューラが呼ぶ。`atk serve`を常駐させないホストでは`install`で定時起動を登録し、不要になれば`uninstall`で解除する。\n対象と出力: `run`は最新の週枠で結果のUWIが未保存の作業のうち、このホストで有効なもの（`weekly_meta_auto_start`、`weekly_research_auto_start`）を前景で1件ずつ`atk run-skill`の経路で実行する。日曜14時より前は前週の未完了の枠だけを追跡し、2回以上逃した枠は最新の1回だけを実行する。`install`はLinuxでは`atk-weekly.service`と`atk-weekly.timer`をsystemdのユーザー設定へ書いて有効にし、Windowsではタスクスケジューラへ`agent-toolkit-weekly`を登録する。\n前提: `install`はPATHのうちプラグインの一時配置以外の`atk`か、`--atk-command`の絶対パスを登録する。Linuxの登録はinstall時のPATHを固定する。\n復元・後始末: `uninstall`で登録を解除する。`run`の実行記録は状態ディレクトリの`session-review/weekly/`に残る。",
        "epilog": "実行例:\n\n  atk weekly run\n  atk weekly install\n  atk weekly uninstall",
    },
    "atk wait-schedule": {
        "summary": "委譲待機のcron式と定期再確認のpromptを生成する",
        "description": "委譲待機のcron式と定期再確認のpromptを生成する。\n\n目的: メインのプロンプトキャッシュTTLを公開情報から判定し、対応する壁時計のcron式と定期再確認のpromptをJSONで出力する。\n利用場面: 委譲先や背景処理の完了を定期的に再確認するタスクを登録するとき。\n対象と出力: 環境変数と`claude auth status`の出力を読み取って、`*/3 * * * *`か`*/30 * * * *`のcron式を`cron`、定期再確認の`CronCreate`へ渡すpromptの共通本文を`prompt`に持つJSONを標準出力へ1行で書く。`prompt`の1行目は定期再確認の標識である。ファイルは変更しない。\n前提: 引数は取らない。定期再確認を装着するメインが使う。\n復元・後始末: 読み取りだけを行うため不要。出力したcron式と`prompt`は変更せずそのまま登録する。promptは開始タグと終了タグで全体を囲む。経過時間起動の義務を加える場合は、測定コマンドと判定閾値の行を`prompt`の終了タグの前へ加える。",
        "epilog": "実行例:\n\n  atk wait-schedule",
    },
    "atk agents": {
        "summary": "委譲sessionの待機・通知・一覧・詳細・記録表示を行う",
        "description": "委譲sessionの待機・通知・一覧・詳細・記録表示を行う。\n\n目的: `agents_server`が保持する委譲sessionをCLIから待機、通知または診断する。\n利用場面: バックグラウンドタスクでの終了待機、委譲元への即時通知、保持中sessionの調査を行うとき。\n対象と出力: `wait`は結果を受領する正式な手段、`notify`は実行中通知、`list`と`show`は共有状態ファイルの診断の手段として動作する。\n前提: `wait`と`notify`は対象sessionと同じルートセッションで実行する。直接端末の`list`は有効な全ルートを統合し、`show`はsession IDが一意な場合に所有ルートを解決する。\n復元・後始末: `wait`が回収した結果ファイルと通知ファイルは削除される。追加の結果受領操作は不要である。",
        "epilog": "実行例:\n\n  atk agents wait\n  atk agents list\n  atk agents show <session_id>\n  atk agents logs <session_id> --follow",
    },
    "atk agents wait": {
        "summary": "委譲先sessionの終了時の結果と実行中通知を待って回収できた全件を出力する",
        "description": "委譲先sessionの終了時の結果と実行中通知を待って回収できた全件を出力する。\n\n目的: `agents_server`が出力する終了時の結果または実行中通知を待ち、1回の巡回で回収できた全件を標準出力へ書く。\n利用場面: 委譲先の完了を待ち、結果または実行中通知を受領するとき。完了通知で同じセッションへ再開でき、ホストが背景機能を公開する待機は、対象の種類・件数によらずバックグラウンドタスクで起動する。通知による再開が無い環境とCodexの公開回収は、atk-modeのplaybooks/delegation-waiting.md「待機区間の構成」に従う。\n対象と出力: 自身の書込主体が所有する結果ファイルと通知ファイルを読み、回収できたものを1件1行のJSON Linesで書く。通知は送信時刻順に本文を返す。回収行は待機対象の識別子の昇順に並び、`session_id`と、起動時に指定した`label`を持つ。既回収の応答待ちは`status: awaiting_reply`の別行に示し、`session_id`と経過秒数を含む`next_action`だけを付ける。終了行は、本文をエスケープを含まないUTF-8のMarkdownとして書いたファイルの絶対パスを`agent_message_path`に持つ。本文ファイルは終了ごとに1つで、会話が分かる場合はセッションのmanaged-tempの`agents-wait/<session_id>.md`（同じsessionの次の終了は`<session_id>-<N>.md`）、分からない場合は呼び出しごとのmanaged-temp内に置く。後続の工程へはこのパスを渡す。人の端末では終了行が同じ本文を`agent_message`にも持つ。最初の待機で起動中sessionと未回収結果を登録簿へ固定し、再発行でも終了時の結果の回収まで対象ごとの待機所有権を保持する。前景へ返した本文は同じ呼び出しで受領済みとし、次の逐次待機へ再配送しない。先行待機のlockへ競合した後発プロセスだけが、先行runの本文を1回回収できる。終了時の結果が無く通知だけを回収した場合は`status: running`を返す。CodexのAPI再試行が600秒を超えて続く対象も、同じ再試行につき1度だけ`status: running`と後任の起動を示す`next_action`で返す。`status: running`の行、待機上限で終わった行、別の待機が受領済みの結果を示す`status: consumed`の行（終了コード8。保存runから結果本文を読める場合は`recovery`に同じ所在を持つ）、失敗または中断で終了した行は、次に行う操作を`next_action`項目に持つ。エージェント環境の標準出力では、失敗・中断・交代の`次の操作:`と対象の`session_id`を本文と終了行より先に示す。続けて、通知を含む場合は通知件数と送信元session IDを、終了を含む場合は終了件数と、終了行ごとに`終了行:`で始まる1行を書き、終了以外の行（`status: running`など）は通知を除いた1行のJSONで続ける。この行は`session_id`、`label`、`status`、`agent_message_path`の順で始まり、終了行が持つ残りの項目（`error`と`next_action`を含み、`agent_message`と`notices`を除く）を`<項目>=<値>`で続ける。空白を含む値と文字列以外の値は改行を含まないJSONで書く。通知の行の後には通知の本文を、各終了行の直後には`agent_message_path`の本文を、`本文開始: session_id=<識別子>`と`本文終了: session_id=<識別子>`の行で囲んで続ける。本文を加えた標準出力全体が49152バイトを超える本文と、読めない本文ファイルは表示せず、終了行の`agent_message_path`から読む。通知を含む場合は全通知の本文を同じ区切りの行で囲んで本文ファイルと同じ場所の1ファイルへ書き、`通知本文ファイル: <絶対パス>`の1行で所在を示してから、上限に収まる通知の本文だけを続ける。次の操作、見出し、通知本文ファイルの行、終了行、終了以外の行は本文より先に上限へ算入し、通知の件数が増えても必須の行は増えない。通知本文ファイルを書けない場合は、同じ位置に`通知本文のrun記録: <絶対パス>`の1行で、通知の本文を含む公開済みのrun記録の所在を示し（JSONの`output`はJSON Linesで、各行の`notices`が本文を持つ。`jq -r .output -- <パス>`などで読む）、標準エラーへ警告と次の操作を書く（run記録が無い再表示では通知の本文を全て表示する）。標準出力だけで、どの依頼が終了したか、本文、失敗の原因と次の操作まで得られる。本文ファイルは残るため、後続の工程と後続のセッションの判断の入力にできる。\n前提: 待機するsessionを起動した`agents_server`と同じルートセッションで実行する。環境と別名索引からルートを解決できない入れ子MCP起動では、起動応答の`root_session_id`を`--root-session-id`へ渡す。明示値は形式、状態ディレクトリの実在および確認済みのルートsessionとの一致を検証する。待機の成立は、応答のいずれかの行が待機対象の`session_id`を持ち終了statusであることで判定する。待機対象の行が現れない応答は、その対象が未終了であることを示す。`status: running`では同じターン内に同じコマンドを再発行し、終了statusまで待機を継続する。待機対象登録が破損している場合は、その登録を解放して理由を標準エラーへ書き、非0で終了する。ルートsessionとの対応を確認できず一覧が空の場合は、CLIが解決したrootを標準エラーへ書き、MCPの`list`を1回呼び出してから同じコマンドを再実行するよう案内する。対応を確認済みで待機対象が無い場合、応答待ちがあればその行だけを出力して終了コード0で終わる。どちらも無ければ理由を標準エラーへ書き、待機せず非0で終了する。保持中sessionが1件以上ある場合は待機開始から上限秒数まで待ち、上限に達しても終了を回収できなければ終了コード3で終わる。上限はプロンプトキャッシュの保持期間と実行ホストから導出し、保持期間`1h`で1740秒、`5m`で270秒、Claude Codeを確認できないホストで270秒とする。Claude Codeで`CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`の場合は、この上限と540秒の小さい方を使う。Bashの`timeout=600000`を指定して前景で結果を回収する。委譲先セッションでも同じ値を使う。終了コード3では同じコマンドを再発行して待機を続ける。対象不在の終了（終了コード10）では、待機中の中断と既回収の応答待ちが併存する時だけ標準出力へ応答待ち行を書き、それ以外は標準出力を空にする。同じコマンドを再発行せずに委譲元の応答を確認する。同じ書込主体の先行waitが結果を配送済みの場合は、標準エラーの`先行waitの保存結果:`が保存runの`run_path`、対象の`session_ids`、実在する`agent_message_paths`を示す。`agent_message_paths`の本文ファイルを読む。保存runは配送状態と本文ファイルのパスを持ち、終了行は`jq -r .output -- <run_path>`で読める。保存runの`status`が`missing`・`unreadable`・`no-results`の場合はその区別を示し、別の書込主体のrunは示さない。配送済みはエージェントが読んだことを意味せず、結果は再配送しない。結果本文のファイルを書けない場合は回収途中の結果を退避したまま理由を標準エラーへ書いて終了コード11で終わり、原因を解消して再発行すると同じ結果を受け取れる。本コマンドは自身の待機上限を持つため、`timeout`、パイプ、他のコマンドとの連結を付けず単独で発行する。回収は結果ファイルの削除を伴い、続行は終了コードで判定するため、パイプや連結は終了コードを覆い隠す。結果本文のファイルの書込が成功してから配送する。\n復元・後始末: 回収した結果ファイルと通知ファイルは削除される。結果を保持しない`stop`とsession登録簿での喪失確定も待機対象登録を解放する。登録簿が終了を示し、未回収の結果も保持中の状態も無い対象も同様に解放し、待機中に全対象がこの状態になった場合も、既回収の応答待ちがあれば表示し、別に中断の診断が無ければ終了コード0で終わる。応答待ちが無ければ対象不在として同じく非0で終了する。終了statusでは追加の結果受領操作は不要である。",
        "epilog": "実行例:\n\n  atk agents wait\n  atk agents wait --root-session-id <起動応答のroot_session_id>",
    },
    "atk agents effort": {
        "summary": "自身または直接の子のeffortを1段上げ下げする",
        "description": "自身または直接の子のeffortを1段上げ下げする。\n\n目的: 同じ会話の次turnの推論量を調整する。\n利用場面: 成果や規範量に応じて推論量を調整するとき。\n対象と出力: orchestrateを除くtask/delegateの現在値と変更結果をJSONで返す。端では変更しない。\n前提: upまたはdownを指定する。対象ID省略時は自身、指定時は自身または直接の子だけを受理する。実行中turnは中断しない。自己変更時は現在turn終了後に1回再開する。受理段を確認できないモデルは理由を返す。\n復元・後始末: 逆方向の操作で戻せる。応答不明時は自動で再送せず、atk agents showで現在値を確認する。",
        "epilog": "実行例:\n\n  atk agents effort up\n  atk agents effort down <子のsession_id>",
    },
    "atk agents notify": {
        "summary": "自分を起動した委譲元へ本文を1件送る",
        "description": "自分を起動した委譲元へ本文を1件送る。\n\n目的: 委譲先が自身のturnを終了せずに委譲元へ本文を1件届ける。\n利用場面: 想定外事象、エスカレーションまたは続行できない理由を完了報告より前に通知するとき。\n対象と出力: 環境変数から通知先と送信元を解決し、通知ファイルを1件作成する。\n前提: `AGENT_TOOLKIT_OWNER_SESSION`を保持する委譲先で実行し、本文を`--body`か`--body-file`で渡す。\n復元・後始末: 委譲先を起動した主体が`wait`の結果で受け取ると通知ファイルは削除される。非0で終了した場合は同じ事象を完了報告へ含める。",
        "epilog": "実行例:\n\n  atk agents notify --body='チェックに使うコマンドが未導入で実行できない'",
    },
    "atk agents list": {
        "summary": "保持中の委譲sessionを識別・活動情報とともに一覧表示する",
        "description": "保持中の委譲sessionを識別・活動情報とともに一覧表示する。\n\n目的: 委譲sessionの識別子、名前、モデル、状態と親子関係を一覧表示する。\n利用場面: 識別子を失ったsessionの回復または残作業の調査をするとき。\n対象と出力: 共有状態ファイルを読む。人の端末では、表示するsessionを持つrootと、活動記録のPID・作成時刻が生存を示すrootを見出しにしたツリーを表示し、各session IDの右側へラベルと`engine:model/effort`、直近の行動または進捗（利用上限の解除待ちとAPI再試行はその状態）、経過時間、文脈使用量と状態を並べる。文脈使用量は委譲先の直近のモデル文脈のトークン数（累計課金量ではない）で、`53.5k/5%`のように小数1桁の`k`と、上限が分かる場合は整数の使用率で示す。上限が不明なら使用量だけ、使用量が不明なら使用量を省く。端末幅が狭い場合はsession IDを省略せず右側の説明を短くする。`--watch`は人の端末で約2秒ごとに一覧を描き替え、Ctrl-Cで終了する。エージェント環境と端末以外への出力では`--watch`を拒否する。エージェント環境では同じroot配下のsessionを1行のJSONで返す。エージェント向け一覧は識別子、状態、ラベル、直近操作、結果保留、初回とturnの開始時刻、活動の経過とAPI失敗の診断を返す。文脈使用量は人の端末の表示だけに含め、エージェント環境の出力には含めない。実行条件と委譲プロンプトは`atk agents show`が返す。\n前提: オプション省略時は未回収結果を持たない終了済みsessionを除く。エージェント環境でルートsessionとの対応を確認できず一覧が空の場合は、MCPの`list`を1回呼び出してから再実行する。\n復元・後始末: 読み取りだけを行うため不要。",
        "epilog": "実行例:\n\n  atk agents list\n  atk agents list --include-terminated\n  atk agents list --watch",
    },
    "atk agents show": {
        "summary": "指定した委譲sessionの詳しい状態を表示する",
        "description": "指定した委譲sessionの詳しい状態を表示する。\n\n目的: 1件の委譲sessionの起動条件と現在状態を診断できる形で表示する。\n利用場面: 起動本文、作業場所、モデルまたは停滞状況を調査するとき。\n対象と出力: 共有状態ファイルから指定sessionを読み、単一のJSON文書として標準出力へ書く。`AI_AGENT`・`CODEX_CI`・`CLAUDECODE`・`CURSOR_AGENT`のいずれかが設定されたエージェント環境では空白を含めない1行で書き、それ以外の環境では字下げして書く。文脈使用量を除き、いずれの環境でも値は同じである。活動は`seconds_since_activity`、API失敗は種別、HTTP状態、経過時間を返す。エージェント環境でない場合だけ、観測済みの文脈使用量と上限を`context_tokens`と`context_window`で返し、不明な値の項目は省く。\n前提: 対象と同じルートセッションで実行し、完全なsession識別子を指定する。\n復元・後始末: 読み取りだけを行うため不要。",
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
        "description": "現在の対話CLI本体を識別して終了を要求する。\n\n目的: 現在の対話CLI本体だけへ安全に終了を要求する。\n利用場面: 完了報告後に現在のセッションを自律終了するとき、または未完了成果を保存して本人IDの再開を予約した後に再起動するとき。\n対象と出力: プロセス祖先、実行ファイルおよび開始情報が現在の対象と一致するかを再度確認する。本人IDの保存済み再開予約がある場合は、ターンの完了を待たず一致した単一PIDへ終了要求を送る。予約は消費せず、完了とも記録しない。それ以外のFunction hooksが読み込まれたClaude Codeでは`exit_requested`を返し、ターンの完了後に`/exit`を実行する。未読込のClaude CodeとCodexでは一致した単一PIDへ従来の停止方式で要求する。標準出力へ機械可読な実行記録を返す。\n前提: 呼び出し元の入力からPIDやsession識別子を受け取らず、現在の対話CLIを祖先から識別する。\n復元・後始末: 識別できない環境では停止しない。対話CLIでの終了操作だけを条件付きで案内する。",
        "epilog": "実行例:\n\n  atk agents-exit-session\n  atk agents-exit-session --after-completion  # 対象の対話起動で送達済みの完了報告がある場合だけ /exit を要求する",
    },
    "atk lane": {
        "summary": "レーン資源の作成と終了時回収を管理する",
        "description": "レーン資源の作成と終了時回収を管理する。\n\n目的: 専用worktree・branchと所有sessionを同じ操作で登録し、session終了時に安全な資源を回収する。\n利用場面: process-wiのレーンを準備するとき、終了後の残存資源を再回収するとき。\n対象と出力: createは準備済み資源とrecord_path、deleteはremoved・retainedとresult_pathをJSONで返す。所有登録と回収結果への参照は状態ディレクトリのlanes/<session_id>/へ置く。回収結果は専用資源の外のmanaged-tempへ保存し、既存の7日保持へ委ねる。delete --listは全sessionの登録と前回結果を読み、削除しない。\n前提: 所有sessionは環境から解決し、解決できない場合は--session-idを指定する。\n復元・後始末: 利用が終わったレーンをdeleteで回収する。通常終了時はagents-exit-session、巡回では統括がセッションを終える前に同じ回収条件を使う。保持した対象は結果の理由を解消してdeleteを再実行する。",
        "epilog": "実行例:\n\n  atk lane create --repo <リポジトリの絶対パス> --base-branch develop --lane lane-01 --selection-file <選定YAMLの絶対パス>\n  atk lane delete",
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
    "操作権限の要求・取消はpermissions、ユーザー画面への本文表示はsend_to_user、"
    "表示前の確認はsend_to_user_preflight、"
    "会話圧縮の予約はcompact_conversation、同一会話への変更反映予約はapply_runtime_changesを使う。"
    "正式に引き継いだ子の通知・終了結果はcollect_handoffで回収する。"
    "これらはCLIから実行できない。CLIはwaitで自分が起動した子の待機・回収、notifyで委譲元への通知、"
    "listで一覧、showで詳細、logsで記録の表示を行う。"
)
HELP["atk lane integrate"]["description"] += (
    "\n検証の再利用: manifestの任意のverification_recordsへ保存済み実行記録JSONの絶対パス配列を渡す。"
    "同じcleanなHEAD・argv・cwd・Pythonと環境の実行条件で終了0となり、両出力が保存されている成功だけ再利用する。"
    "条件差・欠損・未完了・失敗した検証は実行する。--restart-reviewは最新統合先へ追随し検証して統合する。"
    "\n並行する統合: merge・検証・最終化は同じレーンの操作だけを排他し、統合先HEADの一致の確認とfast-forwardだけを"
    "同じ統合先への全レーンで直列にする。統合先が準備の時点から進んでいた場合は統合先を変えず、"
    "target_advancedを返して終了1とする。同じ入力に--restart-reviewを付けて現在HEADで再開する。"
    "\n競合の解消: mergeが競合で止まったら両側の要求を保って解消しmerge commitを作成する。"
    "新しい解消差分を影響するWIへ記録し、レビュー後に現在HEADと--restart-reviewで再開する。"
    "\n担当集合: 初回と再開の両方で、メインが保持する現在の合意済み書込担当一覧の実session ID全要素を"
    "--writer-sessionへ1件ずつ反復指定する。--session-idは資源の所有sessionとして別に保持する。"
    "担当の追加・交代後は合意済み一覧を更新し、再開にも更新後の全要素を渡す。"
)
HELP["atk wi add"]["description"] += (
    "\n冷却期限: 通常AWIは--cooldown-untilへタイムゾーン付きISO 8601日時を指定し、"
    "初回保存から期限を持たせる。複数の--body-fileへ同じ期限を保存する。"
    "空・不正日時・タイムゾーンなし、UWI・--batchとの併用は拒否する。"
    "\nfrontmatter: UWIのtype・scope・question_type・choicesは引数と同値なら受理し、不一致は保存前に拒否する。"
    "cooldown_untilなどの予約キーは本文で指定できない。廃止済みのキー（confirmationなど）は通常投入時に保存しない。"
    "--batchによる移行・復元では原文を保持する。"
    "\n保留での保存: --holdはAWIをholdへ保存し、inboxを経ずに自動処理の対象から外す。"
    "`atk wi unhold`でinboxへ戻す。UWI・--batch・--process-wi-timingとの併用は拒否する。"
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
    "\n全文を保存した場合は、保存先・行数・読取に続けて、記入欄がある項目を"
    "`記入欄: <ファイル名> <見出し> あり 開始行: <N>`で全件示し、記入欄が無い項目は`記入欄なし: <N>件`の1行で件数を示す。"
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
    "\n\nCI非対象時の同等検証:\n"
    "CIが構成されていないか対象ブランチに適用されないと確定できる場合は、対象OIDで行った同等の検証の記録を`merge_local_verification`へ絶対パスで指定する。\n"
    "記録には`target_repo`、`commit`、実際の`argv`、`exit_code`、出力の絶対パス`output`とSHA-256の`output_sha256`、独立文脈レビュー返却の絶対パス`review`を含める。\n"
    "独立文脈レビューは実行した検査の同等性を確かめ、未解決0件の対象OIDの返却へ、行頭の空白を除いた次の行を入れる。\n"
    "  同等検証記録SHA-256: <記録ファイルのSHA-256>\n"
    "push後に初めてCIの対象外と分かった場合も、この検査と独立文脈レビューを終えてから保留を解く。\n"
)
HELP["atk wi show"]["description"] += (
    "\n\n外部更新後の取得:\n"
    "1. ユーザーからキュー項目の外部更新（回答、投入、コメント、編集、状態遷移など）を知らされたら強制同期して取得する。\n"
    "  atk wi show <ファイル名> --pull\n"
    "   項目を特定するための一覧も`atk wi list --pull`で取得する。\n"
    "   同期しても項目が無いか更新前のままなら、送信側の保存が終わっていない可能性がある。\n"
    "   次の確認時点を`agent-toolkit:atk-mode/playbooks/delegation-waiting.md`「外部サービスの状態変化を待つ場合」で決める。\n"
    "   その時点で、特定済みなら`atk wi show <ファイル名> --pull`を、未特定なら同じ抽出条件の`atk wi list --pull`をやり直す。\n"
    "   同期の成功と更新内容の到達は分けて扱う。\n"
    "   通常の軽い参照、投入前の回答済みUWIとの整合確認、同期済みの候補の定期的な参照は、強制同期の対象から外す。\n"
    "   private-notesへの直接のGit操作は`agent-toolkit:atk-mode/references/states-and-dependencies.md`「対象リポジトリとprivate-notesの区別」に従う。\n"
    "2. 投入済みのWIへ着手する前にも、`agent-toolkit:atk-mode/playbooks/wi-saving.md`「保存前の確認」の手順2で回答済みUWIとの整合を確かめる。\n"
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
    "   変更するファイルか、測定で書き換わりうるパスに既存の差分がある時は、`git worktree add --detach`で作った検証用worktreeの中で測定する。\n"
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
"""`--all`とフィルター系引数を`atk wi rm`と同じ形式で受理する状態遷移コマンド。"""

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


class GuidedSubcommandParser(argparse.ArgumentParser):
    @typing.override
    def _check_value(self, action: argparse.Action, value: Any) -> None:
        if action.dest == "agents_subcommand" and value in ("start", "send_message", "kill", "stop"):
            raise argparse.ArgumentError(
                action,
                f"{value}はMCP専用操作です。次の操作: MCPサーバーagents_serverの{value}の公開説明で引数を確認し、そのツールを呼び出す。"
                f"Codexではfunctions.execの中でtools.mcp__agents_server__{value}(...)を呼ぶ。"
                "名前と引数は同じexec内のALL_TOOLSで確かめる",
            )
        super()._check_value(action, value)

    @typing.override
    def parse_known_args(  # type: ignore[override]  # pyright: ignore[reportIncompatibleMethodOverride]  # ty: ignore[incompatible-method-override]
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
