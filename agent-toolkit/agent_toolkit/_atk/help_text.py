"""argparseは追加設定がなければ前者だけを設定でき、各コマンドの`--help`が自分の目的、対象、前提、後始末を示さない状態を
許すため、登録する際に双方を要求する。 pyfltr: allow-comment(判断の理由)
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
from agent_toolkit._atk.help_workflow import REVIEWED_HEAD_RULE as REVIEWED_HEAD_RULE
from agent_toolkit._atk.help_workflow import WORKFLOW_HELP
from agent_toolkit._common import env_values

ROOT_DESCRIPTION = (
    "WI、処理対象の一覧、レビュー指摘、委譲を操作する。サブコマンドを省略するとこの一覧を表示する。\n\n"
    "エージェント環境では標準出力と標準エラーの合計が49152バイト（UTF-8）を超える場合、"
    "大きい方の全量を保存し、保存先と行数を表示する。もう一方も単独で上限を超えれば保存する。"
    "保存先は絶対パスで、最終更新から7日で削除される。\n"
    "一括のwi show（本文）、run-script session-review-evidenceの--user-events、review-audit pendingは短い結果も保存する。"
    "Claude Codeでパイプへつないだ出力は保存せず、後段へ全文を渡す。\n"
    "agents waitの標準出力は直接表示する。引数の誤りは標準エラーに出し、終了コード2を返す。\n\n"
    "保存の方法を決めた理由: "
    "https://github.com/ak110/dotfiles/blob/master/docs/development/design-cli.md#長い出力の自動保存"
)
ROOT_EPILOG = (
    "引数やオプションは `atk <サブコマンド> --help` で確認する。\n"
    "保存先が表示された場合は、必要な範囲をファイルから読む。\n\n"
    "実行例:\n\n  atk wi list\n  atk config show"
)

ROOT_EPILOG += """

目的から操作を探す（ここでは実行しない）:
  利用枠を確かめる: atk config usage --help
  次のリリースに入るAWIと依存先も含めて選べる件数を調べる: atk wi process-loop snapshot --help
  process-loopが動いている場所を調べる: atk wi process-loop status --help
  process-loopのサービス状態と直近ログを調べる: atk wi process-loop logs --help
  結果・通知を待つ:
    通常の委譲元は atk agents wait --help。MCPのlist・showは状態照会であり、結果回収ではない。
    process-loopのオーケストレーターはスーパーバイザーの伝言を受け取る。atk agents waitは使わない。
    レーン担当が自分の委譲先を待つ場合は通常の委譲元と同じ。
  レーンを作る: atk lane create --help で入力を調べる。process-loopのオーケストレーターは
    atk lane create … で作る。process-wiのレーン準備は
    agent-toolkit:process-wi を参照。レーン担当や通常の委譲元というだけでは作成役にならない。
  レーンの仕上がりを渡す: atk lane submit --help。実行レビューを収束させたレーン担当が、許可を待たずに
    実行する。オーケストレーター・通常の委譲元は担当に代わって実行しない。

役割の定義: agent-toolkit:process-loop、agent-toolkit:delegate/roles/exec.subagent.md、
通常の委譲は agent-toolkit:delegate。MCPはホストに登録されたツールと入力スキーマを調べる。
この一覧にない操作も各サブコマンドのヘルプで探せる。登録・認可・対象の状態は実行環境で確認する。
"""

CONNECTION_GUIDE_URL = "https://github.com/ak110/dotfiles/blob/master/docs/guide/claude-code-connections.md#接続の使い分け"
"""ガイドはプラグインの配布物に含まれないため、リポジトリの`master`ブランチの公開URLを案内する。
pyfltr: allow-comment(判断の理由)
"""

CONNECTION_GUIDE_NOTICE = (
    f"接続（サブスクリプション・APIクレジット・従量課金API）の使い分けの説明と設定例: {CONNECTION_GUIDE_URL}"
)

HELP: dict[str, dict[str, str]] = {
    **WORKFLOW_HELP,
    "atk config usage": {
        "summary": "利用枠・回復時刻とCodexのリセット権の在庫を確認する",
        "description": "利用枠・回復時刻とCodexのリセット権の在庫を確認する。\n\n目的: このホストの名前と製品ごとのアカウント、残量、回復時刻、最終観測、Codexのリセット権の在庫、委譲の保護の状態を表示する。\n利用場面: 利用上限の回復やリセット権の在庫を確認するとき。\n対象と出力: ローカルの観測を表示する。アカウントの識別子は先頭の8文字で、別のホストの表示と同じなら同じアカウントの枠である。--refreshで観測を更新する。resetの消費や許可の変更は行わない。\n前提: 更新するengineへのログインが必要。\n復元・後始末: 観測は状態ディレクトリへ保持する。",
        "epilog": "実行例:\n\n  atk config usage\n  atk config usage --refresh\n  atk config usage --json",
    },
    "atk config allocation": {
        "summary": "期間配分の材料を読み、判断を保存する（内部用）",
        "description": (
            "利用枠の期間配分を扱う（内部用）。\n"
            "\n"
            "目的: 工程ごとのモデルの候補と上限での待ち方の判断を保存する。\n"
            "利用場面: 役割allocation-reviewが配分を見直すとき。"
            "\n"
            "対象と出力: snapshotは現状を読み、claimは判断の材料を集め、commitは判断を保存する。"
            "snapshotとclaimは、値を書き換えれば保存できる原稿（decision_draft）と、選べる候補（candidate_choices）も返す。"
            "\n"
            "前提: commitには、claimで得たreadと判断の組が要る。材料が変わっていても保存し、次の見直しの契機にする。"
            "\n"
            "復元・後始末: 保存した判断は次の見直しで更新する。"
        ),
        "epilog": (
            "実行例:\n"
            "\n"
            "  atk config allocation snapshot\n"
            "  atk config allocation claim --save-claim\n"
            "  atk config allocation commit --decision-file <submissionの絶対パス>"
        ),
    },
    "atk config temporary": {
        "summary": "通常設定に重ねる一時指定を操作する",
        "description": "通常設定に重ねる一時指定を操作する。\n\n目的: 工程別モデル、従量課金の週予算、Code ModeとClaudeの週の利用枠の取り置きを一時的に上書きする。\n利用場面: 緊急時の追加課金接続などを一時的に指定するとき。\n対象と出力: ローカルの単一の上書き集合を操作する。期限はclaude_weekly_reserveだけが単独で、ほかのキーは共通。通常設定は保存し直さない。\n前提: set、clear、showを指定する。\n復元・後始末: clearで解除する。期限後は最新の通常設定へ戻る。",
        "epilog": "実行例:\n\n  atk config temporary show\n  atk config temporary clear",
    },
    "atk config temporary set": {
        "summary": "1つの一時設定を変更する",
        "description": "1つの一時設定を変更する。\n\n目的: KEYをVALUEで一時指定する。\n利用場面: 通常設定を保ったまま次の起動へ別の値を適用するとき。\n対象と出力: このホストだけの上書き集合へ追加する。共有設定は変えない。--untilは、claude_weekly_reserveではその解除だけの期限に、ほかのキーではclaude_weekly_reserveを除く集合全体の期限になる。保存値と期限を表示する。--json、エージェント環境、標準出力が端末でない場合は保存値と実効値をJSONで返す。稼働中のturnは切り替えない。\n前提: claude_weekly_reserve は off と次回のリセット時刻を示す --until を指定する。ほかの値は通常設定と同じ書式。期限は時差付きISO 8601で指定する。工程別モデルには`execute_models`など複数形のキーを使う。\n復元・後始末: temporary clearで解除する。期限を省略できるキーは省略時に明示解除まで維持する。",
        "epilog": "実行例:\n\n  atk config temporary set codex_payg_weekly_budget_usd 0\n  atk config temporary set claude_code_mode false --until 2030-01-01T12:00:00+09:00",
    },
    "atk config temporary clear": {
        "summary": "キーの一時指定、またはすべての一時指定を解除する",
        "description": "キーの一時指定、またはすべての一時指定を解除する。\n\n目的: 通常設定の適用へ戻す。\n利用場面: 緊急運用や一時的な変更を終えるとき。\n対象と出力: 指定したキーの一時値を除き、キーを省略した場合はすべて除く。保存値と期限を表示する。--json、エージェント環境、標準出力が端末でない場合は保存値と実効値をJSONで返す。通常設定は変更しない。\n前提: なし。\n復元・後始末: 再指定にはtemporary setを使う。",
        "epilog": "実行例:\n\n  atk config temporary clear",
    },
    "atk config temporary show": {
        "summary": "一時指定と適用期限を表示する",
        "description": "一時指定と適用期限を表示する。\n\n目的: 保存値と期限・実効値を確認する。\n利用場面: 通常設定との違いや期限切れを確かめるとき。\n対象と出力: ローカルの一時指定と期限を表示する。JSONの`until`はclaude_weekly_reserveを除く一時指定の期限、`claude_weekly_reserve_until`はその解除の期限である。--json、エージェント環境、標準出力が端末でない場合はJSONで返す。\n前提: なし。\n復元・後始末: 読取だけのため不要。",
        "epilog": "実行例:\n\n  atk config temporary show",
    },
    "atk ops": {
        "summary": "サービスのログを前回の点検位置から調べる",
        "description": "サービスのログを点検する。\n\n目的: 稼働中の異常を早期に見つける。\n利用場面: process-loopか手動での点検。\n対象と出力: 自ホストとops_sourcesのログを初回は24時間分、次からは増分だけ読み、異常候補をJSONで返す。statusがokなら読取成功で、異常の有無はcandidatesで分かる。読取失敗は終了1で、失敗元は前の位置から再試行する。\n前提: ops_sourcesには読み取り専用のコマンドだけを登録する。\n復元・後始末: 状態ディレクトリのoperations.jsonに位置を記録する。WIは変更しない。",
        "epilog": "実行例:\n\n  atk ops check\n  atk serve logs --since today --priority err\n  atk wi process-loop logs --since today --priority err",
    },
    "atk info": {
        "summary": "実行環境とpluginの位置・バージョンを表示する",
        "description": "実行環境とpluginの位置・バージョンを表示する。\n\n目的: atkが参照する実行環境を診断する。\n利用場面: 起動したディレクトリ、pluginのバージョンまたは設定の所在を確かめるとき。\n対象と出力: 現在ディレクトリ、実行ファイル、plugin rootとバージョン、設定ファイルと状態ディレクトリの所在を標準出力へ書く。\n前提: なし。\n復元・後始末: 読み取り専用のため不要。",
        "epilog": "実行例:\n\n  atk info",
    },
    "atk status": {
        "summary": "リポジトリ横断の進行と要対応を表示する",
        "description": (
            "リポジトリ横断の進行と要対応を表示する。\n\n"
            "目的: WI・レーン・委譲・公開と共有検証枠を一度に照会する。\n"
            "利用場面: 担当なしや停滞、公開中と稼働中のバージョンの差を確かめるとき。\n"
            "対象と出力: エージェント環境か`--json`の指定時はJSON、人は要約。取得できない範囲は未確認に分ける。"
            "リポジトリと系統ごとに、WIの区分の件数とレーン数（使用中N/上限M（担当が動作中・担当停止・回収待ち））を、"
            "`atk wi process-loop status`・`snapshot`・`candidates`と同じ形で示す（atk serveのWI一覧とprocess-loop画面は、未着手・待ち・処理中の3つで数える）。\n"
            "前提: 既定はローカル読取のみ。`--pull`を指定した場合だけprivate-notesを同期する。\n"
            "復元・後始末: 既定では作業状態を変えない。`--pull`のときは、同期に加えて所有を照合する。"
            "所有者の終了を確かめた処理中の項目はinboxへ戻し、添付`history.md`に経緯を追記してprivate-notesにcommit・pushする。"
        ),
        "epilog": "実行例:\n\n  atk status\n  atk status --target-repo github.com/owner/repo",
    },
    "atk setup-project": {
        "summary": "プロジェクトの指示ファイルを移行し共有スキルをリンクする",
        "description": "プロジェクトの指示ファイルを移行し共有スキルをリンクする。\n\n目的: Claude CodeとCodexが同じプロジェクト規範とスキルを読めるようにする。\n利用場面: プロジェクトの指示ファイルをAGENTS.mdへ統一するとき。\n対象と出力: 現在ディレクトリの指示を移行し、共有スキルのリンクを作成する。cleanでは配置済みリンクと、以前に複製した規範（`.claude/rules/agent-toolkit/`・`.claude/rules/agent-basics/`）を削除する。\n前提: 予期しない指示ファイルとリンク先は変更せず失敗する。\n復元・後始末: cleanで共有リンクと複製済み規範を削除できる。移行した指示ファイルはGit履歴から復元できる。",
        "epilog": "実行例:\n\n  atk setup-project\n  atk setup-project --clean",
    },
    "atk wi": {
        "summary": "作業依頼とユーザーへの確認・報告を操作する",
        "description": (
            "WIを登録、検索、編集する。AWIは作業依頼、UWIはユーザーへの確認や報告。\n"
            "\n"
            "保存先は `atk config get private_notes` が返すGitリポジトリ。\n"
            "対象リポジトリは通常カレントディレクトリのGit remoteで決まる。指定方法は各サブコマンドの--helpを参照。\n"
            "変更するサブコマンドは結果をcommitする。wi commitはprivate-notes全体の未コミット変更を対象にする。\n"
            "サブコマンドを省略すると一覧を表示する。"
        ),
        "epilog": "実行例:\n\n  atk wi list\n  atk wi show <WIのファイル名>\n  atk wi edit <WIのファイル名>",
    },
    **ATTACHMENT_HELP,
    "atk serve": {
        "summary": "WI・処理対象WI一覧・セッションのWebサーバーを起動しログを表示する",
        "description": "WI・処理対象WI一覧・セッションのWebサーバーを起動しログを表示する。\n\n目的: ワークアイテム、処理対象WI一覧、セッションをブラウザーから扱うWebサーバーを起動し、運用ログを参照する。\n利用場面: ユーザーがAWIの投入、編集、採否、処理対象WI一覧とセッションの閲覧をブラウザーで行うとき、または障害を調査するとき。\n対象と出力: 通常は指定したホストとポートで待機し、private-notesを読み書きする。`logs`は直近100行を表示し、`--follow`では追従する。systemdのあるLinuxではuser serviceのjournalを、それ以外（Windowsなど）では`atk serve`が保存したファイルを読む。\n前提: 待受のホストとポートは、オプション、環境変数`AGENT_TOOLKIT_SERVE_HOST`と`AGENT_TOOLKIT_SERVE_PORT`、`atk config`の`serve_host`・`serve_port`の順に解決する。参照元も`atk config`の`serve_*`キーで指定する。dotfilesの作業ツリーから起動すると、`update-dotfiles`が公開した配布物へ移って動く。作業ツリーのコードで動かす時は`--launched-code`を付ける。\n復元・後始末: 停止はそのプロセスの終了で行う。ブラウザーから行った変更はprivate-notesへcommitする。",
        "epilog": "実行例:\n\n  atk serve --port=28766\n  agent-toolkit/scripts/atk serve --launched-code  # 作業ツリーのコードでの試走\n  atk serve logs --follow",
    },
    "atk config": {
        "summary": "XDG関連パス・モデル設定・公開担当を確認・変更する",
        "description": "XDG関連パスと設定を確認・変更する。\n\n目的: 設定、状態、データの各ディレクトリ、private-notesの解決結果と変更できる設定を確認し、変更できる設定を更新する。サブコマンドを省略した場合はshowと同じ動作をする。実装はexecute、オーケストレーターはorchestrate、レビューはreview、執筆はwrite。実装の候補順は`atk config set execute_models`で共有する。このホストだけで候補列を一時的に置き換えるには`atk config temporary set execute_models`を使う。現在の候補は`atk config usage`で確認する。\n利用場面: 接続・予算・許可などの設定を切り替えるとき。コマンドが参照するパスを確認するとき。\n対象と出力: サブコマンドを省略した場合はshowと同じく、設定ファイルと環境変数から解決した値を標準出力へ書く。\n前提: 設定ファイルはXDGの設定ディレクトリ配下に置く。環境変数`AGENT_TOOLKIT_STORAGE_ROOT`を指定すると、設定・状態・データ・キャッシュ・private-notesをすべてその絶対パスの配下へ置く（`AGENT_TOOLKIT_PRIVATE_NOTES`の指定が優先する）。存在しない場合は各設定の初期値を表示する。設定ファイルにある知らないキー（廃止したキーを含む）は無視する。\n復元・後始末: `set`で変更した値は`set`で元の値へ戻す。",
        "epilog": "実行例:\n\n  atk config show\n  atk config get private_notes\n\n" + CONNECTION_GUIDE_NOTICE,
    },
    "atk config show": {
        "summary": "XDG関連パスと設定を一覧表示する",
        "description": "XDG関連パスと設定を一覧表示する。\n\n目的: XDG関連パス、Claude・Codexの接続・予算・利用許可などを`<キー> <値>`で1キー1行ずつ表示する。各キーの受理値と初期値は`atk config set --help`に示す。工程別のモデル候補は`execute_models`などで期間配分の判断を上書きできる。現在の候補は`atk config usage`に示す。利用上限での待機と週の利用枠の取り置きは設定キーではなく期間配分の上限の方針で決まり、`atk config usage`に示す。\n利用場面: 現在の設定値を確認するとき。サブコマンドを省略した場合も同じ動作をする。キーを付けると`atk config get`と同じくその値だけを出す。\n対象と出力: 設定ファイルと環境変数を読み取り、標準出力へ一覧を書く。通信や設定の書き換えは行わない。確定できない項目は表示せず、原因と次の操作を標準エラーに示して終了2で返す。端末で表示する場合、このホストで最後にCodexの委譲を起動したときの速度の判定と時刻を標準エラーに表示する。\n前提: 設定ファイルが未作成の場合も各設定の初期値を表示する。系列名の解決は委譲の起動時に行う。\n復元・後始末: 読み取り専用のため不要。",
        "epilog": "実行例:\n\n  atk config show",
    },
    "atk config get": {
        "summary": "1件以上の設定値を取得する",
        "description": "1件以上の設定値を取得する。\n\n目的: 指定した設定キーの値を指定順に1行ずつ出力する。工程別モデルの上書きは複数形（`execute_models`など）で、未設定なら空行を返す。単数形（`execute_model`など）は、その工程の現在の候補列（系列名を含む）を返す。実装（execute）などの出所は `atk config usage`、このホストの一時指定の期限は `atk config temporary show` で確認する。\n利用場面: シェルから`private_notes`などの解決値または工程の現在の候補列を取得するとき。\n対象と出力: 設定ファイルと環境変数を読み取り、標準出力へ値だけを書く。未知のキーは終了コード2で理由を示す。\n前提: KEYは`atk config show`が出力するキーと同じ名前で指定する。系列名の解決は委譲の起動時に行う。\n復元・後始末: 読み取り専用のため不要。",
        "epilog": (
            "実行例:\n\n  atk config get private_notes\n  atk config get write_models execute_models\n\n"
            "  execute_modelsだけが未設定なら、1行目はwrite_modelsの値、2行目はexecute_modelsの空行です。\n"
            "  末尾の空行が見分けにくいときは、atk config get execute_models で単独の値を確認できます。"
        ),
    },
    "atk config approval-request": {
        "summary": "接続・課金の設定の変更をユーザーに承認してもらうUWIを出す",
        "description": "接続・課金の設定の変更をユーザーに承認してもらうUWIを出す。\n\n目的: 確認に答える人がいない実行（agents_serverの担当、Codex）でも、ユーザーが承認した接続・課金の設定と一時指定の変更だけを実行できるようにする。工程別のモデルは期間配分の判断が許可の範囲で選ぶため、承認の対象にしない。\n利用場面: `atk config set`の保護対象のキー、`temporary set`・`temporary clear`（claude_weekly_reserveを次回リセットまで外す操作とその解除を除く）、保護対象の`update`を、確認に答える人がいない実行で行う前（`atk config`に断られてからでも、承認が要ると分かった時点で先に出してもよい）。\n対象と出力: `--`に続く`atk config`の引数（`update`は標準入力の操作のJSON）と`--reason`から、固定の雛形で本文を組み立て、選択肢「許可する」「許可しない」の質問のUWIをprivate-notesへ保存する。本文は実行するコマンド、変わるキーの現在の実効値と変更後、期限、理由を示す。保存したファイル名と、回答後に実行するコマンドを標準出力へ書く。ユーザーが「許可する」と回答すると、中身（サブコマンド、キー、値、期限、操作）が一致する変更を`--scope`の回数まで`atk config`が確認なしで保存する。\n前提: 承認の要らない操作と解析できない引数は終了コード2で拒否する。\n復元・後始末: 不要になったUWIは`atk wi reject`で終える。回数を使い終えた承認は再び使えない。",
        "epilog": "実行例:\n\n  atk config approval-request --reason '締切前の修正に従量課金を使う' -- temporary set codex_payg_weekly_budget_usd 30 --until 2030-01-01T12:00:00+09:00\n  atk config approval-request --reason 'Claudeの従量課金の週予算を決める' -- set claude_payg_weekly_budget_usd 50",
    },
    "atk config snapshot": {
        "summary": "設定画面の取得に使う設定一覧をJSONで出力する。",
        "description": "設定の保存値・実効値と編集情報を取得する。\n\n目的: 設定画面の表示データを取得する。\n利用場面: SSH先の設定取得を診断するとき。\n対象と出力: 実行先の設定と編集情報を標準出力へJSONで書く。\n前提: SSH先でatkを起動できること。\n復元・後始末: 通常の読取では不要。",
        "epilog": "実行例:\n\n  atk config snapshot",
    },
    "atk config update": {
        "summary": "設定画面から受け取った設定操作を適用する。",
        "description": "設定画面の操作を反映する。\n\n目的: 設定画面から受け取った操作を実行する。\n利用場面: SSH先の設定を保存するとき。手で値を変更するときはsetなどを使う。\n対象と出力: 実行先の設定を変更し、結果を標準出力に書く。保存できれば、一時指定・環境変数が優先して実効値が指定値にならないときも成功で終わり、優先元を結果に添える。\n前提: 設定操作を表すUTF-8のJSONオブジェクト1件を標準入力へ渡す。\n復元・後始末: 保存値は以前の値に再設定する。一時設定はconfig temporary clearで解除する。",
        "epilog": "実行例:\n\n  atk config update",
    },
    "atk config set": {
        "summary": "変更可能な設定値を更新する",
        "description": "変更可能な設定値を更新する。\n\n目的: 変更できる設定値を更新して設定ファイルへ保存する。\n利用場面: Claude・Codexの接続認証・従量課金週次予算・Code Mode・Codexのリセット権の自動使用、`atk serve`の待受と接続先を切り替えるとき。\n対象と出力: Code Modeなどの共有キーはprivate-notesの`atk-config.json`へ保存する。private-notesがない場合とホスト固有キー（接続先・資格情報、`serve_port`など）は`config.json`へ保存する。従量課金の週次予算は、アカウント名（`claude_payg_account`など）のある端末では同じ名前の端末で共有する1つの値として、ない端末では`config.json`へ保存する。アカウントごとの設定（`codex_auto_reset`）は`--account`を付けたときだけ保存し、付けない指定は拒否する。指定値が実効値にならない場合は優先元を示して終了2で返す。ホストだけ一時的に変えるには`atk config temporary`を使う。\n工程別モデル:\n  orchestrate_models、execute_models、review_models、review_fast_models、chores_models、chores_fast_models、write_models。\n  実装はexecute_models、日本語の書き直しはwrite_modelsを使う。全工程の候補順を共有する。執筆とホスト別の一時指定は単独の候補でもよく、それ以外はclaudeとcodexを各1つ以上含める。執筆の指定候補がすべて使えないときは委譲元が書く。許可と予算は変えない。試す順にASCIIカンマで区切る。\n  claude・codex・agyは <engine>:<model>[/<effort>]、OpenCodeは opencode:<provider>/<model>[@<effort>]（orchestrate_modelsでは不可）。省略時はmedium。非対応なら列全体を保存せず使える値を示す。確認できなければ警告して保存する。\n  設定: atk config set execute_models claude:sonnet/low,codex:astra/medium\n  確認: atk config get execute_models（現在の候補は atk config usage）\n  解除: atk config set execute_models --clear\n  単数形のキーは終了2で移行先を案内する。\n\n前提: KEYは変更できるキー。支払い区分はサブスクリプション・クレジット・従量課金（`payg`）の3つで、サブスクリプションはログイン、クレジットは専用接続の設定、従量課金は接続と週予算で決める。従量課金の許可と週次上限はClaude用の`claude_payg_weekly_budget_usd`、Codex用の`codex_payg_weekly_budget_usd`、Gemini用の`gemini_payg_weekly_budget_usd`（いずれも初期値`0`、数値USD、または`unlimited`。それぞれの製品の今週の使用額だけと比べる）で制御する。利用上限での待機と、ユーザーの手動利用のために委譲で使い残す週の利用枠の取り置きは、設定キーではなく期間配分の判断が製品ごとに決める（判断がない間、Claudeは5時間枠・週次の上限で許可した同じClaudeの別の接続へ移り、移れなければ解除を待ち、週の利用枠を取り置かない（従量課金の週予算の残りがなく、使用率が週の経過の割合を超えている間は、process-loopの新しい作業をClaudeで始めない。今止めているかは`atk config usage`で確かめる）。Codexは5時間枠の上限だけ待って取り置かない。旧キー`claude_worker_quota_guard`・`claude_worker_quota_margin_percent`・`claude_usage_limit_wait`・`codex_worker_quota_guard`・`codex_worker_quota_margin_percent`・`codex_usage_limit_wait`は廃止し、保存済みの値は読まない）。`codex_auto_reset`（初期値`false`、アカウントごとの設定）はONのアカウントでCodexの週の利用枠を取り置かず、週次の利用上限に届いたときにリセット権があれば1回使って続けるかを制御する（期間配分の見直しが温存を選んだ週の期間は使わない）。`claude_code_mode`（初期値`true`）は対話Claude CodeのCode Modeを制御する。`codex_credits_provider`と`codex_payg_provider`はCodexの`config.toml`に定義したprovider ID 1つを受理し、初期値は空（`codex_payg_provider`は`openai`も可。`codex_credits_provider`は`openai`および`codex_payg_provider`と同値は不可）。切替の規則と条件ごとの設定例はガイドに示す（URLは末尾を参照）。`serve_host`は待受ホスト、`serve_port`は1〜65535の待受ポート（初期値はLinux等28766、Windows28876）、`serve_encrypted_transport`はアプリケーション層の暗号化の有効・無効（true・false、初期値false）、`serve_auth`は登録したパスキーでログインした人だけに画面を使わせるか（true・false、初期値false）、`remote_hosts`はSSH接続先名のJSON文字列配列を受理し、`atk serve`の次回起動から反映する（`serve_auth`は起動し直さなくても反映する）。`serve_auth`を`true`にするには、先に`atk serve`の設定画面でパスキーを登録する。保存すると、登録済みのパスキーを表示する。画面を開けなくなったら、そのホストで`atk config set serve_auth false`を実行する。\n既定値と固定: 既定値と同じ値を指定するとキーを保存せず（保存済みの値は消す）、以後も既定値に従う（既定値が変われば新しい既定値で動く）。既定値と異なる値を指定すると、その値に固定する。アカウントごとの設定と表を持つ設定（`repositories`・`account_settings`）は対象外とする。従量課金アカウント名のある端末の週次予算では、0の指定も`--clear`も共有の値を0にし、同じ名前の全端末に及ぶ。\n復元・後始末: 週次予算のその場合を除き、`--clear`で保存値（共有設定を含む）を消し、既定値に従う状態へ戻す。元の値へ戻す場合は同じコマンドで以前の値を設定する。Codexのprovider IDは空文字列を設定して解除する。",
        "epilog": "gemini_credits_api_key: "
        + env_values.GEMINI_NOTICE
        + "\n\n実行例:\n\n  atk config set codex_payg_weekly_budget_usd 30\n  atk config set claude_code_mode false\n  atk config set agents_concurrency --clear\n\n"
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
        "summary": "repositoryの編集可否とprocess-loop対象・検証OS・系統・公開担当を管理する",
        "description": "repositoryの扱いを管理する。\n\n目的: repositoriesのJSON mapと公開担当を管理する。公開担当はprivate-notesのatk-repository-publishersに別途保存する。\n利用場面: 公開担当（set --publisher）を変更するとき。編集可否、process-loop対象、検証OS、継続して作業が入るブランチ（系統）を登録するとき。\n対象と出力: private-notesがある場合、pathとprocess_loop以外の属性は全端末で共通の共有設定（private-notesのatk-config.json）へ、pathとprocess_loopはこの端末のconfig.jsonへ保存する。この端末のconfig.jsonに残る共通の属性は、次のatkの実行で共有設定へ自動で移す。共有設定に同じ登録があって値が違うときは、他の端末が使っている共有の値を残し、この端末の値は使わない。使わなかった値の記録は14日間、repos listと設定画面の該当する登録に表示する。\n前提: 識別子はoriginの正規化URL、originなしは元repositoryの絶対パス。worktreeも同じ扱いとなる。未登録は編集不可。\n復元・後始末: setで以前の属性へ戻し、removeで登録を削除できる。",
        "epilog": "実行例:\n\n  atk config repos list\n  atk config repos add example.org/team/repo --edit awi",
    },
    "atk config repos add": {
        "summary": "未登録repositoryを追加する",
        "description": "未登録repositoryを追加する。\n\n目的: REPOを--edit allow|awi|denyで登録する。\n利用場面: 編集可否を初めて設定するとき。\n対象と出力: private-notesがある場合、pathとprocess_loop以外の属性は共有設定（private-notesのatk-config.json）へ、pathとprocess_loopはこの端末のconfig.jsonへ保存する。private-notesのない端末とoriginのないrepositoryでは、すべての属性をこの端末のconfig.jsonへ保存する。\n前提: cloneのないURLも登録できる。ローカルパスならoriginを解決する。pathは任意だがprocess-loop対象では同じrepositoryの実在するworktreeが必要。platformsはlinux,windowsのカンマ区切りで、省略時は両方を対象とする。--branchesはoriginに実在するブランチ名のカンマ区切りで、--default-branch（系統を省略したWIの宛先）が必要。--merge-fromは<取り込む側>=<取り込み元>で、取り込む側のリリース前に取り込み元のマージを求める。系統の登録にはpathが必要。系統ごとにWIの宛先とprocess-loopの処理対象が分かれる。\n復元・後始末: repos removeで登録を削除できる。",
        "epilog": "実行例:\n\n  atk config repos add <リポジトリのパス> --edit allow --process-loop --platforms windows\n  atk config repos add <リポジトリのパス> --edit allow --process-loop --branches release-1.x,main --default-branch main --merge-from main=release-1.x",
    },
    "atk config repos set": {
        "summary": "登録済みrepositoryの指定属性を変更する",
        "description": '登録済みrepositoryの属性を変更する。\n\n目的: 指定した属性だけを更新して他の属性を保持する。公開担当は--publisher hereでこの場所、--publisher USER@HOSTでremote_hostsの照会で特定できた場所へ移す。エージェントはユーザーの指示がある場合だけ--user-instructionを付ける。\n利用場面: 編集可否・ローカルパス・検証OS・系統を変えるとき。\n対象と出力: private-notesがある場合、パスとprocess_loop以外の属性は共有設定へ、パスとprocess_loopはこの端末のconfig.jsonへ保存する。端末側だけに残る共通の属性は、変更のときに共有設定へ移す。別の端末で登録済みのrepositoryは--pathだけでこの端末のcloneを関連付ける。パスはcwd起点の絶対パスへ正規化し、originが登録と違うcloneは拒否する。\n前提: 登録済みの識別子を指定する。--no-process-loopで対象から外す。--branches ""で系統の登録（default_branchの系統と取り込み元を含む）を外す。登録から外した系統を宛先に持つWIはblocked_reason=branch-unregisteredで着手不能になる。\n復元・後始末: 同じ操作で以前の値を設定できる。',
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
        "description": "リポジトリの登録内容を一覧表示する。\n\n目的: edit・path・process_loop・platformsと、系統を登録したrepositoryのbranches・default_branch・merge_fromを確認する。\n利用場面: 編集や設定変更の前に扱いを確認するとき。\n対象と出力: 人の端末では編集可否・process-loopの対象か・検証OSと登録属性を表示する。公開担当がある場合は端末とJSONの両方にpublisherを表示する。--json、エージェント環境、標準出力が端末でない場合は従来のJSON mapを返す。\n前提: 登録がなければその旨を表示する（JSONでは空のmap）。\n復元・後始末: 一覧表示だけなら不要。",
        "epilog": "実行例:\n\n  atk config repos list",
    },
    "atk wait-background": {
        "summary": "バックグラウンド実行の終了か期限まで待つ",
        "description": "バックグラウンド実行の終了か期限まで待つ。\n\n目的: 背景のBashや組み込みのAgentだけを待つメインと、期日が待機上限より前にある経過時間の義務を持つメインを、完了通知に加えて期限でも起こす。\n利用場面: Claude Codeで`run_in_background=true`のBashとして起動する。委譲を待つ`atk agents wait`と並べて起動してもよい。\n対象と出力: 指定した出力ファイルのいずれかの末尾に終了状態の行（`[exited with code N]`）が現れたら、そのパスと終了コードをJSONで1行出力して終了コード0で返る。期限までに現れなければ終了コード3で返る。出力ファイルを省略すると期限だけで返る。期限は`--timeout`と`atk agents wait`の待機上限の短い方である。\n前提: 出力ファイルは起動の結果が示した実在の絶対パスで渡す。\n復元・後始末: 読み取り専用のため不要。終了コード3では、対象が未終了で期日の義務もなければ同じコマンドを再発行する。",
        "epilog": "実行例:\n\n  atk wait-background /tmp/claude-1000/project/session/tasks/abc123.output\n  atk wait-background --timeout 600",
    },
    "atk weekly": {
        "summary": "週次の作業を実行し、OSのスケジューラへ定期確認を登録する",
        "description": "Claudeの週間上限に連動する週次作業を実行し、OSのスケジューラへ定期確認を登録する。\n\n目的: 有効な週次作業をClaudeの週間上限のリセットから12時間後に始まる1週間ごとに1回だけ実行する。\n利用場面: `run`は`atk serve`の定期の判定とOSのスケジューラが呼ぶ。`atk serve`を常駐させないホストでは`install`で定時起動を登録し、不要になれば`uninstall`で解除する。\n対象と出力: `run`は最新の回で結果のUWIが未保存の作業のうち、このホストで有効なもの（メタ分析、外部情報の調査、設計の点検）を前景で1件ずつ`atk run-skill`の経路で実行する。リセットを確認できない間は自動起動を見送って終了コード1を返し、1日以上続けばUWIで1回だけ知らせる。確認できた場合、到来済みの回のうち最新の1回だけが対象になる。`install`はLinuxでは`atk-weekly.service`と`atk-weekly.timer`をsystemdのユーザー設定へ書いて有効にし、Windowsではタスクスケジューラへ`agent-toolkit-weekly`を登録し、15分ごとに週次の起動条件を確かめる。以前の登録は`install`の再実行で更新する。\n前提: `install`はPATHのうちプラグインの一時配置以外の`atk`か、`--atk-command`の絶対パスを登録する。Linuxの登録はinstall時のPATHを固定する。\n復元・後始末: `uninstall`で登録を解除する。`run`の実行記録は状態ディレクトリの`session-review/weekly/`に残る。",
        "epilog": "実行例:\n\n  atk weekly run\n  atk weekly install\n  atk weekly uninstall",
    },
    "atk agents": {
        "summary": "委譲先の状態を確認し、通知や結果を受け取る",
        "description": (
            "agents_serverで起動した委譲先を確認し、通知や結果を受け取る。\n"
            "\n"
            "waitは起動したルートセッションで実行する。notifyは自分を起動した委譲元へ送る。\n"
            "listは保持中の委譲先を表示し、showとlogsは指定した委譲先の詳細と記録を表示する。"
        ),
        "epilog": "実行例:\n\n  atk agents wait\n  atk agents list\n  atk agents show <session_id>\n  atk agents logs <session_id> --follow\n  atk run-script cost-metrics -- --only mcp --since YYYY-MM-DD  # MCPの件数・結果（invalid_inputなど）・所要（p95_msなど）",
    },
    "atk agents wait": {
        "summary": "委譲先の終了結果または通知を待つ",
        "description": (
            "委譲先の終了結果または通知を待ち、回収できた分を表示する。\n"
            "満員で起動を断られた後は、担当を始められる空きも待つ。空くと、statusがvacancyの行を表示して終わる。\n"
            "\n"
            "起動したルートセッションで実行する。環境から解決できない場合は、起動応答のroot_session_idを渡す。\n"
            "待機上限は、Claude Codeでキャッシュ保持が1hなら1740秒、5mなら270秒、その他のホストでは270秒。\n"
            "Claude CodeでCLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1の場合は、上限を最大540秒とする。\n"
            "外部のtimeout、パイプ、他コマンドとの連結を使わずに単独で実行する。ホスト別の起動方法は\n"
            "agent-toolkit:delegate/references/wait.md「待機区間の構成」を参照。\n"
            "\n"
            "対象のsession_idと終了statusを確認する。終了行がない、またはstatusがrunningなら未回収。\n"
            "終了コード3ならrunning行のnext_actionに従い、同じコマンドで待機を続ける。\n"
            "利用上限で保留中の担当は、running行のnext_actionに従い、解除を待つか別の候補へ引き継ぐかを選ぶ。保留中でない担当は開始からの経過を見込みと比べ、"
            "見込みを超えていれば成果物の側（commit、CIのrun、出力ファイル）を観測してから再実行する。\n"
            "awaiting_replyは委譲元の応答待ちで、待機を終わらせない。\n"
            "終了コード10の場合は直ちに再実行せず、委譲元の応答や対象の有無を確認する。"
            "終了コード8の場合は先行する待機の出力を読む。他の失敗は診断に従う。\n"
            "\n"
            "人向けの通常出力は1件1行のJSON。エージェント環境では次の操作と終了・通知の要約を先に表示する。\n"
            "表示しきれない本文は、終了行のagent_message_pathまたは通知本文ファイルから読む。\n"
            "後続へ渡すのは本文のパス。案内した結果は待ち行列から除かれるため追加の回収は不要。\n"
            "出力を失った場合はwait-journal/journal.jsonlの末尾のrowにあるagent_message_pathを読む。"
        ),
        "epilog": "実行例:\n\n  atk agents wait\n  atk agents wait --root-session-id <起動応答のroot_session_id>",
    },
    "atk agents effort": {
        "summary": "自身または直接の子のeffortを1段上げ下げする",
        "description": "自身または直接の子のeffortを1段上げ下げする。\n\n目的: 同じセッションの次turnの推論量を調整する。\n利用場面: 成果や規範量に応じて推論量を調整するとき。\n対象と出力: orchestrateを除くtask/delegateの現在値と変更結果をJSONで返す。端では変更しない。\n前提: upまたはdownを指定する。対象ID省略時は自身、指定時は自身または直接の子だけを受理する。実行中turnは中断しない。自己変更時は現在turn終了後に1回再開する。受理段を確認できないモデルは理由を返す。\n復元・後始末: 逆方向の操作で戻せる。応答不明時は自動で再送せず、atk agents showで現在値を確認する。",
        "epilog": "実行例:\n\n  atk agents effort up\n  atk agents effort down <子のsession_id>",
    },
    "atk agents start": {
        "summary": "担当を起動し、依頼を渡す（`--handoff-from <ID>`なら、終わった担当の仕事を後任へ引き継ぐ）",
        "description": (
            "担当を起動し、依頼を渡す。\n\n"
            "目的: 調査・実装・レビュー・定型作業を、別の会話の担当へ頼む。\n"
            "利用場面: 並行に進めたい仕事か、自分と独立した目で確かめたい仕事があるとき。\n"
            "対象と出力: 依頼本文と役割から担当を1つ起動し、`session_id`と、省いた値から決めた`defaults`をJSONで書く。結果がエラーなら終了コード1を返す。\n"
            "前提: 作業ディレクトリは`-C`か`--lane`で決め、どちらも省けばカレントディレクトリになる。役割の入力の名前は`atk run-script delegation-prompt -- --kind inputs <役割名>`で確かめる。\n"
            "復元・後始末: 結果は`atk agents wait`で受け取る。応答を失ったときは出し直さず、`atk agents list`で起動の有無を確かめる。"
        ),
        "epilog": "実行例:\n\n  atk agents start '<依頼本文>' --step chores\n  atk agents start --role explore '<質問と範囲>'\n  atk agents start --role exec-review --param レビュー基準=WI --param WI記録=<WI> -C <作業ツリー>\n  atk agents start --prompt-file <依頼のファイル> --lane lane-03",
    },
    "atk agents start-submit": {
        "summary": "要求IDを付けた起動を1回だけ受け付けさせる",
        "description": (
            "要求IDを付けた起動を1回だけ受け付けさせる。\n\n"
            "目的: 起動の応答を失っても同じ担当を二重に起動せず、同じ要求の記録から起動した担当を特定できるようにする。\n"
            "利用場面: process-loopのスーパーバイザーなど、再起動や再試行をまたいで同じ起動を照会する呼出元が担当を起動するとき。\n"
            "対象と出力: 要求IDと、`atk agents start`と同じ引数を受け、受付の記録（request_status）を書く。起動の完了は待たない。満員ならrequest_statusをfullとして断り、記録を残さない。結果がエラーなら終了コード1を返す。\n"
            "前提: 要求IDは、呼出元が起動の前に決めて持つUUID v4とする。記録は呼出元のセッションごとに持つ。\n"
            "復元・後始末: 応答を失ったときは別のIDで起動し直さず、`atk agents start-status`で同じIDを照会する。満員で断られたときは、`atk agents wait`で空きを待ち、同じIDで出し直せる。"
        ),
        "epilog": "実行例:\n\n  atk agents start-submit <UUID v4> '<依頼本文>' --step chores",
    },
    "atk agents start-status": {
        "summary": "要求IDの起動結果を照会する",
        "description": (
            "要求IDの起動結果を照会する。\n\n"
            "目的: 受け付けた起動と引き継ぎの成否を、起動の応答を失った後も同じ記録から確かめられるようにする。\n"
            "利用場面: `atk agents start-submit`で受け付けた起動か、引き継ぎ（要求ID `handoff-<前任のsession_id>`）の結果を確かめるとき。\n"
            "対象と出力: request_status（not_found、pending、started、failed、unknown）と、startedならsession_idを書く。担当の今の状態は`atk agents show`で確かめる。結果がエラーなら終了コード1を返す。\n"
            "前提: 起動を受け付けさせたセッションと同じ呼出元のセッションで実行する。\n"
            "復元・後始末: 読み取りだけで、記録を変えない。"
        ),
        "epilog": "実行例:\n\n  atk agents start-status <UUID v4>",
    },
    "atk agents send-message": {
        "summary": "担当へ追加の指示を送る",
        "description": (
            "担当へ追加の指示を送る。\n\n"
            "目的: 起動した担当へ、訂正・次の依頼・定型の指示を届ける。\n"
            "利用場面: 実行中の担当の方針を直すときと、終わった担当に同じ会話で続きを頼むとき。\n"
            "対象と出力: 本文か定型の指示を届け、配送の結果（delivery）をJSONで書く。担当の応答は待たない。結果がエラーなら終了コード1を返す。\n"
            "前提: 定型の指示の入力の名前は`atk run-script delegation-prompt -- --kind inputs <役割名>`で確かめる。\n"
            "復元・後始末: 届いたか分からないときは、`atk agents show <session_id> --delivery-id <delivery_id>`で確かめ、未配送なら同じ宛先・本文に同じ`--delivery-id`を付けて出し直す。"
        ),
        "epilog": "実行例:\n\n  atk agents send-message <session_id> '<本文>'\n  atk agents send-message <session_id> --instruction 再レビューせよ --param round=2 --param 対象HEAD=<完全OID>",
    },
    "atk agents kill": {
        "summary": "担当の実行中のturnを中断する",
        "description": (
            "担当の実行中のturnを中断する。\n\n"
            "目的: 続けなくてよい担当か、指示が届かない担当の作業を止める。\n"
            "利用場面: 担当の作業が不要になったとき。方針を直すだけなら`atk agents send-message`を使う。\n"
            "対象と出力: 中断を頼んで終了を待ち、状態をJSONで書く。結果がエラーなら終了コード1を返す。\n"
            "前提: 対象の`session_id`を1つ指定する。\n"
            "復元・後始末: 中断した担当の結果は`atk agents wait`で受け取る。"
        ),
        "epilog": "実行例:\n\n  atk agents kill <session_id>\n  atk agents kill <session_id> --stop",
    },
    "atk agents stop": {
        "summary": "終わった担当を破棄する",
        "description": (
            "終わった担当を破棄する。\n\n"
            "目的: 続ける予定のない終わった担当を一覧から除き、資源を解放する。\n"
            "利用場面: 終わった担当がもう要らないとき。\n"
            "対象と出力: 成功すると空のオブジェクトを書く。結果がエラーなら終了コード1を返す。\n"
            "前提: 実行中の担当は破棄しない。先に`atk agents kill`で止める。\n"
            "復元・後始末: 未受領の結果も破棄されるため、先に`atk agents wait`で受け取る。"
        ),
        "epilog": "実行例:\n\n  atk agents stop <session_id>",
    },
    "atk agents transfer-ownership": {
        "summary": "前任の会話が起動した担当を引き取る",
        "description": (
            "前任の会話が起動した担当を引き取る。\n\n"
            "目的: 終了した前任が起動した担当の結果と通知を、後任の`atk agents wait`で受け取れるようにする。\n"
            "利用場面: 会話を交代した後、前任の担当が動作中か、結果が未回収で残るとき。process-loopの交代ではスーパーバイザーが自動で行う。\n"
            "対象と出力: 引き取った担当を書く。process-loopのオーケストレーターが前任のオーケストレーターを指定すると、退いた全世代の未回収の担当を引き取る。結果がエラーなら終了コード1を返す。\n"
            "前提: 前任の会話が終了していること。\n"
            "復元・後始末: 担当の作業は止めない。同じ引数で再実行しても重複しない。"
        ),
        "epilog": "実行例:\n\n  atk agents transfer-ownership --predecessor-session-id <前任のsession_id>",
    },
    "atk agents notify": {
        "summary": "自分を起動した委譲元へ本文を1件送る",
        "description": "自分を起動した委譲元へ本文を1件送る。\n\n目的: 委譲先が自身のturnを終了せずに委譲元へ本文を1件届ける。委譲元の判断が要る事項を、委譲先の作業を止めずに早く届ける。\n利用場面: 想定外事象、エスカレーションまたは続行できない理由を完了報告より前に通知するとき。\n対象と出力: 環境変数から通知先と送信元を解決し、通知ファイルを1件作成する。\n前提: `AGENT_TOOLKIT_OWNER_SESSION`を保持する委譲先で実行し、本文を`--body`か`--body-file`で渡す。\n復元・後始末: 委譲先を起動した主体が`wait`の結果で受け取ると通知ファイルは削除される。非0で終了した場合は同じ事象を完了報告へ含める。",
        "epilog": "実行例:\n\n  atk agents notify --body='チェックに使うコマンドが未導入で実行できない'",
    },
    "atk agents list": {
        "summary": "保持中の委譲sessionを識別・活動情報とともに一覧表示する",
        "description": "保持中の委譲sessionを識別・活動情報とともに一覧表示する。\n\n目的: 委譲sessionの識別子、名前、モデル、状態と親子関係を一覧表示する。\n利用場面: 識別子を失ったsessionの回復または残作業の調査をするとき。\n対象と出力: 共有状態ファイルを読む。人の端末では、表示するsessionを持つrootと、活動記録のPID・作成時刻が生存を示すrootを見出しにしたツリーを表示し、各session IDの右側へラベルと`engine:model/effort`、直近の行動または進捗（利用上限の解除待ちとAPI再試行はその状態）、経過時間、コンテキスト使用量と状態を並べる。コンテキスト使用量は委譲先の直近のモデルのコンテキストのトークン数（累計課金量ではない）で、`53.5k/5%`のように小数1桁の`k`と、上限が分かる場合は整数の使用率で示す。上限が不明なら使用量だけ、使用量が不明なら使用量を省く。端末幅が狭い場合はsession IDを省略せず右側の説明を短くする。`--watch`は人の端末で約2秒ごとに一覧を描き替え、Ctrl-Cで終了する。エージェント環境と端末以外への出力では`--watch`を拒否する。エージェント環境では同じroot配下のsessionを1行のJSONで返す。`--json`を指定すると、エージェント環境でなくても同じ内容をJSONで返す。エージェント向け一覧は識別子、状態、ラベル、直近操作、結果保留、初回とturnの開始時刻、活動の経過とAPI失敗の診断を返す。コンテキスト使用量は人の端末の表示だけに含め、エージェント環境の出力には含めない。実行条件と委譲プロンプトは`atk agents show`が返す。\n前提: オプション省略時は未回収結果を持たない終了済みsessionを除く。エージェント環境でルートsessionとの対応を確認できず一覧が空の場合は、MCPの`list`を1回呼び出してから再実行する。\n復元・後始末: 読み取り専用のため不要。",
        "epilog": "実行例:\n\n  atk agents list\n  atk agents list --include-terminated\n  atk agents list --watch",
    },
    "atk agents show": {
        "summary": "指定した委譲sessionの詳しい状態を表示する",
        "description": "指定した委譲sessionの詳しい状態を表示する。\n\n目的: 1件の委譲sessionの起動条件と現在状態を診断できる形で表示する。\n利用場面: 起動の本文、作業場所、モデルまたは停滞状況を調査するとき、または未確定の`send_message`の配送結果を`--delivery-id`で確かめるとき。\n対象と出力: 共有状態ファイルから指定sessionを読み、単一のJSON文書として標準出力へ書く。`--delivery-id`を指定した場合は配送結果（`mark`・`next_action`など）を`delivery`へ含める。`AI_AGENT`・`CODEX_CI`・`CLAUDECODE`・`CURSOR_AGENT`のいずれかが設定されたエージェント環境では空白を含めない1行で書き、それ以外の環境では字下げして書く。コンテキスト使用量を除き、いずれの環境でも値は同じである。活動は`seconds_since_activity`、API失敗は種別、HTTP状態、経過時間を返す。失敗で終わったsessionの理由は、結果の回収と解放の後も`error`で返す。エージェント環境でない場合だけ、観測済みのコンテキスト使用量と上限を`context_tokens`と`context_window`で返し、不明な値の項目は省く。\n前提: 対象と同じルートセッションで実行し、完全なsession識別子を指定する。\n復元・後始末: 読み取り専用のため不要。",
        "epilog": "実行例:\n\n  atk agents show <session_id>\n  atk agents show <session_id> --delivery-id <delivery_id>\n\n実値の取得:\n\n  atk agents list",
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
            "担当のID（`a2-`で始まる）を渡すと、交代で替わった会話を古い順に全部出し、境目に`--- 会話が替わった: <前の会話ID> → <次の会話ID> ---`を置く。"
            "会話のIDを渡すとその会話だけを、`--follow`では最新の会話だけを出す。\n"
            "`--all`と`--project-dir`はClaude Codeの親とCodexの記録を一括選択し、`--output-dir`は1件1ファイルへ保存する。\n"
            "前提: ローカルのセッション記録の読取権限を持つ。Antigravityを直接起動したセッションのDBは対象外。"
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
    "atk lane list": {
        "summary": "全sessionのレーン登録と前回の回収結果を一覧表示する",
        "description": "全sessionのレーン登録と前回の回収結果を一覧表示する（`atk lane delete --list`と同じ読み取り専用操作）。\n\n目的: 稼働中・残存中のレーン登録を安全に確認する。\n利用場面: レーンの割り当て状況や残存資源を確認するとき、上限が埋まった時に各割当の保持理由を確認するとき。\n対象と出力: 登録一覧をJSONで標準出力へ返す。削除は行わない。`--summary`を付けると割当ごとの状態と`atk lane delete`での扱い（保持理由など）を読み取りだけで1件1行のJSONで返す。\n前提: 指定のない出力では`--repo`で登録外候補も分類して返す。`--summary`と併せた`--repo`はその統合先の割当だけに限定する。\n復元・後始末: 読み取り専用のため不要。",
        "epilog": "実行例:\n\n  atk lane list\n  atk lane list --summary --repo /path/to/repo\n  atk lane list --repo /path/to/repo",
    },
    "atk lane": {
        "summary": "レーン資源の作成と回収を管理する",
        "description": "レーン資源の作成と回収を管理する。\n\n目的: 専用worktree・branchを、リポジトリ・統合先ごとの固定の枠（lane-01〜上限）と、その枠を使うWIの割当で登録し、使い終えた資源を持ち主のセッションに依らず回収する。\n利用場面: process-wiとprocess-loopのレーンを準備し、仕上がりを渡し、回収するとき、残存資源を再回収するとき。\n対象と出力: createは準備済み資源とrecord_path、表示番号display_lane、deleteはremoved・retainedとresult_pathをJSONで返す。登録は状態ディレクトリのlanes/<リポジトリと統合先の識別子>/へ置き、回収結果は専用資源の外のmanaged-tempへ保存する。delete --listはすべての登録を読み、削除しない。delete --lane <割当識別子>は指定した割当だけを同じ条件で回収する。\n前提: ローカル資源への書き込む操作（create・delete --suspend/--discard/--force）は、割当のWIを同一ホストの別のセッションが所有していれば拒否する（--wiの縮小で外す場合は稼働がないことを確認して--forceを付ける。別ホストが所有するWIは通常の--wi縮小で外せる）。submitは別ホストを含む他のセッションが所有するWIがあれば拒否し、縮小手順を案内する。操作するセッションは環境から解決し、--session-idで指定もできる。\n復元・後始末: 利用が終わった割当をdeleteで回収する。通常終了時はagents-exit-sessionが同じ条件で回収する。保持した対象は結果の理由を解消してdeleteを再実行する。",
        "epilog": "実行例:\n\n  atk lane create --repo <リポジトリの絶対パス> --base-branch develop --lane lane-01 --wi <WI>\n  atk lane delete",
    },
    "atk trial-worktree": {
        "summary": "試行用worktreeを所有者と処分条件の登録付きで作成・回収する",
        "description": "試行用worktreeを所有者と処分条件の登録付きで作成・回収する。\n\n目的: レビュー・検証・測定・評価のために一時的に作るworktreeと専用ブランチを、作成時に所有者と処分条件へ対応付け、使い終えたら回収する。\n利用場面: 対象worktreeを変えずに別のHEADで検証・測定するとき、レーン内の群に分けて実装するとき。レーン本体（atk lane create）、レーン外の隔離実装、ユーザーが任意に作るworktreeには使わない。\n対象と出力: createはmanaged-temp内に作成し、id・path・refをJSONで返す。finishは処分の可否を照合してGitで除去し、path・removed・reasonをJSONで返す。登録は状態rootの.sweep/trial-worktrees/へ置く。\n前提: 所有者は祖先の対話CLI本体（取得できなければ--owner-pid）。無視対象のファイルは試行の生成物として捨て、追跡ファイルの変更・未追跡ファイル・合成コミットは--discardを指定したときだけ捨てる。\n復元・後始末: 所有者の終了や中断で残った試行は、managed-tempの日次掃引とatk lane deleteが同じ判定で再試行する。取り込み済みで変更のない試行は所有者と消費者の終了後に回収する。残る変更は--holdでも終了確認から7日後にrefs/atk-trial-archive/<id>に控えて回収する。控えは30日間、git show refs/atk-trial-archive/<id>:<ファイル>で読める。Gitのロック、稼働中の利用、記録後の変更、別のworktreeやrefからの参照がある試行は保持する。",
        "epilog": "実行例:\n\n  atk trial-worktree create <managed-temp内の絶対パス> --repo <元のworktree> --base <完全OID>\n  atk trial-worktree finish <id> --expected-path <作成先の絶対パス>\n  atk trial-worktree finish <id> --discard --expected-path <作成先の絶対パス>",
    },
    "atk trial-worktree create": {
        "summary": "試行用worktreeを作成して所有者と処分条件を登録する",
        "description": "試行用worktreeを作成して所有者と処分条件を登録する。\n\n目的: Gitの共通ディレクトリ、作成先、初期OID、専用ref、所有者を、worktreeの作成前に登録する。\n利用場面: レビュー対象HEADや測定用の基点を、元のworktreeを変えずに取り出すとき。\n対象と出力: --branchを指定すると専用ローカルブランチrefs/heads/atk-trial/<id>を作り、省略するとdetachedで作る。--discardを指定すると、finishを経ずに残った場合も試行内の変更を捨てて回収してよいと登録する。id・path・refをJSONで返す。--commands-fileを指定すると、atk lane createと同じprepare手順を元のworktreeで実行し、{worktree}へ作成先を渡して、出力の保存先をprepareに加える。失敗すると試行を残して終了1を返す。準備を持つプロジェクトで実行しなかった時は、標準エラーで知らせる。\n前提: 作成先はmanaged-temp内の未存在のパスで、親ディレクトリが存在すること。別のworktreeや既存の試行と重ねない。\n復元・後始末: 使い終えたらfinishで回収する。作成の途中で中断した場合も、登録から作成した範囲だけを再試行で回収する。",
        "epilog": "実行例:\n\n  atk trial-worktree create <managed-temp内の絶対パス> --repo <元のworktree> --base <完全OID>\n  atk trial-worktree create <managed-temp内の絶対パス> --branch --hold\n  atk trial-worktree create <managed-temp内の絶対パス> --base <完全OID> --discard\n  atk trial-worktree create <managed-temp内の絶対パス> --commands-file <手順ファイルの絶対パス>",
    },
    "atk trial-worktree finish": {
        "summary": "試行用worktreeの使用を終え、処分条件を満たせば回収する",
        "description": "試行用worktreeの使用を終え、処分条件を満たせば回収する。\n\n目的: 所有者の使用終了を記録し、Gitの登録・refと稼働中の利用を照合してから、Gitでworktreeを除去し専用refを削除する。\n利用場面: 試行の消費工程（検証、結果の受領、採点など）がすべて終わったとき。\n対象と出力: 位置引数にcreateが返した32桁の16進IDまたは登録済みの作成先パスを受け取り、回収結果をJSONで返す。--discardで変更・未追跡ファイル・未取り込みのcommitのある試行を回収した時は、30日間の控えのref・期限・復元のコマンドをarchiveで返す（無視対象のファイルとサブモジュール内の変更は控えに含めない）。\n前提: --discardは試行の中の追跡ファイルの変更・未追跡ファイル・未取り込みの合成コミットが要らないときだけ指定する。--discardで記録した状態から後で変わった内容は保持する。--holdで作った試行は--consumedが必要。\n復元・後始末: 誤って回収した内容は、archiveのrestoreのコマンドで取り出す。未commitだった内容は控えのcommitの中身にあり、ステージ済みの内容が作業中と違えばその第2親にある。保持された試行は理由を解消して同じfinishを再実行するか、日次掃引の再試行に任せる。",
        "epilog": "実行例:\n\n  atk trial-worktree finish <id> --expected-path <作成先の絶対パス>\n  atk trial-worktree finish <作成先の絶対パス> --consumed --discard",
    },
    "atk worktree-stash": {
        "summary": "worktree固有refへ変更を退避する",
        "description": "worktree固有refへ変更を退避する。\n\n目的: 複数のworktreeが共有する`refs/stash`を直接操作せず、退避物をworktree固有のrefへ記録して安全に扱う。\n利用場面: 並行して別のworktreeが動く環境で、承認された退避が必要になったとき。\n対象と出力: 現在のworktreeの未コミット変更と未追跡ファイルを`refs/worktree/<ラベル>`へ記録し、またはそのrefを削除する。共有する`refs/stash`は変更しない。\n前提: カレントディレクトリがGitの作業ツリーであること。private-notesの作業ツリーでは実行しない。\n復元・後始末: 復元は`git stash apply --index refs/worktree/<ラベル>`で行い、不要になったrefは`atk worktree-stash drop`で削除する。",
        "epilog": "実行例:\n\n  atk worktree-stash save --label <ラベル>\n  git stash apply --index refs/worktree/<ラベル>\n  atk worktree-stash drop refs/worktree/<ラベル>\n\nprivate-notesリポジトリの作業ツリーは本コマンドの対象にしない。private-notesの未コミットのキュー操作は`atk wi commit`で確定する。",
    },
    "atk worktree-stash save": {
        "summary": "現在worktreeの変更をworktree固有refへ退避する",
        "description": "現在worktreeの変更をworktree固有refへ退避する。\n\n目的: 現在のworktreeの未コミット変更と未追跡ファイルを、worktree固有のref`refs/worktree/<ラベル>`へ記録し、作業ツリーから外す。共有する`refs/stash`は使わない。\n利用場面: 複数のworktreeが並行する環境で退避が必要なとき。通常の`git stash push`は全worktreeが共有する`refs/stash`を動かすため用いない。\n対象と出力: Git共通ディレクトリの固定ロックを取得し、退避をworktree固有refへ記録し終えてから、記録と同じ内容のファイルだけを作業ツリーから外す。退避の間に加わったファイルと編集は作業ツリーに残し、編集されたファイルを標準エラーへ示す。記録したref名を標準出力へ書く。退避の対象がない場合と同じ名前のrefが既にある場合は終了コード2を返す。\n前提: `--label`はrefとして有効な文字列で指定する。private-notesリポジトリの作業ツリーでは実行できない。\n復元・後始末: `git stash apply --index refs/worktree/<ラベル>`で復元し、不要になったら`atk worktree-stash drop refs/worktree/<ラベル>`で削除する。途中で失敗した場合は、外した変更を作業ツリーへ戻して退避を消す。戻せないファイルがあれば退避を残し、戻すコマンドを標準エラーへ書く。",
        "epilog": "実行例:\n\n  atk worktree-stash save --label=before-rebase",
    },
    "atk worktree-stash drop": {
        "summary": "指定した退避を削除する",
        "description": "指定した退避を削除する。\n\n目的: worktree固有refまたは共有stashの退避物を、固定ロック下で現在指しているOIDを解決してから削除する。\n利用場面: 復元済み、または不要と判断した退避物を取り除くとき。\n対象と出力: Git共通ディレクトリの固定ロックを取得し、指定した識別子が現在指すOIDを解決する。worktree固有refは解決したOIDを条件に削除し、その間に他の処理がrefを書き換えていた場合は削除せず失敗する。共有stashは`git stash drop`で削除する。削除した識別子を標準出力へ書く。識別子が存在しない場合は終了コード2を返す。\n前提: 識別子は`refs/worktree/<ラベル>`か`stash@{<番号>}`の形式で指定する。private-notesリポジトリの作業ツリーでは実行できない。\n復元・後始末: 削除した退避物は復元できない。復元が必要な内容は、削除の前に`git stash apply`で取り出す。",
        "epilog": "実行例:\n\n  atk worktree-stash drop refs/worktree/before-rebase",
    },
}

HELP["atk agents"]["description"] += (
    "\n操作の分担: 開始はstart、追送はsend-message、実行中turnの中断はkill、"
    "終了済みsessionの破棄はstop、終了した前任の子や孫の引き取りはtransfer-ownershipで行う。"
    "MCPサーバーagents_serverのツール（名前の`-`は`_`になる）でも、同じ引数で同じ操作を行える。"
    "次の操作はMCPのツールだけで行う。操作権限の要求・取消はpermissions、ユーザー画面への本文表示はsend_to_user、"
    "表示前の確認はsend_to_user_preflight、"
    "セッションの圧縮の予約はcompact_conversation、同一セッションへの変更反映予約はapply_runtime_changesを使う。"
    "これらはMCPにつながっているセッションそのものに作用するため、CLIから実行できない。"
    "waitで自分が起動した子と、引き継いだか引き取った子の待機・回収、notifyで委譲元への通知、"
    "listで一覧、showで詳細、logsで記録を表示する。"
)
HELP["atk worktree-stash save"]["description"] += (
    "\nGC保護: 作成した退避はworktreeとラベルごとの共有refでも保護する。"
    "2つのrefを記録できなければ、作業ツリーを変えずに失敗する。"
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

_ATTACHMENT_REFERENCE_HELP = (
    "\n添付: 本文に`attachment:<ファイル名>`と書くと、本文や質問のファイルと同じディレクトリにあるそのファイルを、一緒に添付として保存する。"
    "見つからなければ保存しない。コードブロックとリンクの中は参照として扱わず、バッククォートの中はファイルがある時だけ保存する。"
    "Markdownの画像の書き方では画面に表示されないため、保存しない。"
)
HELP["atk wi add"]["description"] += (
    _ATTACHMENT_REFERENCE_HELP + "添付を参照する原稿は1件ずつ投入する。--batchでは添付を保存しない。"
)
HELP["atk wi reply"]["description"] += _ATTACHMENT_REFERENCE_HELP + "そのUWIに保存済みの添付も参照できる。"

HELP["atk wi verify-merge"]["description"] += (
    "\n\n作業ブランチがpush CIの対象外の場合:\n"
    "同じOIDの手動CIもpush起点のCIと同じに判定する。CI実行がなく、取り込み先のpushでCIが動くと確認できたときは、公開工程でCI成功を確認するよう情報行で示す。\n"
    "取り込み先でCIが動くと確認できないときは、対象OIDで行った同等の検証の記録を`merge_local_verification`へ絶対パスで指定する。\n"
    "記録には`target_repo`、`commit`、実際の`argv`、`exit_code`、出力の絶対パス`output`、独立コンテキストレビュー返却の絶対パス`review`を含める。\n"
    "独立コンテキストレビューは実行した検査の同等性を確かめ、未解決0件の対象OIDの返却へ、行頭の空白を除いた次の行を入れる。\n"
    "  同等検証記録SHA-256: <記録ファイルのSHA-256>\n"
)
HELP["atk wi glatasks"] = {
    "summary": "GLATasksの対象リストの未完了タスク照会と状態更新を行う",
    "description": (
        "目的: 設定されたGLATasksの対象リストから未完了のタスク（activeとrunning）を取得し、取り込みの開始・完了時に状態を更新する。\n"
        "利用場面: process-loopの定期の仕事（6時間ごと）か手動の確認で、GLATasksのタスクを取り込み、方針をUWIで確かめるとき。"
    ),
    "epilog": "実行例:\n\n  atk wi glatasks check --json\n  atk wi glatasks update --list-id 1 --task-id 10 --status running",
}
HELP["atk wi glatasks check"] = {
    "summary": "設定されたGLATasksの対象リストから未完了のタスク（activeとrunning）を取得する",
    "description": (
        "目的: glatasks_urlとglatasks_list_nameで指定したリストからstatusがactive（未着手）とrunning（処理中）のタスクを取得する。\n"
        "対象と出力: 未設定または取得成功は終了コード0、未連携・トークン失効は終了コード2、その他の接続・設定エラーは終了コード1。"
        "非0で終了する実行は標準エラーへ失敗の理由を書く。"
    ),
    "epilog": "実行例:\n\n  atk wi glatasks check\n  atk wi glatasks check --json",
}
HELP["atk wi glatasks update"] = {
    "summary": "GLATasksのタスクの状態（running・completed・active等）を更新する",
    "description": (
        "目的: GLATasks上の指定タスクの状態を更新し、必要なら本文末尾へUWIファイル名などの1行を追記する。\n"
        "対象と出力: 状態変更が成立した実行は標準出力の1行目へ`成功: `で始まる行を書く。"
        "非0で終了する実行は標準エラーへ`失敗: `で始まる行を書く。"
    ),
    "epilog": (
        "実行例:\n\n"
        "  atk wi glatasks update --list-id 1 --task-id 10 --status running\n"
        "  atk wi glatasks update --list-id 1 --task-id 10 --status completed --append-note 'UWI: <ファイル名>'"
    ),
}
HELP["atk wi show"]["description"] += (
    "\n\n外部更新後の取得:\n"
    "1. ユーザーからキュー項目の外部更新（回答、投入、コメント、編集、状態遷移など）を知らされたら強制同期して取得する。\n"
    "  atk wi show <ファイル名> --pull\n"
    "   項目を特定するための一覧も`atk wi list --pull`で取得する。\n"
    "   同期しても項目がないか更新前のままなら、送信側の保存が終わっていない可能性がある。\n"
    "   次の確認時点を`agent-toolkit:delegate/references/wait.md`「他の主体の作業を待つ場合」で決める。\n"
    "   その時点で、特定済みなら`atk wi show <ファイル名> --pull`を、未特定なら同じ抽出条件の`atk wi list --pull`をやり直す。\n"
    "   同期の成功と更新内容の到達は分けて扱う。\n"
    "   通常の軽い参照、投入前の回答済みUWIとの整合確認、同期済みの候補の定期的な参照は、強制同期の対象から外す。\n"
    "   private-notesへの直接のGit操作は`agent-toolkit:manage-wi/SKILL.md`「対象リポジトリとprivate-notesの区別」に従う。\n"
    "2. 投入済みのWIへ着手する前にも、`agent-toolkit:draft-wi/SKILL.md`「保存前の確認」に従い、回答済みUWIとの整合を確かめる。\n"
    "3. 投入済みの項目は、目的、変更内容、原因分析、固有の補足条件から完成状態を導き、旧形式の節も読んで対象を確定する。\n"
    "   任意の節や引用位置の記録を省いた本文も、書かれた内容から着手できる。\n"
    "4. キューの原文の変化への追加の対策（原文のスナップショット、ハッシュや差分の比較、変化時の処理の遮断やUWI化）は設けず、既存の取得機能を使う。\n"
    "   検収のために取得時の本文を一時的に保存することは、この対策と別に扱い、使ってよい。\n"
)

HELP["atk config list"] = HELP["atk config show"]
HELP["atk config set"]["description"] += (
    "\n`--account codex:<識別子>|current`は、`codex_auto_reset`を、"
    "共有設定の`account_settings`の表のアカウントの行へ書く。`current`はそのキーのengineで直近に観測したアカウントを指す。"
    "`--account`と`--clear`でその行のキーを消し、既定値へ戻す（`--account`を付けない`--clear`は端末の保存値を消す）。行のないアカウントと識別できないアカウントは既定値を使う。"
    "このキーは端末の値として保存せず、atk serveの設定画面でも変更できる。"
    "環境変数と一時指定は行より優先する。`account_settings`を直接書き換える操作もユーザーの指示があるときだけ行う。"
)
HELP["atk config get"]["description"] += (
    "\n`--account codex:<識別子>|current`を付けると、アカウントごとの値を持てるキーについて、そのアカウントの実効値を返す。"
    "付けない場合、アカウントごとの値を持つキーはこのホストで直近に観測したアカウントの実効値を返す。"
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

_STATE_CHANGE_RESULT_LINE = f"状態変更が成立した実行は標準出力の1行目へ`{_outcome.SUCCESS_PREFIX}`で始まる行を書く。"
_VALUE_OUTPUT_RESULT_LINE = "成功結果は標準出力の値と構造化データで返す。"
_FAILURE_RESULT_LINE = f"非0で終了する実行は標準エラーへ`{_outcome.FAILURE_PREFIX}`で始まる行を書く。"
_READ_ONLY_RESULT_LINE = f"成功行は書かない。{_FAILURE_RESULT_LINE}"
_ARGUMENT_ERROR = "引数を解釈できないときは終了2で、標準エラーに使い方と`error:`の行を書く。"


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
        return f"{description}\n\n{result_line}"
    return f"{head}{result_line}{separator}{tail}"


def with_read_only_result(description: str, *, non_failure: str | None = None) -> str:
    result_line = (
        f"成功行は書かない。{non_failure}は失敗ではない。失敗時は標準エラーへ`失敗: `で始まる行を書く。"
        if non_failure is not None
        else _READ_ONLY_RESULT_LINE
    )
    return _with_result_line(description, result_line)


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
):
    _nonzero = _outcome.NONZERO_RESULT_HELP.get(_command)
    _result_line += _nonzero + _ARGUMENT_ERROR if _nonzero else _FAILURE_RESULT_LINE
    HELP[_command]["description"] = _with_result_line(HELP[_command]["description"], _result_line)

for _command in _outcome.READ_ONLY_COMMANDS - {"atk agents wait"}:
    HELP[_command]["description"] = with_read_only_result(HELP[_command]["description"])


MAIN_OPTIONS: dict[str, tuple[str, ...]] = {
    "atk agents start": ("--role", "--param", "--step", "--lane", "-C", "--prompt-file", "--handoff-from"),
    "atk agents send-message": ("--instruction", "--param", "--prompt-file"),
    "atk wi add": ("--body-file", "--question-file", "--type", "--source", "--target-repo", "--depends-on", "--dry-run"),
    "atk wi list": ("--state", "--target-repo", "--type", "--summary-only", "--selection-candidates"),
    "atk wi show": ("--section", "--summary-only", "--history", "--all"),
    "atk wi grep": ("--fixed-strings", "--state", "--target-repo", "--summary-only", "--files-with-matches"),
    "atk wi edit": ("--append", "--body-file", "--detail", "--dry-run"),
    "atk wi adopt": ("--note", "--note-file", "--commit"),
    "atk wi reject": ("--note", "--note-file"),
    "atk wi return-to-inbox": ("--cooldown-until", "--cooldown-reason", "--recheck"),
}
_FORM_WIDTH = 150


def _argument_text(action: argparse.Action) -> str:
    choices = [str(value) for value in action.choices or ()]
    name = action.metavar or ("|".join(choices) if 0 < len(choices) <= 4 else action.dest.upper())
    name = name if isinstance(name, str) else " ".join(name)
    if not action.option_strings:
        return f"[{name}...]" if action.nargs == "*" else f"[{name}]" if action.nargs == "?" else f"<{name}>"
    option = next((value for value in action.option_strings if value.startswith("--")), action.option_strings[0])
    return option if action.nargs == 0 else f"{option} {name}"


def argument_form(parser: argparse.ArgumentParser) -> str:
    shown = [
        action
        for action in parser._actions
        if action.help != argparse.SUPPRESS and action.dest != "help" and not isinstance(action, argparse._SubParsersAction)
    ]
    grouped = [
        [action for action in group._group_actions if action in shown]
        for group in parser._mutually_exclusive_groups
        if group.required
    ]
    parts = [_argument_text(action) for action in shown if not action.option_strings]
    parts += ["(" + " | ".join(map(_argument_text, group)) + ")" for group in grouped if group]
    parts += [_argument_text(action) for action in shown if action.option_strings and action.required]
    exclusive = [action for group in grouped for action in group]
    optional = [action for action in shown if action.option_strings and not action.required and action not in exclusive]
    main = MAIN_OPTIONS.get(parser.prog, ())
    optional.sort(key=lambda action: next((main.index(name) for name in action.option_strings if name in main), len(main)))
    form = " ".join(parts)
    for action in optional:
        part = f"[{_argument_text(action)}]"
        if len(form) + len(part) > _FORM_WIDTH:
            return f"{form} …"
        form = f"{form} {part}".strip()
    return form


class JapaneseHelpFormatter(argparse.HelpFormatter):
    @typing.override
    def _format_action(self, action: argparse.Action) -> str:
        text = super()._format_action(action)
        parser = getattr(action, "listed_parser", None)
        form = argument_form(parser) if parser is not None else ""
        return f"{text}{' ' * (self._current_indent + 2)}{form}\n" if form else text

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
    """受理しない引数を拒否する時に、そのサブコマンドが受理する形式を示す。

    argparseの標準ではサブパーサーが解釈できない引数をトップレベルの`parse_args`が報告し、
    トップレベルのusageだけが出て、拒否したサブコマンドが受理するオプションが出力に入らない。
    pyfltr: allow-comment(判断の理由)
    """

    @typing.override
    def _check_value(self, action: argparse.Action, value: Any) -> None:
        if action.dest == "agents_subcommand" and value in _MCP_ONLY_AGENTS_OPERATIONS:
            raise argparse.ArgumentError(
                action,
                f"{value}はMCP専用操作です。次の操作: MCPサーバーagents_serverの{value}の公開説明で引数を確認し、そのツールを呼び出す。"
                f"Codexではfunctions.execの中でtools.mcp__agents_server__{value}(...)を呼ぶ。"
                "名前と引数は同じexec内のALL_TOOLSで確かめる",
            )
        if action.dest == "wi_subcommand" and value == "append":
            raise argparse.ArgumentError(
                action, "追記はeditで行います。次の操作: `atk wi edit <WI> --append --body-file <追記の原稿>`を実行する"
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
        options = sorted(
            option
            for option, action in self._option_string_actions.items()
            if option.startswith("--") and option != "--help" and action.help != argparse.SUPPRESS
        )
        accepted = "・".join(options) if options else "なし"
        return f"{self.prog}が受理するオプションは{accepted}"


def _configure_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser._positionals.title = "位置引数"
    parser._optionals.title = "オプション"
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
    subparsers._choices_actions[-1].__dict__["listed_parser"] = parser
    parser.set_defaults(_help_parser=None)
    return parser
