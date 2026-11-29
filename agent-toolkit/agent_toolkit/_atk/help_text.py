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
from agent_toolkit._common import skill_modes
from agent_toolkit._plan import locations as _plan_locations

ROOT_DESCRIPTION = "WIキュー、計画、レビュー記録、一時領域と委譲セッションを操作する。\n\n目的: agent-toolkitのWIキュー、計画ファイル、レビュー指摘管理表、managed-tempと委譲支援を1つのコマンドから操作する。\n利用場面: ユーザーとエージェントが、AWIの投入から計画、実装、保存までの一連の作業を進めるとき。\n対象と出力: サブコマンドを指定しない場合はコマンド一覧を標準出力へ書き、何も変更しない。実際の読み書きは各サブコマンドが行う。`AI_AGENT`・`CODEX_CI`・`CLAUDECODE`・`CURSOR_AGENT`のいずれかが設定されたエージェント環境では、標準出力と標準エラーを分けて保持する。標準出力と標準エラーの合計がUTF-8で49152バイトを超える場合は、大きい方のストリームを（残りも単独で49152バイトを超えればそれも）生成側が新規managed-tempへ保存し、標準出力には`保存先: <絶対パス>`・`行数: <N>`、標準エラーには`標準エラー保存先: <絶対パス>`・`標準エラー行数: <N>`を返す。49152バイトを超える量を保存した場合は、続けて推定トークン数と範囲を選んで読む注意を`注意: `で始まる1行で返す。結果をファイルとして受け取る呼び出し（FILENAMEを2件以上指定するか`--all`を指定した`atk wi show`、`atk run-script session-review-evidence`の`--user-events`、`atk review-audit pending`）は短い標準出力も保存する。保存後は、`--user-events`が`kind`が`user`の行ごとに`発話: record=<record> line=<line> <本文の冒頭>`を続けて書く。`session-review-evidence`の`--grep`・`--tool-calls`は長い結果を保存した場合だけ、記録位置・kind・存在するrole/tool・改行を空白にした本文の先頭160文字を1件1行で続けて書く（短縮時は`…`、該当なしは`一致: 0件`）。一致が20件を超える場合は、全件数・kindとrole/tool別の件数・記録別の件数に続けて保存順の先頭20件だけを書き、残り件数と保存先から読む方法を示す。`--summary-only`と`--fixed-string`はこの一覧の対象外とする。これらを除き、合計が49152バイト以下の出力は直接表示する。`--help`の表示と、`atk info`のように結果を表示して終わるサブコマンドも同じ量で判定する。引数の誤りは標準エラーへ直接書き、終了コード2で終わる。`atk serve`、`atk wi process-loop`の常駐、`atk agents logs --follow`は対象外とし、自身で49152バイト以内の要約を書く`atk agents wait`は標準出力を保存せず、合計が超える場合は標準エラーだけを保存する。エージェント環境でない場合は出力を変えない。保存先は最終更新から7日で自動削除される。\n前提: private-notesを扱うサブコマンドは`atk config get private_notes`が返すリポジトリを使う。\n復元・後始末: 本コマンド自身は状態を残さない。各サブコマンドの後始末はそのコマンドの`--help`に示す。"
ROOT_EPILOG = "各コマンドの詳細は`atk <コマンド> --help`で表示する。階層コマンドではさらに`atk <コマンド> <サブコマンド> --help`を使う。\n\n実行例:\n\n  atk wi list\n  atk config show"
ROOT_EPILOG += "\n\n保存したファイルは、ハーネスの読取（Read）か`sed -n '<開始行>,<終了行>p' -- <絶対パス>`で、示した行数を範囲に分けて読む。"
ROOT_EPILOG += "\n全文を保存したatk wi showは、ユーザー専用の記入欄（ユーザーコメント・回答）がある項目と保存先での開始行を全件示し、記入欄が無い項目は件数を示す。"

CI_REVIEW_TABLE_NAME_FORMAT = "ci-<修正系列の開始時のHEADの7文字以上の一意な短縮OID>.exec-review.tsv"
WI_REVIEW_TABLE_NAME_FORMAT = "wi-<処理開始時点の短縮OID>-<先頭WIのstem>.exec-review.tsv"
"""CI対応レビュー指摘管理表の名前の書式。保存済みの表は`ci/`を前置する。

ヘルプと、表の名前が書式に合わないときのエラー文と次の操作は、表の名前の書式をこの定義から組み立てて案内する。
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
    "atk config usage": {
        "summary": "利用枠・回復時刻とreset在庫を確認する",
        "description": "利用枠・回復時刻とreset在庫を確認する。\n\n目的: 残量、回復時刻、最終観測、reset在庫と消費の案内を表示する。\n利用場面: 利用上限の回復やreset在庫を確認するとき。\n対象と出力: ローカルの観測を表示する。--refreshで観測を更新する。--set-claude-reset-inventory JSONでClaudeの手動登録在庫を置き換える。resetの消費や許可の変更は行わない。\n前提: 更新するengineへのログインが必要。\n復元・後始末: 観測と在庫は状態ディレクトリへ保持する。在庫を空にするには--set-claude-reset-inventoryに[]を渡す。",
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
    "atk lane integrate": {
        "summary": "レビュー済みレーンを統合し最終化する",
        "epilog": (
            "実行例:\n\n  atk lane integrate --record <所有登録の絶対パス> --reviewed-head <40桁のSHA> "
            "--target-worktree <リポジトリの絶対パス> --target-branch <統合先ブランチ> --manifest <統合入力の絶対パス> "
            "--session-id <担当セッションID> --writer-session <合意済み書込担当のセッションID> "
            "--writer-session <別の合意済み書込担当のセッションID>\n\n"
            "実値の取得:\n\n  atk agents list\n\n対象のHEADは受理した実行レビューのレビューHEADを使う。"
        ),
        "description": "レビュー済みレーンを統合し最終化する。\n\n目的: レーンのGit統合と計画保存・WI終了・選定更新を再開可能に実行する。\n利用場面: レーンのレビューと検証が完了したとき。\n対象と出力: --record ABS --reviewed-head OID --target-worktree ABS --target-branch BRANCH --manifest ABS --session-id IDを指定する。manifestのplans/wisは最終化argv、verificationはmerge後の検証argv、handoffは計画なしの引き継ぎ記録。verification_recordsは同条件の保存済み成功記録、verification_timeoutは正の有限秒数で未指定はCLI側の上限なし。lane_started_atから確定した{{integrated_head_short}}・{{completed_at}}・{{lane_seconds}}と{{expand-file:ABS}}を最終化時に展開し、再開では保存値を使う。工程・HEAD・実行記録JSONを返す。\n前提: 所有登録、cleanなGit状態、レビュー対象HEADとの一致。合意済み書込担当は--writer-sessionへ反復指定する。\n復元・後始末: 分岐時はレーンで最新統合先を通常mergeし、元OIDを保つ。検証後に短い排他で統合先をffする。統合先の前進はtarget_advancedと終了1を返し、現在HEADと--restart-reviewで追加mergeする。競合は成果を保持して解消・commit・レビュー後、現在HEADと--restart-reviewで再開する。検証失敗でも統合先は更新しない。adoptのWI行はcommit_recordを指定し、plan-commitsの現在の出力を--commitへ渡す。Git統合直前に対応集合と祖先到達性を検査する。Git統合後は同じ入力で未完了の最終化だけを再開し、そのargvのみの補完には--amend-finalizationを使う。通常統合では履歴書換え対応表を生成しない。",
    },
    "atk info": {
        "summary": "実行環境とpluginの位置・バージョンを表示する",
        "description": "実行環境とpluginの位置・バージョンを表示する。\n\n目的: atkが参照する実行環境を診断する。\n利用場面: 起動したディレクトリ、pluginのバージョンまたは設定の所在を確かめるとき。\n対象と出力: 現在ディレクトリ、実行ファイル、plugin rootとバージョン、設定ファイルと状態ディレクトリの所在を標準出力へ書く。\n前提: なし。\n復元・後始末: 読み取りだけを行うため不要。",
        "epilog": "実行例:\n\n  atk info",
    },
    "atk commit": {
        "summary": "子エージェントでGitコミットを作成する",
        "description": "子エージェントでGitコミットを作成する。\n\n目的: 作業ツリーの差分を子エージェントに確認させてGitコミットまで行う。\n利用場面: 変更に対応するコミットメッセージの作成とコミットを任せるとき。\n対象と出力: 現在のGitリポジトリのstage・未stage・未追跡ファイルを調べ、選んだengineの子エージェントへ指示を渡す。dry-runではコミットしない。\n前提: 通常実行では変更があること。model-typeは工程名またはengine:model[/effort]の候補列を受け取る。省略時はchores。\n復元・後始末: 作成したコミットはGit履歴で確認し、必要ならGitの通常手段で取り消す。",
        "epilog": "実行例:\n\n  atk commit\n  atk commit --model-type claude:sonnet/high",
    },
    "atk setup-project": {
        "summary": "プロジェクトの指示ファイルを移行し共有スキルをリンクする",
        "description": "プロジェクトの指示ファイルを移行し共有スキルをリンクする。\n\n目的: Claude CodeとCodexが同じプロジェクト規範とスキルを読めるようにする。\n利用場面: プロジェクトの指示ファイルをAGENTS.mdへ統一するとき。\n対象と出力: 現在ディレクトリの指示を移行し、共有スキルのリンクを作成する。cleanでは配置済みリンクと、以前に複製した規範（`.claude/rules/agent-toolkit/`・`.claude/rules/agent-basics/`）を削除する。\n前提: 予期しない指示ファイルとリンク先は変更せず失敗する。\n復元・後始末: cleanで共有リンクと複製済み規範を削除できる。移行した指示ファイルはGit履歴から復元できる。",
        "epilog": "実行例:\n\n  atk setup-project\n  atk setup-project --clean",
    },
    "atk run-script": {
        "summary": "登録済みplugin内Pythonスクリプトを実行する",
        "description": "登録済みplugin内Pythonスクリプトを実行する。\n\n目的: agent向け補助スクリプトを現在のagent-toolkit環境で実行する。\n利用場面: skillまたは規範が登録名で補助処理を起動するとき。\n対象と出力: 閉じた登録表のscriptだけを実行し、scriptの終了コードをそのまま返す。エージェント環境では、標準出力と標準エラーのそれぞれが`atk --help`の示す長さを超える場合に全量を保存し、標準出力は`保存先:`・`行数:`、標準エラーは`標準エラー保存先:`・`標準エラー行数:`だけを書く。`session-review-evidence`の`--user-events`は逐語引用の出所ファイルとして渡すため、短い標準出力も保存し、続けて`kind`が`user`の行ごとに`発話: record=<record> line=<line> <本文の冒頭（改行を空白へ置き換えた先頭60文字。切り詰めた場合は末尾に`…`）>`を保存ファイルと同じ順で1行ずつ書く（該当が無ければ`発話: 0件`）。`--grep`・`--tool-calls`は長い標準出力を保存した場合だけ、`一致: record=<record> line=<line> kind=<kind> [role=<role>] [tool=<tool>] <本文の冒頭>`を保存順で書く。一致が20件を超える場合は、`一致: 全<N>件`、`内訳:`（kindとrole/tool別の件数）、`記録別:`（件数の多い記録から10記録）の行に続けて先頭20件だけを書き、最後に残り件数と保存先から読む方法を示す。冒頭は改行を空白へ置き換えた先頭160文字で、短縮時は末尾に`…`を付け、該当なしは`一致: 0件`を返す。`--summary-only`と`--fixed-string`は一覧を追加しない。エージェント環境でない場合は両出力をそのまま表示する。\n前提: SCRIPTは公開済みの登録名であること。scriptへ渡す引数は`--`の後へ置く。\n復元・後始末: 対象scriptが定める契約に従う。run-script自身は状態を残さない。",
        "epilog": "実行例:\n\n  atk run-script plan-check -- <作業計画の絶対パス>",
    },
    "atk run-skill": {
        "summary": "定期実行から任意のスキルを自律モードで1回実行する",
        "description": "定期実行から任意のスキルを自律モードで1回実行する。\n\n目的: cron、systemd timer、Windowsのタスクスケジューラーなど端末を持たない定期実行から、指定した対象リポジトリで指定したスキルを自律モードの最上位セッションとして1回実行する。\n利用場面: ログの点検など、ユーザーが定期的に任せたいスキルをcronの1行から起動するとき。\n対象と出力: `orchestrate_model`の候補列から可用な候補を選び（Claudeは利用可能な統括接続への切替を先に試し、代替がない場合の利用上限の待機はengine別設定に従う）、Claudeは`claude -p`、Codexは`codex exec`で対象リポジトリの作業ツリーのrootから起動する。--work-dirで実行cwdを指定した場合は--target-repoに報告先repo URLも受理する。review-session batch（--args batch agent-toolkit:review-session）はアカウント共通排他・非活動対象の固定・対象別準備・報告同期後の範囲確定を行い、対象0件ではモデルを起動しない。報告先は対象最多のrepo、全対象不明なら実行pluginの配布元とする。セッションは結果を報告用UWIへ保存し、判断が要る対応は事前承認型UWIへ回す。これらのUWIは`source`が`run-skill`、`scope`がスキル名とモードの組（通常起動はスキル名）となり、回答すると同じ対象リポジトリと同じスキルの次回の実行が取り込む。実行ごとに`atk config get state_dir`が示す状態ディレクトリの`run-skill/`へログを1件作成し、採用した候補、Claudeのセッション識別子、セッションの標準出力と標準エラーおよび終了状態を保存する。標準エラーが端末の場合はログ作成直後に絶対パス、取得直後に子の識別子、実行中にassistantの発言とtool呼出の要約を標準エラーへ表示し、同じログに保存する。標準出力だけのリダイレクトでも表示し、端末の無い起動では追加表示しない。思考と生JSON全体は端末に表示しない。正常終了では標準出力へログの絶対パスを含む成功行を1行書き、それ以外は標準エラーへ失敗行と次の操作を書く。\n再開: `atk run-skill --resume <RUN_ID>`で、ログの「実行識別子」を指定する。元の会話・実行ID・報告先・batchの準備範囲・残時間を引き継ぎ、同じログへ追記する。再開時はスキル・対象・cwd・引数・timeoutを変更しない。完了済み実行は再起動しない。\n終了コード: 0は正常終了。1は同じ対象リポジトリと同じスキル・モードの実行が進行中のため起動しなかった場合とセッションを起動できなかった場合。124は`--timeout`を超えたためセッションと子孫を終了させた場合。それ以外の値はセッションの異常終了の終了コード（シグナルによる終了は128＋シグナル番号）と、全候補の可用性判定の失敗で最後の候補が返した終了コード。2は引数と、`orchestrate_model`の設定の書式の誤り。\n前提: 定期実行の環境変数`PATH`に`atk`・`claude`・`codex`の実行ファイルの場所を含めること。\n復元・後始末: 未完了の実行入力とログは保持する。完了済みの再開記録とログは、最終更新から30日経過後の実行開始時に回収する。ロックは実行の終了時に解放する。",
        "epilog": "実行例:\n\n  atk run-skill --target-repo <リポジトリの絶対パス> my-skill\n  atk run-skill --args '対象: web' --timeout 7200 "
        + skill_modes.PROCESS_WI
        + "\n\ncronへ登録する例（標準出力を破棄し、失敗行だけをcronのメール通知へ渡す）:\n\n  PATH=<atkが見つかるPATH>\n  0 3 */3 * * atk run-skill --target-repo <リポジトリの絶対パス> my-skill >/dev/null",
    },
    "atk wi": {
        "summary": "AWIとUWIのキューを操作する",
        "description": "AWIとUWIのキューを操作する。\n\n目的: 対象リポジトリごとのAWIとUWIを、投入、参照、状態遷移、編集、`atk wi process-loop`の各サブコマンドで扱う。\n利用場面: ユーザーが改善要求を投入するとき。エージェントが未処理のキュー項目を確認して処理するとき。\n対象と出力: private-notesのキューのファイルを読み書きする。`atk wi commit`はprivate-notesの作業ツリー全体の未コミット変更を確定する。サブコマンドを指定しない場合はサブコマンド一覧を標準出力へ書き、何も変更しない。\n前提: `atk config get private_notes`が返すリポジトリが存在すること。対象リポジトリはカレントディレクトリのGit remoteから決まる。\n復元・後始末: ファイルを変更するサブコマンドは変更をcommitする。未コミットの変更が残る場合は`atk wi commit`で確定する。",
        "epilog": '実行例:\n\n  atk wi list --type=uwi --answered=no --summary-only\n  atk wi show <WIのファイル名>\n\n合成の出力例（現在の値ではない）:\n\n  {"filename":"<WIのファイル名>","summary":"# 承認するか？"}\n\n実値の取得:\n\n  atk wi list --type=uwi --answered=no --summary-only',
    },
    "atk wi add": {
        "summary": "エントリをinboxへ投入する",
        "description": "エントリをinboxへ投入する。\n\n目的: AWIまたはUWIをinboxへ1件以上投入する。\n利用場面: 改善要求、不具合、確認事項を後続のセッションへ引き継ぐとき。投入と同じ入力を副作用なしで検証するとき。\n対象と出力: private-notesリポジトリのinboxへファイルを追加してcommitとpushを行う。書き込み前に確定した本文と保存結果から読み直した本文が一致するかを確かめ、不一致では非0で終了して差異の特定に必要な内容を標準エラーへ書く。`--dry-run`では検証だけを行い、private-notes、remoteおよび対象リポジトリのいずれも変更せず、検証済み原稿のH1から最初のフェンス外H2直前までを原文の改行・空白・末尾空行のまま標準出力とmanaged-tempへ出力し、入力パス・冒頭保存先・文字数を返す。frontmatterと管理用見出しは含めない。複数原稿は全件検証後に入力ごとに返し、検証・抽出保存の失敗は非0で終了する。AWIでは、本文の`## 反映内容と反映先`と`## 完成条件`にある行のうち、判断を処理工程へ回す言い回しに一致する行を、保存と`--dry-run`のどちらでも`情報:`の行で先送りの候補として行番号つきで標準出力へ示す。候補は投入前レビューが判定する材料であり、成否と終了コードを変えない。\n原稿ごとの依存: frontmatterの`key: prevention`を別の原稿の`needs: [prevention]`と本文の`{{key:prevention}}`から参照する。`needs`には保存済みWIのファイル名も指定できる。`--depends-on`は全原稿に共通。dry-runはキーが解決される予定を示す。\n再投入: 原稿の`proposal_id`、または解決できた作業契約の一時領域名とキーの組（`<領域名>/<キー>`）で既存の原稿を識別する。同じ識別子で内容が変わった場合は保存せずに拒否する。識別子がないAWIも、作業契約を解決できる場合は、同じ作業契約で保存される内容（起草の基点のOIDを除く）が一致する時は再登録しない。dry-runでも再登録を省く原稿を警告で示す。\n前提: 本文を`--body-file`または$EDITORで与える。対象リポジトリは省略時にカレントworktreeから解決する。\n復元・後始末: 投入した項目は`atk wi rm`で削除でき、削除後もprivate-notesのGit履歴から復元できる。`--dry-run`の抽出ファイルは作成主体が検収・受渡しを終えてから回収し、残したファイルはmanaged-tempの7日保持後の自動削除に従う。",
        "epilog": "実行例:\n\n  atk wi add --body-file=<WI原稿の絶対パス>",
    },
    **ATTACHMENT_HELP,
    "atk wi verify-merge": {
        "summary": "マージ用WIの完全OIDとCIを確認する",
        "description": (
            "取得済みの先端で必要な検証が通ったか確認する。\n\n"
            "目的: 検証したコミットと取り込むコミットを一致させる。\n"
            "利用場面: マージ用WIの取り込み直前。\n"
            "対象と出力: WIの完全OIDと指定した先端を比べ、必要なCIかCI非対象時の同等検証を確認する。\n"
            "前提: 対象ブランチの先端を取得し、WIに同じ完全OIDを記録していること。\n"
            "復元・後始末: WIとGitは変更しない。取り込み先の既知のCI失敗なら、処理中は`atk wi hold --state=processing <ファイル名>`で保留し、holdへの移行を確認する。修正後のベースブランチを作業ブランチへmergeしてpushし、新しいOIDのCI成功後に`atk wi edit`で`merge_commit`を更新してから保留を解く。"
        ),
        "epilog": "実行例:\n\n  atk wi verify-merge <WIのファイル名> --head <40桁のSHA>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only\n\n先端のOIDは取り込むブランチを取得してから `git rev-parse <取り込むブランチ>` で確認する。",
    },
    "atk wi wait": {
        "summary": "UWIへの回答または処理可能な新着AWIを待つ",
        "description": "UWIへの回答または処理可能な新着AWIを待つ。\n\n目的: 指定したUWIへの回答、または開始時集合に無い対象リポジトリの処理可能なAWIを検知する。\n利用場面: エージェントが回答や新規の処理対象を待つとき。\n対象と出力: 両条件を指定した場合はいずれかの成立で終了する。検知時はtypeとfilenameを含むJSONを標準出力へ書いて0で終了する。時間切れは3、入力エラーは2、内部失敗は1。\n前提: Gitで管理したprivate-notesを使う。--new-sinceには開始時集合のJSONを指定する。\n復元・後始末: 待機自体は項目を編集しない。別ホストの変更は待機中の同期で取り込む。",
        "epilog": "実行例:\n\n  atk wi wait --uwi <WIのファイル名> --timeout 90\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi list": {
        "summary": "エントリを1件1行で一覧表示する",
        "description": "エントリを1件1行で一覧表示する。\n\n目的: 対象リポジトリと状態で限定したキュー項目を、ファイル名、target_repo、状態ラベル、本文冒頭の要約とともに列挙する。\n利用場面: 未処理の項目を把握するとき。処理対象の件数を確認するとき。ユーザーコメント付きのAWIを集めるとき（`--user-comment yes`）。\n対象と出力: private-notesを読み取り、標準出力へ1件1行で書く。エージェント環境では1行1レコードのJSON Lines、それ以外では形式の省略時にテキストで表示する。エージェント環境の長い出力は生成側が全量を保存して保存先と行数を返す。ファイルは変更しない。\n前提: 指定が無ければremoteと同期する。同期を避ける場合は`--skip-pull`、必ず同期する場合は`--pull`を指定する。\n復元・後始末: 読み取りだけを行うため不要。",
        "epilog": "現在の重複確認にはactiveを、過去の存在確認にはallを指定し、本文を比べて一致を確かめる。\n\n実行例:\n\n  atk wi list --state=active\n  atk wi list --state=all",
    },
    "atk wi show": {
        "summary": "指定エントリまたは全件の本文を表示する",
        "description": "指定エントリまたは全件の本文を表示する。\n\n目的: ファイル名で指定した項目、または対象範囲の全件の本文をfrontmatterとともに表示する。\n利用場面: 処理を始める前に要求の原文を確認するとき。複数件を1回の実行で取得するとき。\n対象と出力: private-notesを読み取り、標準出力へtarget_repoごとに区切って書く。各項目の見出し行は`### <ファイル名> [<状態>]`とし、`<状態>`へfrontmatterのstateを書く。通常配置はYYYY/MMで、旧配置の読取互換も同じ状態値へ正規化する。UWIでは状態に続けて`/answered`または`/unanswered`を書く。`--summary-only`ではtarget_repoとファイル名・状態の見出しを同じ形式で書き、その次の行へAWIはH1表題、UWIは質問本文の先頭行を省略せずに書き、frontmatterと他の本文を省く。エージェント環境では、FILENAMEを2件以上指定した場合と`--all`を指定した場合は量によらず標準出力を保存して`保存先:`・`行数:`を返す。FILENAMEが1件の場合と`--summary-only`の場合は`atk --help`が示す長さ以下なら直接表示し、超える場合は同じく保存する。長い標準エラーは`標準エラー保存先:`・`標準エラー行数:`で返す。ファイルは変更しない。\n前提: FILENAMEを1件以上指定するか`--all`を指定する。FILENAME指定時は共通WI配置の年月ディレクトリと旧配置を探索し、`--target-repo`を省略した場合は対象リポジトリで限定しない。\n復元・後始末: 読み取りだけを行うため不要。",
        "epilog": "実行例:\n\n  atk wi show <WIのファイル名> --skip-pull\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi grep": {
        "summary": "本文を正規表現か固定文字列で検索して該当行または一致した項目を列挙する",
        "description": "本文を正規表現か固定文字列で検索して該当行または一致した項目を列挙する。\n\n目的: 対象範囲のキュー項目の本文全体をPythonの正規表現か固定文字列で検索し、該当行、または一致した項目の件数・ファイル名・要約を列挙する。\n利用場面: 同じ主題の既存項目を探すとき。特定の識別子を含む項目を洗い出すとき。キュー全体から候補を探すときは`--summary-only`で候補と表題を先に得て、本文は`atk wi show`で読む。\n対象と出力: private-notesを読み取り、標準出力へ書く。出力形式を指定しない場合は該当行ごとの`<ファイル名>:<行番号>:<該当行>`の形式である。`-c`・`--count`は一致した項目ごとに`<ファイル名>:<一致行数>`を書き、値は項目ごとの一致行数で`atk wi list --count`の総件数（整数1つ）とは異なる。`-l`・`--files-with-matches`は一致した項目のファイル名だけを書く。`--summary-only`は一致した項目ごとに`atk wi list --summary-only`と同じ`filename`・`summary`へ一致行数の`match_count`と状態の`state`を加えた1件1行のJSON Linesを書く。3つの形式は併用できない。エージェント環境の長い出力は生成側が全量を保存して保存先と行数を返す。該当が0件のときは標準エラーへ`該当0件: `で始まる行を書き、終了コード1を返す。ファイルは変更しない。\n前提: PATTERNは、省略時と`-E`ではPythonのreモジュールが解釈できる正規表現として、`-F`・`--fixed-strings`では固定文字列として解釈する。-Eと-Fは併用できない。識別子、パス、本文の一部などの語を探すときは`-F`を付け、記号を正規表現として使うときだけ`-F`を付けない。\n復元・後始末: 読み取りだけを行うため不要。",
        "epilog": '現在の重複確認にはactiveを、過去の存在確認にはallを指定し、`--summary-only`で得た候補の本文を`atk wi show`で比べて一致を確かめる。\n\n実行例:\n\n  atk wi grep --summary-only -F "worktree-stash" --state=active\n  atk wi grep --summary-only -F "worktree-stash" --state=all\n  atk wi grep -F "text[1] 文字" --state=all\n  atk wi grep "worktree-stash|stash-pop" --state=active',
    },
    "atk wi start-processing": {
        "summary": "AWIまたはUWIをprocessingへ移して処理中にする",
        "description": "AWIまたはUWIをprocessingへ移して処理中にする。\n\n目的: inboxのAWIまたはUWIをprocessingへ移し、処理中であることをキュー上へ表す。\n利用場面: 選定した対象の処理を開始するとき。UWIの回答が是正または元項目での作業を求め、その回答を反映する作業を始めるとき。複数件を1回の実行で指定する。\n対象と出力: private-notesのinboxからprocessingへファイルを移動し、commitとpushを行う。`--all`ではholdの項目も候補にする。エージェント環境では、成功した各項目に正式なユーザーコメント欄または回答欄があれば、欄の種類・保存本文上の1始まりの開始行・`atk wi show <ファイル名> --section ユーザーコメント`または`--section 回答`の読取方法を示す。欄が無い項目には追加しない。既読・未読は判定しない。\n前提: ファイル名で指定する対象がinboxにあること。\n復元・後始末: `atk wi return-to-inbox`でinboxへ戻す。",
        "epilog": "実行例:\n\n  atk wi start-processing <WIのファイル名>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi take-over": {
        "summary": "処理中のWIの担当を引き継ぐ",
        "description": (
            "処理中のWIの担当を引き継ぐ。\n\n"
            "目的: WIの担当を現在の会話へ移す。\n"
            "利用場面: 前の会話が終わり、別の会話で同じWIの処理を再開するとき。\n"
            "対象と出力: private-notesの担当欄を更新し、引き継ぎの理由を処理結果に保存する。"
            "remoteがあれば最新の担当を確認し、送信まで完了したときだけ成功する。\n"
            "前提: 担当欄を持つ処理中のWIを指定する。同じホストでは停止を確認できないプロセスの記録があれば拒否する。"
            "稼働中のプロセスを確認できなければ引き継ぎ、そのことを終了確認と区別して処理結果に残す。"
            "同じホストでも `--reason` で理由を添えられる。"
            "別のホストでは前の担当が停止したことを確認し、その方法を`--reason`へ渡す。\n"
            "復元・後始末: 処理を中断する場合は、現在の担当が`atk wi return-to-inbox`でinboxへ戻す。"
        ),
        "epilog": "実行例:\n\n  atk wi take-over <WIのファイル名>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi hold": {
        "summary": "inbox・processingまたは終了した項目を保留する",
        "description": "inbox・processingまたは終了した項目を保留する。\n\n目的: 項目をholdへ移し、自動処理の対象から外す。\n利用場面: 外部条件が整うまで処理させないとき。誤って終了した項目を回答待ちにするとき。\n対象と出力: private-notesの該当ディレクトリからholdへファイルを移動し、commitとpushを行う。終了からの移動では旧処理結果を除く。エージェント環境では、成功した各項目に正式なユーザーコメント欄または回答欄があれば、欄の種類・保存本文上の1始まりの開始行・`atk wi show <ファイル名> --section ユーザーコメント`または`--section 回答`の読取方法を示す。欄が無い項目には追加しない。既読・未読は判定しない。\n前提: 対象がinboxまたはprocessingにあること。adoptedまたはrejectedから移す場合は`--state`を指定する。エージェント環境（`AI_AGENT`・`CODEX_CI`・`CLAUDECODE`・`CURSOR_AGENT`のいずれかを設定した環境）では、processingの項目の保留に`--state=processing`を要し、指定しない場合は移さずに失敗する。別セッションが処理中の要求を改訂する場合は保留せず、新しい項目の投入か`atk wi edit --append`による追記を使う。`--all`はエージェント環境ではprocessingの項目を候補に含めない。\n復元・後始末: `atk wi unhold`でinboxへ戻す。holdは自動処理からの除外だけを意味し、編集、回答、採用、不採用、削除はinboxと同じ条件で行える。",
        "epilog": "実行例:\n\n  atk wi hold <WIのファイル名>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi unhold": {
        "summary": "holdの項目をinboxへ戻す",
        "description": "holdの項目をinboxへ戻す。\n\n目的: holdの項目をinboxへ戻し、自動処理の対象へ復帰させる。\n利用場面: 保留の理由が解消したとき。\n対象と出力: private-notesのholdからinboxへファイルを移動し、commitとpushを行う。エージェント環境では、成功した各項目に正式なユーザーコメント欄または回答欄があれば、欄の種類・保存本文上の1始まりの開始行・`atk wi show <ファイル名> --section ユーザーコメント`または`--section 回答`の読取方法を示す。欄が無い項目には追加しない。既読・未読は判定しない。\n前提: 対象がholdにあること。保留元がprocessingであった場合もinboxへ戻る。\n復元・後始末: 再び保留する場合は`atk wi hold`を使う。",
        "epilog": "実行例:\n\n  atk wi unhold <WIのファイル名>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi return-to-inbox": {
        "summary": "processingまたは終了した項目をinboxへ戻す",
        "description": "processingまたは終了した項目をinboxへ戻す。\n\n目的: processing・adopted・rejectedの項目をinboxへ戻し、未処理の状態へ復帰させる。\n利用場面: 処理を中断するとき。外部条件待ちで一定期間だけ再処理を避けるとき。誤って終了した項目を再処理へ戻すとき。\n対象と出力: private-notesの該当ディレクトリからinboxへファイルを移動し、終了からの移動では旧処理結果を除いてcommitとpushを行う。`--cooldown-days`を指定すると、指定した日数だけ再処理の対象から外す。エージェント環境では、成功した各項目に正式なユーザーコメント欄または回答欄があれば、欄の種類・保存本文上の1始まりの開始行・`atk wi show <ファイル名> --section ユーザーコメント`または`--section 回答`の読取方法を示す。欄が無い項目には追加しない。既読・未読は判定しない。\n前提: 対象がprocessingにあること。adoptedまたはrejectedから戻す場合は対応する`--state`を指定する。\n復元・後始末: 処理を再開する場合は`atk wi start-processing`を使う。",
        "epilog": "実行例:\n\n  atk wi return-to-inbox <WIのファイル名> --cooldown-days=3\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi adopt": {
        "summary": "採用として終了し対応結果を記録する",
        "description": "採用として終了し対応結果を記録する。\n\n目的: 対応済みの項目をadoptedへ移して終了し、採否の結果と対応commitの短縮OID・件名を記録する。\n利用場面: 要求への対応を完了し、対象リポジトリへ反映したとき。引用符・改行・バッククォートを含むメモは`--note-file`でシェルのエスケープを介さず渡す。\n対象と出力: private-notesのinbox・processing・holdのいずれかからadoptedへファイルを移動する。同名の項目が複数の状態にある場合はprocessing、inbox、holdの順に優先する。`--note`または`--note-file`の内容と、`--commit`で指定したcommitの短縮OID・件名を本文末尾の`## 処理結果`節へ追記してcommitとpushを行う。終了した各項目の保存先を絶対パスで標準出力へ書く。エージェント環境では、成功した各項目に正式なユーザーコメント欄または回答欄があれば、欄の種類・保存本文上の1始まりの開始行・`atk wi show <ファイル名> --section ユーザーコメント`または`--section 回答`の読取方法を示す。欄が無い項目には追加しない。既読・未読は判定しない。\n前提: 対象がinbox、processing、holdのいずれかにあること。`--note-file`はUTF-8ファイルの絶対パスで指定する。`--commit`で指定するrevisionと対象リポジトリはローカル作業ツリーで解決できること。後日の利用で効果を確かめる実装commit付きAWIだけ `--effect-check=pending` を付ける。\n復元・後始末: 終了した項目はキューの一覧に現れない。取り消す場合は`atk wi return-to-inbox --state=adopted`で再処理へ戻す。担当の確認が不要な連続操作の中間では`--skip-push`でpushを省略し、最後の操作では指定しない。共有先がある担当付きの項目をエージェントが終了する場合は`--skip-push`を指定できない。",
        "epilog": '実行例:\n\n  atk wi adopt <WIのファイル名> --note="計画で対応済み"\n  atk wi adopt <WIのファイル名> --commit=abc1234\n  atk wi adopt <WIのファイル名> --commit=def5678 --effect-check=pending\n\n実値の取得:\n\n  atk wi list --state=all --summary-only',
    },
    "atk wi reject": {
        "summary": "不採用として終了し理由を記録する",
        "description": "不採用として終了し理由を記録する。\n\n目的: 対応しないと確定した項目をrejectedへ移して終了し、理由を記録する。\n利用場面: 要求を採用しないと判断したとき。引用符・改行・バッククォートを含むメモは`--note-file`でシェルのエスケープを介さず渡す。\n対象と出力: private-notesのinbox・processing・holdのいずれかからrejectedへファイルを移動する。同名の項目が複数の状態にある場合はprocessing、inbox、holdの順に優先する。`--note`または`--note-file`の内容を本文末尾の`## 処理結果`節へ追記してcommitとpushを行う。終了した各項目の保存先を絶対パスで標準出力へ書く。エージェント環境では、成功した各項目に正式なユーザーコメント欄または回答欄があれば、欄の種類・保存本文上の1始まりの開始行・`atk wi show <ファイル名> --section ユーザーコメント`または`--section 回答`の読取方法を示す。欄が無い項目には追加しない。既読・未読は判定しない。\n前提: 対象がinbox、processing、holdのいずれかにあること。`--note-file`はUTF-8ファイルの絶対パスで指定する。`--if-inbox`を指定した場合は、pullの後も全対象がinboxにあるときだけ終了する。\n復元・後始末: 終了した項目はキューの一覧に現れない。取り消す場合は`atk wi return-to-inbox --state=rejected`で再処理へ戻す。担当の確認が不要な連続操作の中間では`--skip-push`でpushを省略し、最後の操作では指定しない。共有先がある担当付きの項目をエージェントが終了する場合は`--skip-push`を指定できない。",
        "epilog": '実行例:\n\n  atk wi reject <WIのファイル名> --note="現行実装で解消済み"\n\n実値の取得:\n\n  atk wi list --state=all --summary-only',
    },
    "atk wi rm": {
        "summary": "指定項目またはフィルターに一致する項目を削除する",
        "description": "指定項目またはフィルターに一致する項目を削除する。\n\n目的: 指定した項目、または対象リポジトリでフィルターに一致する項目をまとめて削除する。\n利用場面: 自身の誤りで投入した項目を整理するとき。統合済みと移管済みの元項目を除去するとき。引用符・改行・バッククォートを含むメモは`--note-file`でシェルのエスケープを介さず渡す。\n対象と出力: private-notesから対象ファイルを削除し、commitとpushを行う。人間環境では全状態、エージェント環境ではinboxとholdを対象にできる。`--all`では`wi list`と同じ`--type`、`--status`、`--answered`および`--source`で候補を限定し、確認を求める場合だけ削除の前に一覧表示する。\n前提: 個別削除ではFILENAMEを1件以上、一括削除では`--all`と`--target-repo`を指定する。`--note-file`はUTF-8ファイルの絶対パスで指定する。processingの項目を削除するには`--force`を指定する。指定が無ければ削除を拒否する。\n復元・後始末: 削除した内容はprivate-notesのGit履歴に残るため、必要な場合はそのcommitから復元する。",
        "epilog": "実行例:\n\n  atk wi rm <WIのファイル名>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi edit": {
        "summary": "エントリの本文とメタデータを編集する",
        "description": "エントリの本文とメタデータを編集する。\n\n目的: 既存項目の本文とメタデータを、非対話または$EDITORで編集する。\n利用場面: 投入済みの要求へ情報を補うとき。記述の誤りを直すとき。再処理抑制期限を設定または解除するとき。更新原稿を保存前に確かめるとき（`--dry-run`）。\n対象と出力: private-notesの対象ファイルを書き換え、commitとpushを行う。書き込み前に確定した本文と保存結果から読み直した本文が一致するかを確かめ、不一致では非0で終了して差異の特定に必要な内容を標準エラーへ書く。エージェントの実行環境から起動した場合は、`## ユーザーコメント`節を編集の対象から外し、保存済みの内容をそのまま残す。例外として`--move-user-comment <整理に使ったコメントのファイル>`を指定した場合は、保存済みのコメントがそのファイルの内容と一致し、全行が本文の`## ユーザー指摘の逐語引用`に含まれる時だけコメント節を削除して保存し、満たさない時は保存しない（コメントを本文へ移した後の整理に使う）。\n前提: 対象はinbox・processing・holdのいずれかにあり、編集で保存状態は変わらない。FILENAMEを省略した場合は、inbox配下でファイル名順が最大の項目を$EDITORで開く。非対話の本文編集には`--body-file`を使う。`--cooldown-until`はinbox・holdのAWIへタイムゾーン付きISO 8601日時を渡して期限を設定し、空文字列で期限を解除する。UWIへの日時の指定は拒否し、保存済みの期限は空文字列で解除できる。本文frontmatterからの同キーの変更は受理しない。`--append`は`--body-file`の本文を追記し、UWIを対象にしない。エージェントの実行環境から起動した場合、本文へ`## ユーザーコメント`節を含めると編集を拒否する。エージェントの実行環境から起動した場合、processingの項目、holdの詳細化済み（`detailed: true`）のAWI、holdの`source: implement`のAWIの本文置換を拒否する。`source: implement`のAWIは、`merge_branch`と`merge_commit`を持つ本文への置換（マージ用への更新）だけを受け付ける。マージ用への更新では形式を検査し、対象OIDのCIの状態を`情報:`行で示す。CIの未成功や取得失敗は更新を妨げない。取り込みの可否は`atk wi verify-merge`で確認する。例外として`--detail`による詳細化の保存は、処理中の担当（processing_owner）と同じ会話からだけ受け付け、frontmatterへ`detailed: true`を付ける。--appendによる追記は拒否しない。`--dry-run`はFILENAMEと`--body-file`による本文置換を保存と同じ取り込みと検証にかけ、成立したらキューへ保存せず、検証済み入力原稿のH1から最初のフェンス外H2直前までを原文のまま標準出力とmanaged-tempへ出力する。入力パス・冒頭保存先・文字数を返し、差分なしでも抽出する。検証・抽出保存の失敗は非0で終了する。抽出の回収は作成主体が検収・受渡しを終えた後に行い、残したファイルは7日保持後の自動削除に従う。処理中の項目の初回の詳細化（`--detail`）は、担当でない会話でも検証し、保存時の担当の制限を通知する。他の拒否では保存と同じ終了コード、理由および次の操作を返す。未pushのcommitの送信、対象ファイルの書き換え、commitとpushを行わず、private-notesとremoteを変えない。AWIでは、本文の`## 反映内容と反映先`と`## 完成条件`にある行のうち、判断を処理工程へ回す言い回しに一致する行を、保存と`--dry-run`のどちらでも`情報:`の行で先送りの候補として行番号つきで標準出力へ示す。候補は投入前レビューが判定する材料であり、成否と終了コードを変えない。\n復元・後始末: 編集前の内容はprivate-notesのGit履歴に残る。",
        "epilog": "実行例:\n\n  atk wi edit <WIのファイル名> --body-file=<WI原稿の絶対パス>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi effect-check": {
        "summary": "採用済みAWIの効果と確認待ち・確認不要の理由を記録する",
        "description": (
            "採用済みAWIの効果と確認待ち・確認不要の理由を記録する。\n\n"
            "目的: 実装済みの対策を実利用で確認し、結果を元のAWIへ保存する。\n"
            "利用場面: 振り返りで適用機会と効果を調べるとき。\n"
            "対象と出力: FILENAMEを1件以上指定し、全対象へ同じ判定と理由を適用する。全件を検証してから書き込み、"
            "通常のrepo lockの下でcommitとpushを一回にまとめる。採用状態、要求本文、コメント、既存処理結果と"
            "ファイル別判定を保持する。--fileを省略すると、作業項目の目的を達したかの判定を全体へ保存する"
            "（confirmed・insufficientも指定できる）。--fileを指定した部分確認はpending、全変更ファイルが"
            "confirmedならconfirmed、一つでもinsufficientならinsufficientを記録する。規範以外の変更も集約対象とする。"
            "pending・not_requiredは--fileを省略して全体判定と理由を保存する。処理結果節のない旧項目には"
            "既存本文を保持して節と全体効果行を末尾へ追記する。pendingは日数によらず確認待ちとして保持する。"
            "一覧は`atk wi list --state=adopted --effect-check=pending`で対象を限定できる。\n"
            "前提: --worktreeは対象リポジトリを指定する。ファイル別判定では対応commitの解決を要する。"
            "--fileはリポジトリ相対パス、--checked-onはYYYY-MM-DD、--review-recordは判定の記録位置を指定する。"
            "pending・not_requiredには--reason、insufficientには保存済み是正先の--corrective-awiが必須。"
            "全体へのconfirmed・insufficientには--reasonで判定の根拠を添えられる。"
            "機会なしや日時・commit不明は全体のpendingと理由を保存できる。同じ引数での再実行は判定行を重複させない。\n"
            "復元・後始末: 変更前の内容はprivate-notesのGit履歴に残る。途中保存やcommit・pushの失敗を解消して同じ引数で再実行する。"
        ),
        "epilog": "実行例:\n\n  atk wi effect-check <WIのファイル名> --worktree <リポジトリの絶対パス> --file agent-toolkit/skills/atk-mode/SKILL.md --verdict confirmed --checked-on 2026-10-31 --review-record session:42\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi set-dependencies": {
        "summary": "AWIの明示依存だけを更新する",
        "description": "AWIの明示依存だけを更新する。\n\n目的: 既存AWIの明示依存だけを更新する。\n利用場面: 先に終了すべき項目が判明したとき。依存を解除するとき。\n対象と出力: private-notesの対象ファイルのfrontmatterへ依存先のファイル名を記録し、commitとpushを行う。\n前提: 対象がinbox、processingまたはholdにあること。依存の更新は保存状態を変えない。`--depends-on`を省略すると依存を全て解除する。\n復元・後始末: 変更前の依存はprivate-notesのGit履歴に残る。",
        "epilog": "実行例:\n\n  atk wi set-dependencies <WIのファイル名> --depends-on=<WIのファイル名>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi record-observation": {
        "summary": "未終了AWIに反映後の観測の再開記録を追記する",
        "description": (
            "AWIの再開記録を追記する。\n\n"
            "目的: 次に行う観測か再実装を引き継ぐ。\n"
            "利用場面: 公開後の観測だけが残るか、観測して再実装が必要と判定したとき。\n"
            "対象と出力: 見出しと再開区分を付けて対象の本文へ追記し、commitとpushを行う。状態と冷却期限は変えない。\n"
            "前提: 対象は未終了のAWIとし、詳細はUTF-8のファイルで渡す。\n"
            "復元・後始末: 区分を変える場合は同じコマンドで新しい記録を追記する。"
        ),
        "epilog": "実行例:\n\n  atk wi record-observation <WIのファイル名> needs-verify --body-file observation.md\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi set-priority": {
        "summary": "AWIの優先区分と根拠を設定・解除する",
        "description": "AWIの優先区分と根拠を設定・解除する。\n\n目的: 具体的な損失が続く項目を、process-wiで古い項目と交互に優先する。\n利用場面: 起票時や処理中に、処置を延期した場合の損失（処理の停止・遮断、誤った判断・成果物、エンドユーザーの環境での継続的な失敗、データ損失の危険など）を観測したとき。影響の解消を観測して優先を解除するとき。\n対象と出力: private-notesの対象ファイルのfrontmatterへ`priority: urgent`を設定し、本文の「優先の根拠」節へ根拠を書く。解除時は区分だけを取り除く。変更時はcommitとpushを行う。`atk wi list`のJSON出力の`priority`・`priority_reason`へ現れる。\n前提: 対象がinbox、processingまたはholdのAWIであること。urgentには影響・証拠・解除条件をまとめた`--reason`が必要で、単にバグという分類や改善の期待だけでは付けない。区分の無い項目は通常扱いになる。重要フラグ`important`とは別の値である。\n復元・後始末: 変更前の値はprivate-notesのGit履歴に残る。",
        "epilog": "実行例:\n\n  atk wi set-priority <WIのファイル名> urgent --reason '委譲先が起動できない。証拠はagents_serverの起動ログ。修正の配布後に解除する。'\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi answer": {
        "summary": "UWIへ回答する",
        "description": "UWIへ回答する。\n\n目的: UWIへ回答を記録し、回答待ちの依存を解除できる状態にする。\n利用場面: ユーザーが確認事項へ回答するとき。\n対象と出力: private-notesの対象UWIの回答節へ本文を書き込み、commitとpushを行う。引数を省略すると、未回答のUWIを1件ずつ表示して$EDITORで開く。\n前提: 回答欄はユーザーだけが書き込む。エージェント環境から起動した場合は書き込みを拒否する。\n復元・後始末: 記録した回答はprivate-notesのGit履歴に残る。",
        "epilog": '実行例:\n\n  atk wi answer <WIのファイル名> "案1を採用する"\n\n実値の取得:\n\n  atk wi list --state=all --summary-only',
    },
    "atk wi commit": {
        "summary": "外部編集後の未コミット変更を確定してpushする",
        "description": "外部編集後の未コミット変更を確定してpushする。\n\n目的: 外部のエディターなどで直接編集したprivate-notesの未コミット変更を確定し、pushする。\n利用場面: `atk`以外の手段でキューのファイルや保存済みの計画ファイルを編集した後。push待ちのローカルcommitを送信するとき。\n対象と出力: private-notesの作業ツリーの変更をcommitしてpushする。差分が無い場合も滞留しているcommitをpushする。\n前提: private-notesがrebaseの途中でないこと。\n復元・後始末: commitの後の取り消しはprivate-notesのGit履歴から行う。",
        "epilog": "実行例:\n\n  atk wi commit",
    },
    "atk wi pull": {
        "summary": "private-notesを明示的に同期する",
        "description": "private-notesを明示的に同期する。\n\n目的: private-notesをupstreamと明示的に同期する。\n利用場面: キュー本文を表示せず、後続操作の前に最新状態だけを取得するとき。\n対象と出力: private-notesへfast-forward同期と既存のlegacy予約移行を適用し、成功時は同期対象の絶対パスを1行だけ表示する。キュー項目の本文は表示しない。\n前提: private-notesが有効なGitリポジトリで、upstreamとfast-forward同期できること。\n復元・後始末: fast-forwardで取得した履歴は通常のGit履歴として残る。失敗時は既存のGit回復手順に従う。",
        "epilog": "実行例:\n\n  atk wi pull",
    },
    "atk wi check-alerts": {
        "summary": "CI失敗を1回確認して新規AWIを投入する",
        "description": "CI失敗を1回確認して新規AWIを投入する。\n\n目的: 常駐監視と共有するCI収集・重複除外・本文生成・保存を1回実行する。\n利用場面: エージェントがprocess-wiの実行途中などにCI失敗を確認するとき。\n対象と出力: --target-repoのローカル作業ツリー、未指定時は現在の作業ツリーを対象とする。GitHubのワークフローとイベント別の直近完了run、GitLabの最新pipelineと有効なPipeline Scheduleを確認し、未投入の失敗をsource=alert-monitor・alert_keys付きのAWIへ保存する。成功行へ投入件数を書き、0件を含め終了コード0で終わる。全体・一部の取得失敗は理由と投入件数を分けて示し、終了コード1で終わる。対象・引数の不正は終了コード2、保存失敗は非0で終わる。\n前提: private-notes、対象のorigin、追跡先またはorigin/HEADとforgeの認証が有効であること。\n復元・後始末: 実行後に終了する。保存したAWIは通常のキュー操作で扱う。process-loop・process-wi・Dependabot監査は起動せず、呼び出す時機は各環境が選ぶ。",
        "epilog": "実行例:\n\n  atk wi check-alerts\n  atk wi check-alerts --target-repo <リポジトリの絶対パス> --forge github",
    },
    "atk wi submit": {
        "summary": "自己完結したWI要求を独立監督へ永続受付する",
        "description": "WI要求を独立した投入実行へ渡す。\n\n目的: 親の終了後もWIの意味確認・保存・報告を完遂する。\n利用場面: 確定済みの要件と由来・逐語原文・証拠を投入専用セッションへ引き渡すとき。\n対象と出力: --request-fileのJSONを状態ディレクトリのwi-submitへ保存し、監督のPID世代と所有移管を確認してJSON受付票を返す。同じrequest_idの同じ入力は同じ受付へ対応し、異なる入力は拒否する。--showは受付と結果・未報告の所在を返す。--finishは対応するrun-skill実行から要求ごとの結果を保存する。\n前提: JSONの項目は`agent-toolkit:atk-mode/playbooks/wi-submission.md`「入力と受付票」、投入セッションの契約は`agent-toolkit:atk-mode/playbooks/wi-submission.md`「投入セッション契約」を参照する。受付票は投入完了と区別する。\n復元・後始末: 未完了・未報告は保持し、SessionStart/SessionEndと--showで再観測する。成否不明の要求を新しいモデルへ再送しない。完了して報告同期済みの受付とログは最終更新から30日後の再観測で回収する。",
        "epilog": "受付入力: 単一の要求object、または同じtarget_repoと一意のrequest_idを持つ要求objectの非空配列。\n単一入力には単一応答、配列には入力順の応答配列を返す。同時に確定した要求は1つの配列で渡す。\n\n実行例:\n\n  atk wi submit --request-file <要求JSONの絶対パス>\n  atk wi submit --show request-1\n  atk wi submit --finish <結果JSONの絶対パス>\n  atk wi submit --resume request-1",
    },
    "atk wi process-loop": {
        "summary": "巡回を担う対話セッションを起動・再起動する",
        "description": "巡回を担う対話セッションを起動・再起動する。\n\n目的: 現在の作業ディレクトリで巡回スキルを起動し、終了後に次のセッションを開く。\n利用場面: 巡回を続けたいとき。1セッションで終える場合は--onceを使う。\n対象と出力: 対話CLIを前景で起動する。正常終了後は再開予約または新規会話で起動し、異常終了が3回続けば診断ログを案内して非0で終了する。\n前提: 利用可能な統括向けのCLIとモデル設定があること。WIの選定、公開、更新は起動したセッションが担う。\n復元・後始末: --once、シグナル、中断要求では再起動しない。追加指示は稼働中の巡回会話への配送時か次の実起動時、再開予約は実起動時に消費する。",
        "epilog": "実行例:\n\n  atk wi process-loop\n  atk wi process-loop --once",
    },
    "atk wi process-loop abort": {
        "summary": "process-loopへ新たな選定を止めて終了するよう要求する",
        "description": "process-loopへ新たな選定を止めて終了するよう要求する。\n\n目的: 稼働中のprocess-loopへ中断を要求し、次のツール実行後に巡回会話へ届け、新たな選定を止めて書き込み担当と公開の結果を回収し、完了報告を保存して終了させる。\n利用場面: 進行中の成果を回収してprocess-loopを安全に止めたいとき。\n対象と出力: 中断要求の状態ファイルを作成し、中断要求を設定したことを標準出力へ書く。会話を強制停止せず、巡回会話へ中断を通知する。\n前提: process-loopと同じOSアカウントの状態ディレクトリを使う。稼働中の巡回会話が無い場合は次回起動時に中断する。--onceの会話と委譲先には通知しない。\n復元・後始末: 要求は`atk wi process-loop abort-cancel`で解除できる。process-loopが中断で終了した時点でも解除される。",
        "epilog": "実行例:\n\n  atk wi process-loop abort",
    },
    "atk wi process-loop abort-cancel": {
        "summary": "process-loopへの中断要求を解除する",
        "description": "process-loopへの中断要求を解除する。\n\n目的: 設定済みの中断要求を取り消し、process-loopが反復を続ける状態へ戻す。\n利用場面: 中断を要求した後に、process-loopの継続へ判断を変えたとき。\n対象と出力: 中断要求の状態ファイルを削除し、中断要求を解除したことを標準出力へ書く。要求が無い場合も中断要求が設定されていないことを書いて正常終了する。\n前提: process-loopと同じOSアカウントの状態ディレクトリを使う。\n復元・後始末: 解除後に再び止める場合は`atk wi process-loop abort`を実行する。",
        "epilog": "実行例:\n\n  atk wi process-loop abort-cancel",
    },
    "atk wi process-loop status": {
        "summary": "中断要求・再開予約・保持中の追加指示を表示する",
        "description": "中断要求・再開予約・保持中の追加指示を表示する。\n\n目的: 次のprocess-loopの起動に使う制御状態を確かめる。\n利用場面: 中断、再開、追加指示が設定済みかを確認するとき。\n対象と出力: 同じOSアカウントの状態を読み、標準出力へ書く。ファイルは変更しない。\n前提: process-loopと同じ状態ディレクトリを使う。\n復元・後始末: 変更が無いため不要。",
        "epilog": "実行例:\n\n  atk wi process-loop status",
    },
    "atk wi process-loop resume": {
        "summary": "次回の会話再開を予約する",
        "description": "次回の会話再開を予約する。\n\n目的: 次の起動で指定した会話を再開する。Claude Codeでは会話IDが必要で、起動前に同じ会話を圧縮する。Codexでは引数を省略して会話を選べる。\n利用場面: 現在の処理を終えてから会話を再開するとき。会話IDはprocess-loop statusで確かめる。\n対象と出力: 同じOSアカウントの状態へ1件保存し、後から受理した予約で置き換える。予約時にCLIは起動しない。\n前提: 停止中も設定できる。対象の停止を確認できない場合やabortでは予約を保持する。停止済みの会話の圧縮失敗・時間切れはログへ記録し、圧縮なしで同じ会話を再開する。予約は実起動で1回消費する。\n復元・後始末: 未消費分はresume-cancelで取り消せる。",
        "epilog": "実行例:\n\n  atk wi process-loop status\n  atk wi process-loop resume SESSION_ID",
    },
    "atk wi process-loop resume-cancel": {
        "summary": "未消費の再開予約を取り消す",
        "description": "未消費の再開予約を取り消す。\n\n目的: 次回の再開指定を解除する。\n利用場面: 予約を取り消すとき。\n対象と出力: 同じOSアカウントの未消費予約だけを削除し、結果を表示する。\n前提: 既に起動したCLIは停止しない。\n復元・後始末: 必要ならresumeで予約し直す。",
        "epilog": "実行例:\n\n  atk wi process-loop resume-cancel",
    },
    "atk wi process-loop instruct": {
        "summary": "稼働中か次に起動する1会話へ渡す追加指示を保持する",
        "description": "稼働中か次に起動する1会話へ渡す追加指示を保持する。\n\n目的: 稼働中の巡回会話があれば次のツール実行後にその会話へ、無ければ次に起動する1会話へ追加指示を届ける。\n利用場面: 巡回中または次に起動する会話に方針を伝えるとき。\n対象と出力: 追加指示の状態ファイルへ本文を追記し、保持中の件数を標準出力へ書く。保持済みの本文と完全一致する投入は追記せず、追加指示が変更されなかったことを書く。\n前提: process-loopと同じOSアカウントの状態ディレクトリを使う。保持中の合計が上限を超える投入は非0で終了する。\n復元・後始末: 保持は`atk wi process-loop instruct-cancel`で破棄できる。稼働中の巡回会話へ届けた時点か次の起動時に消費する。--onceの会話と委譲先には通知しない。",
        "epilog": "実行例:\n\n  atk wi process-loop instruct 'まず既存のテストコードを読んでから実装する'",
    },
    "atk wi process-loop instruct-cancel": {
        "summary": "保持中の追加指示を破棄する",
        "description": "保持中の追加指示を破棄する。\n\n目的: 未配送の追加指示を全件取り消す。\n利用場面: 投入した追加指示を送らない判断へ変えたとき。\n対象と出力: 追加指示の状態ファイルを削除し、破棄した件数を標準出力へ書く。保持中の追加指示が無い場合も、その状態を書いて正常終了する。\n前提: process-loopと同じOSアカウントの状態ディレクトリを使う。\n復元・後始末: 破棄した本文は復元できないため、必要な場合は同じ本文を投入し直す。",
        "epilog": "実行例:\n\n  atk wi process-loop instruct-cancel",
    },
    "atk plans": {
        "summary": "計画ファイルを取得・保存・一覧表示する",
        "description": "計画ファイルを取得・保存・一覧表示する。\n\n目的: 保存済み計画を`~/.claude/plans`へ取得し、計画ファイルまたはCI対応レビュー指摘管理表をprivate-notesへ保存する。`~/.claude/plans`の計画の一覧も提供する。\n利用場面: 保存済み計画の再編集、計画バンドルの保存、CI対応レビュー指摘管理表の保存、作業中の計画の確認をするとき。保存の契機は、計画バンドルでは`agent-toolkit:atk-mode/references/plan-storage.md`、CI対応レビュー指摘管理表では`agent-toolkit:atk-mode/playbooks/process-wi-ci-fix.md`が定める。\n対象と出力: `~/.claude/plans`配下とprivate-notesのplans配下を読み書きする。サブコマンドを指定しない場合はサブコマンド一覧を標準出力へ書き、何も変更しない。\n前提: 同期相手が無ければローカルだけで完了する。\n復元・後始末: `commit`はcommitとpushまで行う。取り消しはprivate-notesのGit履歴から行う。",
        "epilog": "実行例:\n\n  atk plans commit <作業計画のファイル名>",
    },
    "atk plans checkout": {
        "summary": "保存済み計画バンドルまたはCI対応レビュー指摘管理表を`~/.claude/plans`へ取得する",
        "description": "保存済み計画バンドルまたはCI対応レビュー指摘管理表を`~/.claude/plans`へ取得する。\n\n目的: 保存済みバンドルを再編集できる状態にする。\n利用場面: 保存後の計画またはCI対応レビュー指摘管理表へ追記するとき。\n対象と出力: private-notesのplans配下から`~/.claude/plans`直下へバンドルを複写し、取得時点を記録する。取得結果のパスを標準出力へ書く。\n前提: PLAN_FILEは`private-notes/plans/`からの相対パスで指定する。`~/.claude/plans`に同名ファイルがある場合は取得しない。\n復元・後始末: 取得後の変更は`atk plans commit`で保存する。取得後の作業バンドルを取り消した場合も同じコマンドで取得記録を回収する。",
        "epilog": "実行例:\n\n  atk plans checkout <保存済み計画の相対パス>",
    },
    "atk plans commit": {
        "summary": "作業中の計画バンドルまたはCI対応レビュー指摘管理表を保存してcommit・pushする",
        "description": "作業中の計画バンドルまたはCI対応レビュー指摘管理表を保存してcommit・pushする。\n\n目的: 指定した計画バンドルまたはCI対応レビュー指摘管理表を`~/.claude/plans`からprivate-notesのplans配下へ移し、対象限定commitを作成する。\n利用場面: 計画バンドルまたはCI対応レビュー指摘管理表の保存の契機に達したとき。契機は、計画バンドルでは`agent-toolkit:atk-mode/references/plan-storage.md`、CI対応レビュー指摘管理表では`agent-toolkit:atk-mode/playbooks/process-wi-ci-fix.md`が定める。\n対象と出力: 計画バンドルは年月階層へ、CI対応レビュー指摘管理表は`plans/ci/`へ移し、`--skip-push`を指定しなければpushする。取得記録がある場合は記録した保存先へ内容を書き込み、成功後に記録を回収する。保存済みの計画バンドルを指定した場合に、`~/.claude/plans`直下へ同じstemのファイルが残っているときは、保存先へ反映しないまま成功と報告せず、非0の終了コードで失敗する。\n前提: PLAN_FILEは`~/.claude/plans`直下のメイン計画ファイル名、`private-notes/plans/`からの相対のメイン計画パス、または`"
        + CI_REVIEW_TABLE_NAME_FORMAT
        + "`で指定する。\n復元・後始末: 保存元が取得時点の内容とも作業側の内容とも異なる場合は双方を変更せず失敗する。commitまたはpushに失敗した場合は作業側を保持するため、同じコマンドで再開できる。",
        "epilog": "実行例:\n\n  atk plans commit <作業計画の絶対パス>",
    },
    "atk plans list": {
        "summary": "`~/.claude/plans`に残る計画バンドルを一覧表示する",
        "description": "`~/.claude/plans`に残る計画バンドルを一覧表示する。\n\n目的: `~/.claude/plans`に残る計画ファイル（メイン）を、所有セッションと計画バンドルの最終更新時刻とともに列挙し、保存先へ未反映の計画を判別できるようにする。\n利用場面: セッション終了時の通知が対象としない、他のセッションが所有する計画と計画の所有記録を持たない計画の滞留を調べるとき。\n対象と出力: `~/.claude/plans`配下を読み取り、標準出力へ1行1レコードのTSVで書く。各行はメイン計画の絶対パス、所有セッション識別子、最終更新時刻をこの順にタブ区切りで並べ、各セルはJSON値ではない。所有記録が無い計画の所有セッションは`なし`と書く。エージェント環境の長い出力は生成側が全量を保存して保存先と行数を返す。走査の前に、古いバージョンが`~/.claude/plans`へ残したレビュー指摘管理表のロックファイルを削除する。計画ファイルは変更しない。\n前提: なし。`~/.claude/plans`が無い場合と対象が無い場合は何も出力しない。\n復元・後始末: 読み取りだけを行うため不要。",
        "epilog": "実行例:\n\n  atk plans list",
    },
    "atk serve": {
        "summary": "WI・計画・セッションのWebサーバーを起動しログを表示する",
        "description": "WI・計画・セッションのWebサーバーを起動しログを表示する。\n\n目的: ワークアイテム、計画ファイル、セッションをブラウザーから扱うWebサーバーを起動し、運用ログを参照する。\n利用場面: ユーザーがAWIの投入、編集、採否、計画ファイルとセッションの閲覧をブラウザーで行うとき、または障害を調査するとき。\n対象と出力: 通常は指定したホストとポートで待機し、private-notesを読み書きする。`logs`はuser serviceのjournal直近100行を表示し、`--follow`では追従する。\n前提: 待受のホストとポートは、オプション、環境変数`AGENT_TOOLKIT_SERVE_HOST`と`AGENT_TOOLKIT_SERVE_PORT`、`atk config`の`serve_host`・`serve_port`の順に解決する。参照元も`atk config`の`serve_*`キーで指定し、旧`serve.toml`は自動で移行する。ログ表示にはjournalctlが必要である。\n復元・後始末: 停止はそのプロセスの終了で行う。ブラウザーから行った変更はprivate-notesへcommitする。",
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
    "atk lane create": {
        "summary": "レーン専用資源を準備して所有と回収入力を登録する",
        "description": "レーン専用資源を準備して所有と回収入力を登録する。\n\n目的: レーンの専用worktreeとbranchを作成し、終了時回収の入力を登録する。\n利用場面: 初期レーンを起動する前、統合済みレーンを同じ資源で再開するとき。\n対象と出力: repo・base-branch・lane・selection-fileを受け取り、専用branch・worktreeと所有session、record_pathをJSONで返す。同じ登録の準備済み資源は再利用する。\n前提: --worktreeを省略すると、同じGitリポジトリの主作業ツリーの.claude/worktrees/process-wi-<lane>（系統を登録したrepositoryではprocess-wi-<統合先ブランチ>-<lane>）を作成先とし、linked worktreeから呼んでも同じパスへ解決する。WorktreeCreate hookへ渡す名前も作成先と同じ名前とする。固定作成先を別sessionの登録が保持する場合は、回収条件を満たせば回収してから同じパスへ再作成し、未統合・dirty・稼働中の資源と所有登録の無い資源は変更せず理由と回復操作を返して終了2とする。--commands-fileはcreate・prepare・deleteをキーとするJSON objectで、値はshellを使わないargv配列。各引数の{repo}・{worktree}・{branch}・{lane}を資源の値へ展開し、repoをcwdとして実行する。create手順は指定worktreeをGitへ登録し、prepareは必要な前提ファイルと環境を準備する。--timeoutの正の有限上限（省略600秒）は、固有手順（create・prepare・delete）、hook定義にtimeoutが無いWorktreeCreate・WorktreeRemove hook、atk lane integrateの最終化操作へ適用し、実行記録と両出力を保存する。hook定義のtimeoutとintegrateの検証argvは自身の上限で終わる。--reuse-recordは終了を確認した別sessionの登録を新所有sessionへ移して成果を再利用する。再利用元のworktreeが無い場合は移管せず、`atk lane delete --session-id <再利用元の所有session>`で登録を回収してから作成し直す。旧配置（個別managed-temp）の登録も同じ作成先のまま引き継ぐ。\n復元・後始末: 失敗時は資源と登録を保持して回復へ使う。統合後に選定の統合状態を保存し、session終了時に回収する。",
        "epilog": "実行例:\n\n  atk lane create --repo <リポジトリの絶対パス> --base-branch develop --lane lane-01 --selection-file <選定YAMLの絶対パス>",
    },
    "atk lane delete": {
        "summary": "所有sessionの安全なレーン資源をまとめて回収する",
        "description": "所有sessionの安全なレーン資源をまとめて回収する。\n\n目的: 記録された所有sessionのレーン資源を安全条件で回収する。\n利用場面: sessionの最後と、終了処理が保持した対象の再回収。\n対象と出力: 全登録を先に判定し、removedとretainedの理由・残る操作、実体が無いため登録だけを回収したmissing、result_pathをJSONで返す。--listでは全sessionの登録と前回結果を読み、--session-idで1所有sessionへ限定できる。読取は作成と削除を行わない。未回収がある場合は終了1、入力不正は2。\n前提: 主repoから照会したGit登録と所有記録が一致し、担当と外部プロセスが終了し、存在するworktreeがcleanで、branchが統合先へ到達するか、finalizedの統合入力HEADを保ち、選定の統合状態が統合済みであること。worktreeのパス、Git登録、branchが全て無いと確定した登録は、これらの判定を省いて回収する。worktreeのパスが無くGit登録だけが残る場合はその登録を強制解除し、branchが残る場合は統合済み判定を続ける。終了済み・未解放でcwdが対象worktree配下の委譲sessionは、所有agents_serverへ解放を要求してから使用中を再判定する。実行中・所有側無応答・解放後の残存資源は保持し、session_idと公開stop後の同じlane deleteの再実行を案内する。確認不能は保持する。\n復元・後始末: worktreeのパスが無い登録では固有delete手順を実行せず、警告と最後に記録したHEADを残す。存在する資源は固有delete手順、worktree、branch、旧配置の登録が持つ個別managed-tempの順で回収する。組込み回収では、既知のキャッシュ・仮想環境・生成出力だけが残る登録済みレーンも回収する。判別できない無視対象は保持する。WorktreeRemoveが設定された作業ツリーの撤去はhookが担う。部分失敗は登録を保持し、同じ操作で残る処理から続ける。主作業ツリー、他sessionの登録、証拠とsessionのmanaged-tempは削除しない。",
        "epilog": "実行例:\n\n  atk lane delete --session-id <作成した所有session>",
    },
    "atk lane recover": {
        "summary": "旧レーンの作業ツリーを解放し成果のbranchを残す",
        "description": "旧レーンの作業ツリーを解放し成果のbranchを残す。\n\n目的: 選定YAMLが失効し所有登録にも選定情報が無い旧登録が固定作成先を占有し続ける状態を、成果を失わずに解消する。\n利用場面: `atk lane delete`や`atk lane create`が「選定原本が失効し、所有登録に選定情報が無い」と返したとき。\n対象と出力: --session-idの所有sessionの登録（--laneで限定）ごとに、元branchとHEADを登録の`recovery`へ記録してから作業ツリーを解放し、recoveredとretainedの理由をJSONで返す。branchと所有登録は残し、回復済みの登録は固定作成先の所有判定と`atk lane delete`の回収対象から外れる。保持した登録がある場合は終了1、入力不正は2。\n前提: 選定原本も所有登録の選定情報も無い登録に限る。所有一致、Git共通ディレクトリの一致、担当と外部プロセスの終了、未commit・未追跡の変更が無いことを確かめ、成立しない登録は保持する。組み込みの回復では、Gitで無視されていても回収可能と確認できないファイルがあれば、対象のパスを示して保持する。\n復元・後始末: 途中で失敗した登録は到達点を保持し、同じlane recoverで残る工程から続ける。残したbranchは`atk lane delete --list`の登録本文と本操作の結果から読める。",
        "epilog": "実行例:\n\n  atk lane recover --session-id <旧登録の所有session> --lane lane-01",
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
    "atk review-table": {
        "summary": "レビュー指摘管理表（7列TSV）を操作する",
        "description": "レビュー指摘管理表（7列TSV）を操作する。\n\n目的: 実行レビューの指摘、指摘レベル、対応内容を7列のTSVへ排他的に記録し、保存済みの旧形式のレビュー指摘管理表を読み取る。\n利用場面: レビュー担当が指摘を追加するとき。レビューイーが応答を記録するとき。保存済みの旧レビュー結果を参照するとき。\n対象と出力: 現行のレビュー指摘管理表を読み書きし、保存済みの旧形式のレビュー指摘管理表は読み取り専用で扱う。保存済み計画の領域（private-notesの`plans`配下）にある表への`init`・`add`・`respond`は、表を変更せず非0で終了する。この領域の表へ追記する場合は、`atk plans checkout`で`~/.claude/plans`へ取得してから更新し、`atk plans commit`で保存する。サブコマンドを指定しない場合はサブコマンド一覧を標準出力へ書き、何も変更しない。\n前提: 表のパスは呼び出し元が指定する。同時更新は本コマンドが排他制御する。\n復元・後始末: 記録した行の取り消しは、表を保管するリポジトリのGit履歴から行う。",
        "epilog": "実行例:\n\n  atk review-table show <表のパス>\n\n列は`round`、`track`、`location`、`issue`、`level`、`response`、`no-response-reason`の順とする。対応要否は専用の列を持たず、`response`と`no-response-reason`のどちらが埋まっているかで表す。`level`は空か、`要件`、`仕様`、`詳細`、`実装`のいずれかとする。新しく記録する行では`track`に`exec-review`を指定する。`plan-review`、`implementation-review`、`plan-conformance`および`independent`は保存済みの表の読み取り互換として扱い、`implementation-review`は読み込み時に`exec-review`へ正規化する。保存済みの8列形式は`response-needed`を読み込みの対象から外す。保存済みの7列形式のうち5列目が`yes`・`no`の値域を持つ行は旧形式とみなし、`level`を空として`response-needed`を読み込みの対象から外す。",
    },
    "atk review-table init": {
        "summary": "空のレビュー指摘管理表を作成する",
        "description": "空のレビュー指摘管理表を作成する。\n\n目的: 行を持たない空の実行レビュー指摘管理表を作成し、作成したパスを標準出力へ書く。\n利用場面: 実行レビューを開始する前に、計画ファイルと同じstemの表、計画の無いWIの直接実装の表、または原因commitに対応する計画がない処理のCI対応レビュー指摘管理表を用意するとき。\n対象と出力: 指定したパスへTSVファイルを作成する。同じパスに表が既にある場合は、何も変更せずに失敗する。\n前提: pathは計画ファイルと同じディレクトリの`<計画stem>.exec-review.tsv`、または`~/.claude/plans`直下の`"
        + WI_REVIEW_TABLE_NAME_FORMAT
        + "`か`"
        + CI_REVIEW_TABLE_NAME_FORMAT
        + "`で指定する。\n復元・後始末: 誤って作成した表は、そのファイルを削除して取り除く。",
        "epilog": "実行例:\n\n  atk review-table init <レビュー指摘管理表の絶対パス>",
    },
    "atk review-table add": {
        "summary": "レビュー担当の指摘を追加する",
        "description": "レビュー担当の指摘を追加する。\n\n目的: レビュー担当の指摘を1件または複数件追加する。"
        "\n利用場面: レビューで実在の指摘を確定したとき。"
        "\n対象と出力: 全入力を検証した後、指定した表を1回ロックして一括で追記し、1回保存する。"
        "各セルはJSON文字列として保存し、同じロック内で表の全行を読み戻す。"
        "指摘箇所と指摘内容を送信元本文と比較し、既存行も含む全行の一致を確かめる。"
        "保存本文そのものは書かない。不一致では非0で終了し、差異の特定に必要な内容を標準エラーへ書く。"
        "\n前提: `--round`と`--track`は全件共通。"
        "`--round`は現在のround（同じtrackの指摘の行と有効な判定の最大のround）以上とする。単数形は`--location-file`・`--issue-file`を使い、`--level`の省略時は空で保存する。"
        "複数件は`--items-file`へUTF-8の非空JSON配列を渡す。"
        "各要素は文字列location・issueが必須で、levelを指定する時は要件・仕様・詳細・実装から選ぶ。"
        "次は--round=2で受け付ける例（round 1では区分の行を省ける）。\n"
        '  [{"location":"対象の位置","issue":"指摘本文\\n類似見直し完了件数: 2\\n検収: 対象の入力で期待結果を確認する\\n区分: 新しい変更","level":"仕様"}]\n'
        "単数形の3オプションと配列入力は併用できない。"
        "指摘内容は`類似見直し完了件数:`を行頭に置き、同じ行へ類似見直しで確かめた箇所の件数を整数だけで書き、ラベルの行のほかに問題を書いた行を置く。"
        "2以上のroundでは`区分:`の行を1つ置き、同じ行へ修正に起因・前回の見落とし・新しい変更・要求追加のいずれか1つだけを書く（補足は別の行へ書く）。"
        "前回の指摘が残る区分「前回から残存」の行は、`atk review-table recheck`の対応不十分・未対応が登録するため、addでは受け付けない。"
        "exec-reviewの指摘には`検収:`を行頭に置き、同じ行へ修正後に実行できる確認を書く。CLIが新しい契約の印を付ける。"
        "指摘箇所が`担当の記録:`で始まる行は、これらのラベルを求めない。"
        "各ラベルに書く内容は`agent-toolkit:atk-mode/references/review-record.md`「レビュー指摘管理表への登録」が定める。"
        "不正な入力は表を変更せず終了する。"
        "\n復元・後始末: 追加した行の応答は`atk review-table respond`で更新する。",
        "epilog": "実行例:\n\n  atk review-table add <レビュー指摘管理表の絶対パス> --round=1 --track=exec-review --level=詳細 --location-file=<対象箇所の絶対パス> --issue-file=<指摘原稿の絶対パス>",
    },
    "atk review-table respond": {
        "summary": "レビューイーの応答を更新する",
        "description": "レビューイーの応答を更新する。\n\n目的: `show`が出力した`row-id`で応答対象を一意に指定し、レビューイーの対応内容または対応不要理由を記録する。\n利用場面: 指摘への採否を確定し、`show`で確認した短い`row-id`を使って対応内容か対応不要理由を記録するとき。\n対象と出力: 指定した表をロックして該当する行を更新する。保存済みの表から読み直した対応内容と対応不要理由のうち更新した方が、送信した本文（引き継いだ`再確認:`の行を含む）と一致するかを確かめる。有効な判定（`show --format=summary`が数える`atk review-table recheck`の判定）がある行は応答を変更できず、記録済みと同じ本文の場合だけ表を変更せず終了0とし、それ以外は表を変更せず非0で終了する。有効な判定でない`再確認:`の行は、記録する本文の末尾へ引き継ぐ。不一致では非0で終了し、差異の特定に必要な内容を標準エラーへ書く。特定できる行が無い場合と複数ある場合は失敗する。\n前提: 応答対象は`show`が出力した`row-id`で指定する。従来の`round`、`track`、`location`、`issue`による部分複合キー指定も互換の指定方法として利用できる。最新ラウンドの未応答指摘には、修正前に`--row-id`と`--decision-file`で採否を記録する。最終応答は`--response-file`か`--no-response-reason-file`の一方を指定する。判定前に記録済みの採否と応答を訂正する時は、`--decision-file`と訂正後の応答を同時に指定する。`--response-file`の本文は`違反を確認した規定:`・`類似見直し完了件数:`・`採用する修正範囲:`・`採用しない修正方針:`を、`--no-response-reason-file`の本文は`根拠の所在:`・`判断主体:`を、それぞれ行頭に置き、同じ行のラベルの後へ空でない内容を書く。新しい契約で登録したexec-reviewの指摘への`--response-file`には`検収結果:`も必要で、同じ行へ空でない内容を書く。旧行と対応不要理由には求めない。`類似見直し完了件数:`には確かめた箇所の件数を整数で書く。判断主体はメイン・レーン担当・統括・ユーザー・レビュー担当の1値を指定する。移管時は登録済みWIのファイル名を任意の`移管先:`へ1件書く。CLIは形式を検査し、登録確認は記録する担当が行う。ラベルの欠落・空値・重複、不正な判断主体と移管先は表を変更せず非0で終了する。各ラベルに書く内容は`agent-toolkit:atk-mode/references/review-record-response.md`「レビュー指摘管理表への応答」が定める。\n復元・後始末: 誤った更新は、判定の前なら同じコマンドで正しい値へ上書きする。判定の後に修正を変えた場合も表の応答は変えない。変えた修正は、次の再レビューが前回のレビューHEADからの修正差分として確かめる。",
        "epilog": "実行例:\n\n"
        "  atk review-table respond <レビュー指摘管理表の絶対パス> --row-id=<N> --decision-file=<採否原稿の絶対パス>\n"
        "  atk review-table respond <レビュー指摘管理表の絶対パス> --row-id=<N> --response-file=<応答原稿の絶対パス>"
        "\n\n実値の取得:\n\n  atk review-table show <レビュー指摘管理表の絶対パス>",
    },
    "atk review-table show": {
        "summary": "レビュー指摘管理表を表示する",
        "description": "レビュー指摘管理表を表示する。\n\n目的: レビュー指摘管理表を保存順に表示するか、指定ラウンドの件数を生成する。"
        "`--format`は`tsv`、`jsonl`、`summary`を受理する。\n"
        "利用場面: 指摘と対応の状況を確認し、レビュー返却の未解決件数を表から得るとき。\n"
        "対象と出力: 指定した表を読み取り、標準出力へ書く。"
        "tsvは`row-id`を先頭に付けた8フィールドの表示形式で保存済み7列を表示し、jsonlはrow-idと各列を持つJSON Lines。"
        "summaryはround・track・total_count・unanswered_count・answered_countを持つ1件のJSON。"
        "未応答にはresponseとno-response-reasonがともに空の行と、新しい契約で登録した指摘に対応内容はあるが空でない`検収結果:`がない行を数える。過去ラウンドの応答は含めない。"
        "指定roundと同じtrackの過去roundにも指摘がある場合、previous_findingsの各要素へroundとrow_idsを返す。"
        "history_commandは全ラウンドの指摘と応答を読む公開操作、repetition_guidanceは反復原因の判定先を示す。"
        "過去の件数と同じ完成条件であることだけでは同じ指摘と判定せず、違反規定と発生条件を比較する。"
        "同じtrackの過去roundに指摘がある場合、直前の指摘roundをrecheck_round、その中で有効な`atk review-table recheck`の判定が無い"
        "レビュー担当の指摘行をrecheck_pending_row_ids・recheck_pending_count、判定別の件数をrecheck_countsで返す。"
        "有効な判定は、recheck_roundより後で指定round以前に記録したものに限り、対応不十分・未対応は"
        "判定と同じroundへrecheckがその指摘から登録した行を指すものに限る。"
        "1行に複数の有効な判定があれば、最も新しいroundの保存順で最後の判定を使う。"
        "エージェント環境の長い出力は全量を保存し、保存先と行数を返す。表は変更しない。\n"
        "前提: --trackと--roundで行を限定できる。summaryは1以上の--roundが必須で、track省略時はexec-review。"
        "--row-id Nで保存順の既存識別子により1行を選び、--field decision、--field responseまたは--field no-response-reasonで対象の本文を取得できる。"
        "改行・日本語・引用符を保持し、保存JSONの加工を要しない。"
        "対象行が無い場合、summaryは各件数0のJSON、tsvとjsonlは空の出力で終了0となる。\n"
        "復元・後始末: 読み取りだけを行うため不要。",
        "epilog": "実行例:\n\n  atk review-table show <レビュー指摘管理表の絶対パス>",
    },
    "atk review-table recheck": {
        "summary": "前回の指摘への応答をレビュー担当が確かめた判定を記録する",
        "description": "前回の指摘への応答をレビュー担当が確かめた判定を記録する。\n\n"
        "目的: 再レビューで、前のラウンドの指摘1件ごとに、レビューイーの修正または対応不要理由を確かめた判定（完了・対応不十分・未対応）を表へ残す。"
        "\n利用場面: 再レビューを始めたレビュー担当が、直前の指摘ラウンドの各行を確かめたとき。"
        "\n対象と出力: 指定した表をロックし、指定行の応答のある列（対応内容か対応不要理由）の末尾へ"
        "`再確認: ラウンド<round> <判定>`の1行を追記して保存し、読み戻して確かめる。"
        "対応不十分・未対応では、`--issue-file`の本文の先頭へ`区分: 前回から残存`と`元の指摘: 行<指定行のrow-id>`の行を加えた指摘行を、"
        "指定行と同じtrack・指摘箇所・levelで現在のroundへ登録し、判定の行の末尾へ` 行<登録した行のrow-id>`を書く。"
        "現在のroundより前の行、担当の記録ではない行、応答済みの行だけを受け付け、それ以外は表を変更せず非0で終了する。"
        "\n前提: `--row-id`は`show`が出力した識別子、`--round`は現在の再レビューのラウンド番号（2以上で、現在のround以上）とする。"
        "現在のroundは、同じtrackの指摘の行と有効な判定（summaryが数える判定）の最大のroundである。"
        "判定の根拠は書かない。対応不十分・未対応では、`--issue-file`へ`類似見直し完了件数:`の行（整数だけ）と残る問題を書いた行を書き、区分と元の指摘の行は書かない。exec-reviewの差戻しでは同じ本文に空でない`検収:`も書く。"
        "完了では`--issue-file`を指定しない。未記録の行は`show --format=summary`のrecheck_pending_row_idsで確かめる。"
        "\n復元・後始末: 誤った判定は、同じ行へ同じroundで正しい判定を再実行して直す。判定の行は追記され、集計は後の行を使う。"
        "そのroundで登録した行が未応答なら、対応不十分・未対応では同じ行を書き換え、完了ではレビュー担当の撤回として対応不要理由を書く。"
        "登録した行が応答済みなら、記録し直しは表を変更せず非0で終了する。前のroundの判定は記録し直せない。別のroundの判定と応答の他の行は残る。",
        "epilog": "実行例:\n\n  atk review-table recheck <レビュー指摘管理表の絶対パス> --row-id=<N> --round=<round> --verdict=完了\n"
        "  atk review-table recheck <レビュー指摘管理表の絶対パス> --row-id=<N> --round=<round> --verdict=対応不十分 "
        "--issue-file=<未解決の指摘原稿の絶対パス>\n\n実値の取得:\n\n  atk review-table show <レビュー指摘管理表の絶対パス>",
    },
    "atk review-table validate": {
        "summary": "レビュー指摘管理表を検証する",
        "description": "レビュー指摘管理表を検証する。\n\n目的: レビュー指摘管理表の列数、複合キー、応答の充足を検証する。\n利用場面: レビューの収束を判定する前に、表の構造と未応答の行を確認するとき。\n対象と出力: 指定した表を読み取り、違反がある場合はその内容を標準エラーへ書いて非0の終了コードを返す。ファイルは変更しない。\n前提: `--allow-unanswered`を指定すると、未応答の行を許容して構造だけを検証する。\n復元・後始末: 読み取りだけを行うため不要。",
        "epilog": "実行例:\n\n  atk review-table validate <レビュー指摘管理表の絶対パス>",
    },
    "atk review-audit": {
        "summary": "自動レビューの未処置対象を取得し判定済みの識別子を記録する",
        "description": "自動レビューの未処置対象を取得し判定済みの識別子を記録する。\n\n目的: Copilot由来reviewとDependabotアラートの未処置対象を取得し、判定を確定したreview本文とアラートの識別子を対象リポジトリごとに記録する。\n利用場面: 監査前に対象を調べるとき、分類の確定後に識別子を記録するとき。\n対象と出力: GitHub APIと状態ディレクトリの`review-audit.json`を読み、markだけが記録を更新する。対象リポジトリの作業ツリーは変更しない。サブコマンドを指定しない場合は一覧を表示する。\n前提: リポジトリを`<owner>/<repo>`形式で指定する。\n復元・後始末: 記録が失われた場合は次回の監査が同じ分類を再導出する。",
        "epilog": "実行例:\n\n  atk review-audit pending --repo=ak110/dotfiles\n  atk review-audit mark --repo=ak110/dotfiles 123456789",
    },
    "atk review-audit list": {
        "summary": "判定済みの識別子を列挙する",
        "description": "判定済みの識別子を列挙する。\n\n目的: 指定したリポジトリについて記録済みの識別子を列挙する。任意の--revisionへ40桁16進SHAを指定すると、小文字へ正規化した同じ確認SHAで有効なDependabot記録と従来のCopilot記録を返す。review識別子を昇順で並べ、続けて`dependabot:<番号>`を番号の昇順で並べる。\n利用場面: 自動コードレビュー監査が、取得したreview本文から判定済みのものを除くとき。\n対象と出力: 状態ディレクトリの`review-audit.json`を読み取り、標準出力へ識別子を1件1行で書く。エージェント環境の長い出力は生成側が全量を保存して保存先と行数を返す。記録が無い場合は何も書かず終了コード0で終わる。ファイルは変更しない。\n前提: `--repo`へ`<owner>/<repo>`形式のリポジトリを指定する。\n復元・後始末: 読み取りだけを行うため不要。",
        "epilog": "実行例:\n\n  atk review-audit list --repo=ak110/dotfiles --revision aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    },
    "atk review-audit pending": {
        "summary": "未処置のCopilot review・未解決threadがあるPRと未判定のDependabotアラートを取得する",
        "description": "未処置のCopilot review・未解決threadがあるPRと未判定のDependabotアラートを取得する。\n\n目的: GitHub APIから未判定のCopilot由来reviewと未解決のCopilot由来review threadと、openで未判定のDependabotアラートを取得し、監査の起動要否を判定する。\n利用場面: process-wiの監査担当を起動する前、merge-prで対象PRを判定する前、またはatk wi process-loopの待機中確認。\n対象と出力: 未処置対象が0件の場合も含め、標準出力へreviews、threads、dependabot、各件数（counts.reviews・counts.threads・counts.dependabot）を持つJSONを1行で出力する。エージェント環境では量によらず生成元でJSONを保存し、保存先と件数・Dependabotの取得状態を表示する。監査担当にはその保存先を直接渡せる。dependabotはstatus（available・disabled・unauthorized）とalertsを持ち、openのアラートが1件以上ある取得成功時は、default_branchとrevisionに対象ブランチ名と固定SHAを返し、各アラートは番号、manifest_path、パッケージ、エコシステム、修正済みのバージョン（無い場合はnull）、判定区分categoryを持つ。categoryはマニフェストがGitHub APIの`default_branch`で指定されたbranchに実在しなければinaccurate（誤検知）、実在すればmanifest_presentとする。Dependabotアラート機能が無効なリポジトリはstatus=disabled、権限不足の403はstatus=unauthorizedと応答本文のmessageを出力し、いずれも件数0で終了コード0とする。その他の取得失敗、応答の不正とpagination未終了は非0で終了する。記録と対象リポジトリは変更しない。\n前提: `--repo`へ`<owner>/<repo>`形式のリポジトリを指定し、gh認証が有効であること。\n復元・後始末: 読み取りだけを行うため不要。",
        "epilog": "実行例:\n\n  atk review-audit pending --repo=ak110/dotfiles",
    },
    "atk review-audit mark": {
        "summary": "判定済みの識別子を記録する",
        "description": "判定済みの識別子を記録する。\n\n目的: 分類を確定したreviewとDependabotアラートの識別子を記録し、次回以降の判定対象から除く。\n利用場面: 自動コードレビュー監査が、是正済みまたは根拠付き対応不要と分類したreview本文と、判定したDependabotアラートを記録するとき。\n対象と出力: 状態ディレクトリの`review-audit.json`を排他更新し、今回指定した識別子だけを重複なく、`atk review-audit list`と同じ順で標準出力へ書く。任意の--revisionへ確認した40桁16進SHAを指定すると、小文字へ正規化してDependabot判定をその確認SHAに記録する。同じ確認SHAでpendingから除外し、GitHub APIのdefault_branchが指すブランチの更新後は再判定する。無revision形式も受理するが確認SHAの無いDependabot記録はpending除外に使わず、確認SHA付きの記録を壊さない。Copilotの日時記録は維持する。Dependabotアラートは`dependabot:<番号>`で記録し、reviewの識別子と区別する。\n前提: `--repo`へ`<owner>/<repo>`形式のリポジトリを、位置引数へreviewの正の整数の識別子または`dependabot:<番号>`を1件以上指定する。\n復元・後始末: 記録の削除手段は設けない。`review-audit.json`を削除すると全記録が失われ、次回の監査が全件を再判定する。",
        "epilog": "実行例:\n\n  atk review-audit mark --repo=ak110/dotfiles --revision aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa 123456789 dependabot:48",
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
for _command in ("atk plans checkout", "atk plans commit"):
    HELP[_command]["description"] += (
        f"\n計画の現行名: {_plan_locations.PLAN_NAME_FORMAT}。"
        "保存済み計画は`private-notes/plans/`相対またはそのroot配下の絶対パスで指定できる。"
    )
HELP["atk plans commit"]["description"] += "作業中の計画は`~/.claude/plans`直下の名前またはそのroot配下の絶対パスで指定できる。"
HELP["atk plans checkout"]["description"] = HELP["atk plans checkout"]["description"].replace(
    "PLAN_FILEは`private-notes/plans/`からの相対パスで指定する。",
    "PLAN_FILEは`private-notes/plans/`相対またはそのroot配下の絶対パスで指定する。",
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
