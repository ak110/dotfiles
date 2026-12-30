"""argparseは追加設定がなければ前者だけを設定でき、各コマンドの`--help`が自分の目的、対象、前提、後始末を示さない状態を
許すため、登録する際に双方を要求する。 pyfltr: allow-comment(判断の理由)

ヘルプの文章は、別々の文を直した並行の変更が競合しないよう、1文か1改行ごとに1行で書く。 pyfltr: allow-comment(判断の理由)
"""

from __future__ import annotations

import argparse
import sys
import textwrap
import typing
from collections.abc import Callable, Sequence
from typing import Any

from agent_toolkit._atk import outcome as _outcome
from agent_toolkit._atk.help_agents import AGENTS_HELP
from agent_toolkit._atk.help_config import CONFIG_HELP
from agent_toolkit._atk.help_process_loop import PROCESS_LOOP_HELP
from agent_toolkit._atk.help_reviews import REVIEWS_HELP
from agent_toolkit._atk.help_wi import WI_HELP
from agent_toolkit._atk.help_wi_attachments import WI_ATTACHMENTS_HELP
from agent_toolkit._atk.help_worktrees import REVIEWED_HEAD_RULE as REVIEWED_HEAD_RULE
from agent_toolkit._atk.help_worktrees import WORKTREES_HELP
from agent_toolkit._common import skill_modes

ROOT_DESCRIPTION = (
    "WI、レビューの記録、委譲を操作する。"
    "サブコマンドを省略するとこの一覧を表示する。\n\n"
    "エージェント環境では標準出力と標準エラーの合計が49152バイト（UTF-8）を超える場合、大きい方の全量を保存し、保存先と行数を表示する。"
    "もう一方も単独で上限を超えれば保存する。"
    "保存先は絶対パスで、最終更新から7日で削除される。\n"
    "一括のwi show（本文）、run-script session-review-evidenceの--user-events、review-audit pendingは短い結果も保存する。"
    "Claude Codeでパイプへつないだ出力は保存せず、後段へ全文を渡す。\n"
    "agents waitの標準出力は直接表示する。"
    "引数の誤りは標準エラーに出し、終了コード2を返す。\n\n"
    "保存の方法を決めた理由: https://github.com/ak110/dotfiles/blob/master/docs/development/design-cli.md#長い出力の自動保存"
)
ROOT_EPILOG = (
    "引数やオプションは `atk <サブコマンド> --help` で確認する。\n"
    "保存先が表示された場合は、必要な範囲をファイルから読む。\n\n"
    "実行例:\n\n"
    "  atk wi list\n"
    "  atk config show\n\n"
    "目的から操作を探す（ここでは実行しない）:\n"
    "  利用枠を確かめる: atk config usage --help\n"
    "  次のリリースに入るAWIと依存先も含めて選べる件数を調べる: atk wi process-loop snapshot --help\n"
    "  process-loopが動いている場所を調べる: atk wi process-loop status --help\n"
    "  process-loopのサービス状態と直近ログを調べる: atk wi process-loop logs --help\n"
    "  結果・通知を待つ:\n"
    "    通常の委譲元は atk agents wait --help。"
    "atk agents list・showは状態の照会で、結果は受け取らない。\n"
    "    process-loopのオーケストレーターはスーパーバイザーの伝言を受け取る。"
    "atk agents waitは使わない。\n"
    "    レーン担当が自分の委譲先を待つ場合は通常の委譲元と同じ。\n"
    "  レーンを作る: atk lane create --help で入力を調べる。"
    "process-loopのオーケストレーターは\n"
    "    atk lane create … で作る。"
    "process-wiのレーン準備は\n"
    "    agent-toolkit:process-wi を参照。"
    "レーン担当や通常の委譲元というだけでは作成役にならない。\n"
    "  レーンの仕上がりを渡す: atk lane submit --help。"
    "実行レビューを収束させたレーン担当が、許可を待たずに\n"
    "    実行する。"
    "オーケストレーター・通常の委譲元は担当に代わって実行しない。\n\n"
    "役割の定義: agent-toolkit:process-loop、agent-toolkit:delegate/roles/exec.subagent.md、\n"
    "通常の委譲は agent-toolkit:delegate。"
    "この一覧にない操作も各サブコマンドのヘルプで探せる。"
    "登録・認可・対象の状態は実行環境で確認する。\n"
)

HELP: dict[str, dict[str, str]] = {
    **AGENTS_HELP,
    **CONFIG_HELP,
    **PROCESS_LOOP_HELP,
    **REVIEWS_HELP,
    **WI_HELP,
    **WI_ATTACHMENTS_HELP,
    **WORKTREES_HELP,
    "atk ops": {
        "summary": "サービスのログを前回の点検位置から調べる",
        "description": (
            "サービスのログを点検する。\n\n"
            "目的: 稼働中の異常を早期に見つける。\n"
            "利用場面: process-loopか手動での点検。\n"
            "対象と出力: 自ホストとops_sourcesのログを初回は24時間分、次からは増分だけ読み、異常候補をJSONで返す。"
            "statusがokなら読取成功で、異常の有無はcandidatesで分かる。"
            "読取失敗は終了1で、失敗元は前の位置から再試行する。\n"
            "前提: ops_sourcesには読み取り専用のコマンドだけを登録する。\n"
            "復元・後始末: 状態ディレクトリのoperations.jsonに位置を記録する。"
            "WIは変更しない。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk ops check\n"
            "  atk serve logs --since today --priority err\n"
            "  atk wi process-loop logs --since today --priority err"
        ),
    },
    "atk info": {
        "summary": "実行環境とプラグインの位置・バージョンを表示する",
        "description": (
            "実行環境とプラグインの位置・バージョンを表示する。\n\n"
            "目的: atkが参照する実行環境を診断する。\n"
            "利用場面: 起動したディレクトリ、プラグインのバージョンまたは設定の所在を確かめるとき。\n"
            "対象と出力: 現在ディレクトリ、実行ファイル、プラグインルートとバージョン、設定ファイルと状態ディレクトリの所在を標準出力へ書く。\n"
            "前提: なし。\n"
            "復元・後始末: 読み取り専用のため不要。"
        ),
        "epilog": "実行例:\n\n  atk info",
    },
    "atk status": {
        "summary": "リポジトリ横断の進行と要対応を表示する",
        "description": (
            "リポジトリ横断の進行と要対応を表示する。\n\n"
            "目的: WI・レーン・委譲・公開と共有検証枠を一度に照会する。\n"
            "利用場面: 担当なしや停滞、公開中と稼働中のバージョンの差を確かめるとき。\n"
            "対象と出力: エージェント環境か`--json`の指定時はJSON、人は要約。"
            "取得できない範囲は未確認に分ける。"
            "リポジトリとブランチごとに、WIの区分の件数とレーン数（使用中N/上限M（担当が動作中・担当停止・回収待ち））を、`atk wi process-loop status`・`snapshot`・`candidates`と同じ形で示す（atk serveのWI一覧とprocess-loop画面は、未着手・待ち・処理中の3つで数える）。\n"
            "前提: 既定はローカル読取のみ。"
            "`--pull`を指定した場合だけprivate-notesを同期する。\n"
            "復元・後始末: 既定では作業状態を変えない。"
            "`--pull`のときは、同期に加えて所有を照合する。"
            "所有者の終了を確かめた処理中の項目はinboxへ戻し、添付`history.md`に経緯を追記してprivate-notesにコミット・プッシュする。"
        ),
        "epilog": "実行例:\n\n  atk status\n  atk status --target-repo github.com/owner/repo",
    },
    "atk setup-project": {
        "summary": "プロジェクトの指示ファイルを移行し共有スキルをリンクする",
        "description": (
            "プロジェクトの指示ファイルを移行し共有スキルをリンクする。\n\n"
            "目的: Claude CodeとCodexが同じプロジェクト規範とスキルを読めるようにする。\n"
            "利用場面: プロジェクトの指示ファイルをAGENTS.mdへ統一するとき。\n"
            "対象と出力: 現在ディレクトリの指示を移行し、共有スキルのリンクを作成する。"
            "cleanでは配置済みリンクと、以前に複製した規範（`.claude/rules/agent-toolkit/`・`.claude/rules/agent-basics/`）を削除する。\n"
            "前提: 予期しない指示ファイルとリンク先は変更せず失敗する。\n"
            "復元・後始末: cleanで共有リンクと複製済み規範を削除できる。"
            "移行した指示ファイルはGit履歴から復元できる。"
        ),
        "epilog": "実行例:\n\n  atk setup-project\n  atk setup-project --clean",
    },
    "atk serve": {
        "summary": "WI・レビューの記録・セッションのWebサーバーを起動・停止しログを表示する",
        "description": (
            "WI・レビューの記録・セッションのWebサーバーを起動・停止しログを表示する。\n\n"
            "目的: ワークアイテム、レビューの記録、セッションをブラウザーから扱うWebサーバーを起動し、運用ログを参照する。\n"
            "利用場面: ユーザーがAWIの投入、編集、採否、レビューの記録とセッションの閲覧をブラウザーで行うとき、または障害を調査するとき。\n"
            "対象と出力: 通常は指定したホストとポートで待機し、private-notesを読み書きする。"
            "`start`と`stop`は、画面を出さないサービスを起動・停止する（LinuxのsystemdとWindows。先に`atk config set serve_service true`を実行し、Linuxでは続けて`update-dotfiles`を実行する）。"
            "`stop`は、次の`start`かPCの起動（Windowsではログオン）まで続き、`update-dotfiles`も起動し直さない。\n"
            "`logs`は直近100行を表示し、`--follow`では追従する。"
            "systemdのあるLinuxではuser serviceのジャーナルを、それ以外（Windowsなど）では`atk serve`が保存したファイルを読む。\n"
            "`versions`は、公開したコミットと動いているサービスのバージョンを照合して表示する。\n"
            "前提: 待受のホストとポートは、オプション、環境変数`AGENT_TOOLKIT_SERVE_HOST`と`AGENT_TOOLKIT_SERVE_PORT`、`atk config`の`serve_host`・`serve_port`の順に解決する。"
            "参照元も`atk config`の`serve_*`キーで指定する。"
            "dotfilesの作業ツリーから起動すると、`update-dotfiles`が公開した配布物へ移って動く。"
            "作業ツリーのコードで動かす時は`--launched-code`を付ける。\n"
            "復元・後始末: 端末で起動した分はCtrl+C、サービスは`atk serve stop`で止める。"
            "ブラウザーから行った変更はprivate-notesへコミットする。"
        ),
        "epilog": "実行例:\n\n  atk serve --port=28766\n  agent-toolkit/scripts/atk serve --launched-code  # 作業ツリーのコードでの試走\n  atk serve start\n  atk serve stop\n  atk serve logs --follow\n  atk serve versions",
    },
    "atk weekly": {
        "summary": "週次の作業を実行し、OSのスケジューラへ定期確認を登録する",
        "description": (
            "Claudeの週間上限に連動する週次作業を実行し、OSのスケジューラへ定期確認を登録する。\n\n"
            "目的: 有効な週次作業をClaudeの週間上限のリセットから12時間後に始まる1週間ごとに1回だけ実行する。\n"
            "利用場面: `run`は`atk serve`の定期の判定とOSのスケジューラが呼ぶ。"
            "動かす端末で`atk serve`を常駐させない時は、その端末で`install`を実行して定時起動を登録し、不要になれば`uninstall`で解除する。\n"
            "動かす端末: 公開担当の端末だけで動く。登録がなければ、それぞれの端末で動く。ほかの端末の`run`は、担当の端末を示して終わる。\n"
            "対象と出力: `run`は最新の回で結果のUWIが未保存の作業のうち、全端末共通の設定（`weekly_*_auto_start`）が`true`のもの（メタ分析、外部情報の調査、設計の点検、指示の削減の試行）を前景で1件ずつ`atk run-skill`の経路で実行する。"
            "リセットを確認できない間は自動起動を見送って終了コード1を返し、1日以上続けばUWIで1回だけ知らせる。"
            "確認できた場合、到来済みの回のうち最新の1回だけが対象になる。"
            "`install`はLinuxでは`atk-weekly.service`と`atk-weekly.timer`をsystemdのユーザー設定へ書いて有効にし、Windowsではタスクスケジューラへ`agent-toolkit-weekly`を登録し、15分ごとに週次の起動条件を確かめる。"
            "以前の登録は`install`の再実行で更新する。\n"
            "前提: `install`はPATHのうちプラグインの一時配置以外の`atk`か、`--atk-command`の絶対パスを登録する。"
            "Linuxの登録は`install`を実行した時のPATHを固定する。\n"
            "復元・後始末: `uninstall`で登録を解除する。"
            "`run`の実行記録は状態ディレクトリの`session-review/weekly/`に残る。"
        ),
        "epilog": "実行例:\n\n  atk weekly run\n  atk weekly install\n  atk weekly uninstall",
    },
    "atk run-script": {
        "summary": "登録済みの補助スクリプトを実行する",
        "description": (
            "登録済みの補助スクリプトを実行し、その終了コードを返す。\n"
            "登録名はSCRIPTの説明を参照。"
            "引数は--の後に置く。"
            "各スクリプトの引数は `atk run-script SCRIPT -- --help` で確認する。\n\n"
            "エージェント環境での出力保存は `atk --help` を参照。\n"
            "session-review-evidenceの--user-eventsは短い出力も保存し、発話の位置と冒頭を表示する。\n"
            "--grepと--tool-callsは、長い出力を保存したときだけ一致一覧を表示する（--summary-onlyと--fixed-stringを除く）。\n"
            "一覧に載らない発話や一致は保存先から読む。"
        ),
        "epilog": "実行例:\n\n  atk run-script session-review-prepare -- --help",
    },
    "atk run-skill": {
        "summary": "定期実行から任意のスキルを自律モードで1回実行する",
        "description": (
            "定期実行から任意のスキルを自律モードで1回実行する。\n\n"
            "目的: cron、systemd timer、Windowsのタスクスケジューラーなど端末を持たない定期実行から、指定した対象リポジトリで指定したスキルを自律モードの最上位セッションとして1回実行する。\n"
            "利用場面: ログの点検など、ユーザーが定期的に任せたいスキルをcronの1行から起動するとき。\n"
            "対象と出力: `orchestrate_models`の候補列から可用な候補を選び（Claudeは利用可能なオーケストレーター接続への切替を先に試し、代替がない場合の利用上限の待機はエンジン別設定に従う）、Claudeは`claude -p`、Codexは`codex exec`で対象リポジトリの作業ツリーのルートから起動する。"
            "--work-dirで実行cwdを指定した場合は--target-repoに報告先リポジトリURLも受理する。"
            "review-session batch（--args batch agent-toolkit:review-session）はアカウント共通排他・非活動対象の固定・対象別準備・報告用UWIのコミット後の範囲確定を済ませ、対象0件ではモデルを起動しない。"
            "報告先は対象最多のリポジトリ、全対象不明なら実行プラグインの配布元とする。"
            "セッションは結果を報告用UWIへ保存し、判断が要る対応は事前承認型UWIへ回す。"
            "これらのUWIは`source`が`run-skill`、`scope`がスキル名とモードの組（通常起動はスキル名）となり、回答すると同じ対象リポジトリと同じスキルの次回の実行が取り込む。"
            "実行ごとに`atk config get state_dir`が示す状態ディレクトリの`run-skill/`へログを1件作成し、採用した候補、Claudeのセッション識別子、セッションの標準出力と標準エラーおよび終了状態を保存する。"
            "標準エラーが端末の場合はログ作成直後に絶対パス、取得直後に子の識別子、実行中にassistantの発言とツール呼出の要約を標準エラーへ表示し、同じログに保存する。"
            "標準出力だけのリダイレクトでも表示し、端末のない起動では追加表示しない。"
            "思考と生JSON全体は端末に表示しない。"
            "セッションが正常終了したら標準出力へログの絶対パスを含む成功行を1行書く。\n"
            "再開: `atk run-skill --resume <RUN_ID>`で、ログの「実行識別子」を指定する。"
            "元のセッション・実行ID・報告先・バッチの準備範囲・残時間を引き継ぎ、同じログへ追記する。"
            "再開時はスキル・対象・cwd・引数・タイムアウトを変更しない。"
            "完了済み実行は再起動しない。\n"
            "終了コード: 0は正常終了。"
            "1は同じ対象リポジトリと同じスキル・モードの実行が進行中のため起動しなかった場合、振り返りの起動を保留した場合、セッションを起動できなかった場合。"
            "86は利用上限で中断し、`--resume`で再開できる場合。"
            "124は`--timeout`を超えたためセッションと子孫を終了させた場合。"
            "それ以外の値はセッションの異常終了の終了コード（シグナルによる終了は128＋シグナル番号）と、全候補の可用性判定の失敗で最後の候補が返した終了コード。"
            "2は引数と、`orchestrate_models`の設定の書式の誤り。\n"
            "前提: 定期実行の環境変数`PATH`に`atk`・`claude`・`codex`の実行ファイルの場所を含めること。\n"
            "復元・後始末: 未完了の実行入力とログは保持する。"
            "完了済みの再開記録とログは、最終更新から30日経過後の実行開始時に回収する。"
            "ロックは実行の終了時に解放する。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk run-skill --target-repo <リポジトリの絶対パス> my-skill\n"
            f"  atk run-skill --args '対象: web' --timeout 7200 {skill_modes.PROCESS_WI}\n\n"
            "cronへ登録する例（標準出力を破棄し、標準エラーをcronのメール通知へ渡す）:\n\n"
            "  PATH=<atkが見つかるPATH>\n"
            "  0 3 */3 * * atk run-skill --target-repo <リポジトリの絶対パス> my-skill >/dev/null"
        ),
    },
}

HELP["atk config list"] = dict(HELP["atk config show"])
_STATE_CHANGE_RESULT_LINE = f"状態変更が成立した実行は標準出力の1行目へ`{_outcome.SUCCESS_PREFIX}`で始まる行を書く。"
_VALUE_OUTPUT_RESULT_LINE = "成功結果は標準出力の値と構造化データで返す。"
_FAILURE_RESULT_LINE = f"非0で終了する実行は標準エラーへ`{_outcome.FAILURE_PREFIX}`で始まる行を書く。"
_READ_ONLY_RESULT_LINE = "成功行は書かない。"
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


def with_read_only_result(description: str, *, non_failure: str) -> str:
    return _with_result_line(
        description, f"成功行は書かない。{non_failure}は失敗ではない。失敗時は標準エラーへ`失敗: `で始まる行を書く。"
    )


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
    *((command, _READ_ONLY_RESULT_LINE) for command in _outcome.READ_ONLY_COMMANDS - {"atk agents wait"}),
):
    _nonzero = _outcome.NONZERO_RESULT_HELP.get(_command)
    _result_line = _outcome.SUCCESS_RESULT_HELP.get(_command, _result_line)
    _result_line += _nonzero + _ARGUMENT_ERROR if _nonzero else _FAILURE_RESULT_LINE
    HELP[_command]["description"] = _with_result_line(HELP[_command]["description"], _result_line)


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
    "atk wi return-to-inbox": ("--cooldown-until", "--cooldown-reason", "--recheck", "--wait-release"),
}
_FORM_WIDTH = 150


def _argument_text(action: argparse.Action, *, grouped: bool = False) -> str:
    choices = [str(value) for value in action.choices or ()]
    name = action.metavar or ("|".join(choices) if 0 < len(choices) <= 4 else action.dest.upper())
    name = name if isinstance(name, str) else " ".join(name)
    if not action.option_strings:
        if grouped:
            return f"<{name}>"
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
    exclusive = [action for group in grouped for action in group]
    parts = [_argument_text(action) for action in shown if not action.option_strings and action not in exclusive]
    parts += ["(" + " | ".join(_argument_text(action, grouped=True) for action in group) + ")" for group in grouped if group]
    parts += [_argument_text(action) for action in shown if action.option_strings and action.required]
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
    "compact_conversation",
    "apply_runtime_changes",
)


class GuidedSubcommandParser(argparse.ArgumentParser):
    """受理しない引数を拒否する時に、そのサブコマンドが受理する形式を示す。

    argparseの標準ではサブパーサーが解釈できない引数をトップレベルの`parse_args`が報告し、
    トップレベルのusageだけが出て、拒否したサブコマンドが受理するオプションが出力に入らない。
    pyfltr: allow-comment(判断の理由)
    """

    legacy_positional: tuple[str, Callable[[str], str | None]] | None = None
    """ヘルプに載せない旧形式の位置引数の保存先と、受理する値の変換（受理しなければNone）。 pyfltr: allow-comment(判断の理由)"""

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
        if remaining and self.legacy_positional is not None:
            dest, accept = self.legacy_positional
            if (value := accept(remaining[0])) is not None:
                setattr(parsed, dest, value)
                remaining = remaining[1:]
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


class _ShowVersion(argparse.Action):
    @typing.override
    def __call__(self, parser: argparse.ArgumentParser, *_args: object, **_kwargs: object) -> typing.NoReturn:
        from agent_toolkit._atk import info  # noqa: PLC0415

        print(info.version_text())
        parser.exit()


def create_root_parser(prog: str, *, description: str, epilog: str) -> argparse.ArgumentParser:
    parser = _configure_parser(
        argparse.ArgumentParser(
            prog=prog,
            description=description,
            epilog=epilog,
            formatter_class=JapaneseHelpFormatter,
            add_help=False,
        )
    )
    parser.add_argument("--version", action=_ShowVersion, nargs=0, help="実行中のプラグインのバージョンを表示して終了する")
    return parser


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
