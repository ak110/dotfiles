from __future__ import annotations

import logging
from typing import Literal

from agent_toolkit._common.message_format import AUTO_INSERTED_ELEMENT, auto_message

_LOG = logging.getLogger("agent-toolkit.agents-server.mcp")


_NORMATIVE_ELEMENT = AUTO_INSERTED_ELEMENT


_NORMATIVE_SOURCE = "agents-server"


KIND_MCP_INSTRUCTIONS = "mcp-instructions"


KIND_MCP_TOOL = "mcp-tool"


_KIND_MCP_PARAMETER = "mcp-parameter"


def schema_text(body: str, *, kind: str) -> str:
    return auto_message(body, source=_NORMATIVE_SOURCE, kind=kind)


def parameter_description(body: str) -> str:
    return schema_text(body, kind=_KIND_MCP_PARAMETER)


def shell_prompt(command: str, summary_policy: str) -> str:
    return f"次のコマンドを実行し、結果を報告せよ。\n\n実行するコマンド:\n{command}\n\n要約方針:\n{summary_policy}"


SEND_MESSAGE_DESCRIPTION = """実行中turnへ追加指示を送り、終了済みの担当には継続または引き継ぎを案内する。

自由文はprompt、宣言された定型指示はinstructionと必要なextra_paramsで渡す。定型指示にはsupplementを添えられる。
入力形式が不成立の場合は配送せず、next_actionに同じsessionへの再実行形と、確認できた役割宣言の候補を返す。

`timeout`の省略時は270秒を待機上限とする。待つのは継続要求の配送結果が確定するまでとする。委譲先の応答生成の完了は待たない。
保持中の終了済み担当への追送が起動枠を待つ間に上限に達した場合は、未配送なので同じ指示を再送できる。
MCP接続が維持されていれば、管理サービスの生存確認に応答がなくても、同じ追送の応答が期限内に戻ればその結果を返す。
未確定なら同じ指示を再送せず、`atk agents show <session_id>`で宛先・所有・稼働状態を確かめる。
読取権限のある受信側のセッション記録で、宛先、送信時刻、agents_serverの配送ブロック内の本文が一意に一致する場合だけ到着と判定する。
Codexでは`input_text`の最初の `<atk-auto source="agents-server" kind="delivery">` から最後の `</atk-auto>` の内側を使う。
定型指示の照合は`instruction`だけでなく`extra_params`や`supplement`も含める。
組み立て方は`agent-toolkit:delegate/references/delegation-waiting.md`の「追送の配送が未確定の場合」を参照する。
ブロック外の引用や部分一致、区別できない同文の複数送信、記録の未発見は不明のままとする。
Claude・Codexの実行中turnには指示を加える。
Antigravityでは実行中turnを型付きで中断し、直前の結果を保持して同じsessionの新しいturnを開始する。
OpenCodeでは実行中turnへ配送しない。`atk agents wait`で終了を観測して同じsessionへ`send_message`を再送する。
同じ仕事の継続では、結果回収を前提にせず同じsessionのreplyを開始する。完了した担当へ別の仕事を割り当てる場合は`new_assignment=true`を指定する。
子session・背景taskの完了待ちの保留中には待機対象を引き継いで新しいturnを開始し、古い待機表明を結果として返さない。
保持期限を過ぎた場合と、sessionを所有する実行主体が終了している場合も、保持済みの最小状態から会話を暗黙に再開する。
応答は`delivery`・担当名`label`と、識別できる場合は`root_session_id`を含む。
`label`は起動時に確定した値であり、送信前に意図した担当へ配送したかを確かめる比較に使う。
担当名を記録していない旧形式の登録簿から再開した場合は空文字列を返す。
終了済みsessionの未回収の終了時の結果を消費して新しいturnを開始した場合は、
その結果を`previous_result`（`status`・`agent_message`と、ある場合は`error`）で返す。
消費した結果は`atk agents wait`で受領できないため、委譲元は同じ応答から受け取る。
回収済みの結果は含めない。別の回収や保存と競合した場合も追送の配送状態だけを返し、未回収の結果は`atk agents wait`に残す。
`delivery`の値は次のとおりである。
`steered`は実行中turnの配送キューへ指示を投入したことだけを示し、委譲先が読んだことは示さない。
委譲先が単一の長時間コマンドを実行している間はturnの区切りに達しないため、指示はキューに残る。
`show`が返す活動の変化は稼働の観測であり、追送の到着や既読を示さない。
`reply_started`は終了済みまたは完了待ちで保留中のsessionで新しいturnを開始したことを示す。
`reply_handoff_required`は前任に未配送で、新規割当や優先候補への復帰のために`handoff_from`で後任を起動する必要があることを示す。
指示を保持し、後任の起動結果と実候補を確かめてから継続可能な後任へ一度だけ送る。
`reply_failed`は新しいturnを開始できなかったこと、`reply_ambiguous`は開始の成否を確定できなかったことを示し、
いずれも`atk agents wait`で状態を確認してから次の操作を選ぶ。
`reply_duplicate`は同じ`delivery_id`の指示を受理済みのため配送しなかったことを示す。
受理を確定できなかった`delivery_id`の再送は配送せず`reply_ambiguous`を返し、記録が変わらない限り同じ応答が続く。
既知の`delivery_id`には続行の可否や後任の要否より先に記録で答え、`reply_handoff_required`を返さない。
実行中の担当への訂正は保持したengine・model・effortで継続する。
終了した役割のモデルが現在の工程の候補外でも、同じWIの同じ役割へのユーザー指定に一致すれば配送する。
どちらにも一致しなければ配送せず、`handoff_from`による引き継ぎを案内する。
相対effort操作を受理した会話は、その変更を次turnから使う。
採用済みのengineが実際に利用不能で継続できない場合は、backendが返す理由に従って回復手段を選ぶ。
保持済みsessionを失って継続できない場合は`unknown session: <session_id>`を返す。
"""


SEND_MESSAGE_PROMPT_DESCRIPTION = parameter_description(
    "委譲先へ渡す追加指示または次のturnの依頼本文。実行中turnへは訂正として、終了済みsessionへは新しい依頼として届く。"
    "instructionと排他的に指定する。委譲先が他から得られない情報だけを書き、役割文書や既に渡した資料の手順は再掲しない。"
)

SEND_MESSAGE_TIMEOUT_DESCRIPTION = parameter_description(
    "継続要求の配送結果が確定するまでの待機上限秒数。省略時は270秒。委譲先の応答生成の完了は待たない。0以下は受理しない。"
    "配送が未確定なら再送せず、応答の案内に従って確認する。"
)

SEND_MESSAGE_INSTRUCTION_DESCRIPTION = parameter_description(
    "役割文書が宣言する定型継続指示。extra_paramsと組み合わせ、promptと排他的に指定する。任意の説明はsupplementに置く。"
    "指示名は委譲元向け文書の入力契約か`delegation-prompt`の`kind=inputs`で確認する。"
)

SEND_MESSAGE_DELIVERY_ID_DESCRIPTION = parameter_description(
    "再送しても一度だけ届けるための呼出元の配送ID。配送の前に予約として記録し、受理で確定する。"
    "同じIDの再送は配送せず、受理済みならdelivery=reply_duplicate、受理を確定できなかったならreply_ambiguousを返す。"
    "既知のIDには後任の要否より先に答えるため、同じIDの再送は受理の照会に使える。"
)

SEND_MESSAGE_EXTRA_PARAMS_DESCRIPTION = parameter_description(
    'instructionの宣言済み入力だけを渡す。例: instruction=再レビューせよ、extra_params={"round":"2"}。'
    "入力名は委譲元向け文書の入力契約か`delegation-prompt`の`kind=inputs`で確認する。"
)

SEND_MESSAGE_MESSAGE_DESCRIPTION = parameter_description(
    "promptの別名。send_to_userのmessageと同じ名前で本文を渡す取り違えを受け付けるためにあり、promptと同時には指定しない。"
)

SEND_MESSAGE_CONTRACT_CHANGES_DESCRIPTION = parameter_description(
    "作業契約に残す実際の要求変更だけを指定する。現在の依頼に一意にある原文をキー、"
    "新しい文を値とする。値が空なら取消、キーが空なら追加。状況照会では省略する。"
    "追送本文でも同じ変更を伝える。配送に失敗した場合は契約を変更しない。"
)


StartMode = Literal["task", "delegate", "explore", "write", "shell"]
"""`start`の`mode`が受理する値。`tool_names.START_MODES`と同じ集合を保つ。"""


CWD_DESCRIPTION = parameter_description(
    "通常起動の全modeで必須。handoff_from指定時は、前任と別の作業ディレクトリで続ける場合だけ渡す。委譲先の作業ディレクトリで、shellではコマンドを実行するディレクトリとなる。既存ディレクトリの絶対パスを渡す。"
)


WRITE_USE_POLICY = (
    "`write`は対象の日本語文面の書き直しに使い、対象外はユーザー指定時だけ使う。"
    "対象は agent-toolkit:delegate/references/model-settings.md「工程別モデル設定」の手順3。"
)


HANDOFF_MODEL_INPUTS = (
    "前任の役割設定内の候補列と記録済みのユーザー指定は、変更しない限り引き継ぐ。"
    "工程が不明な自由本文の直接指定から続ける場合などは、工程名か設定内の候補を`model_type`へ明示する。"
    "新たなユーザー指定は`model_override=user_instruction`を添える。" + WRITE_USE_POLICY
)


HANDOFF_FROM_DESCRIPTION = parameter_description(
    "終了した前任のsession_id。model_typeに後任の工程名かその設定済み候補を指定できる。候補外にはmodel_overrideも渡す。"
    "前任の作業ディレクトリが無い時や別の場所で続ける時は、存在するディレクトリの絶対パスをcwdへ渡す（省略時は前任のcwd）。"
    "前任のユーザー指定のモデルを続ける場合はmodel_typeを省略できる。用途・cwd・label・起動本文と進捗を復元して後任を起動する。"
    "可用性失敗の前任候補は保持期限にかかわらず除外する。実行中の前任は終了を待つかkillしてから指定する。"
    "応答のsession_idは後任であり、atk agents waitの待機対象になる。"
    "復元したcwdとmodel_typeも応答へ返す。"
)


MODE_DESCRIPTION = parameter_description(
    "通常起動の入力と起動条件を選ぶ。modeを省き、役割文書なしでpromptとwhole_contract_pathを渡すと`delegate`、"
    "それ以外は`task`。handoff_from指定時は省略する。"
    "`task`は`<役割名>.subagent.md`の定型作業、`delegate`は自由本文の委譲、`explore`は読み取り専用の調査とレビュー、"
    "`write`は確定済みの文章起草と小規模な定型書込、`shell`はコマンドの実行と結果の要約。"
    "modeごとの必須・禁止の入力は各引数の説明に従い、欠落と混在は委譲先を起動せずに拒否する。\n"
    "task: 手順、権限、検証方法、返却形式は`<役割名>.subagent.md`が定め、サーバーが起動設定・必須入力・宣言外入力を検査する。"
    "task・delegate・explore・writeでは、正常な返却の標識、待機表明、または有効な続行不能の2行を検査する。"
    "形式違反は同じsessionへ1回だけ自動継続し、再違反や継続の配送失敗では元の返却本文と"
    "error.resultContract・error.nextActionを公開する。taskとexploreは有効な続行不能も同じ枠で一度再確認する。"
    "shellは終了コードと出力を返すため、この構造検査の対象外。\n"
    "delegate: 委譲先向けの共通の手順を配送する通常起動。\n"
    "explore・write・shell: 軽量起動。委譲先へ届くのは依頼本文（shellではコマンドと要約方針）と、"
    "委譲先であることの通知、委譲先の硬い制約、modeの役割、返却の決まりだけで、委譲先向けの共通の手順は届かない。"
    "ClaudeとCodexの委譲先は作業ディレクトリのプロジェクト規範（`AGENTS.md`など）も読み込まず、"
    "スキルを使える保証も無い（Claude Codeの委譲先ではスキルを起動できない）。\n"
    "explore: 単一対象の結論と根拠を返す読取調査。複数の独立した対象の網羅や長い記録の分類は`delegate`へ渡す。"
    "依頼には対象・完了の条件・根拠を示す。長い出力は対象や範囲を分けて取り直し、未確認を完了として返さない。"
    "対象成果物・委譲入力・ユーザーデータを作成・変更・削除せず、成果ファイルも出力しない。"
    "読取ツールが管理するキャッシュ・状態・保存出力はこの対象外。"
    "読取手段（Gitの読取照会、rg・find、ファイル読取、読取MCP）で調べ、環境作成・権限拡大・再委譲はしない。"
    "許可された代替手段を試しても外部の前提が足りない単位だけ、その手段・結果・再開条件を返す。"
    "委譲元のコンテキストへは結果の要約だけが入る。\n"
    "write: 委譲先はファイルの読取・検索・作成・編集だけを行う。\n"
    "shell: 読み取り専用の制約は課さないため、対象を変更するコマンドも実行する。"
    "委譲元のコンテキストへは終了状態と要約だけが入る。"
)


SUBAGENT_MD_PATH_DESCRIPTION = parameter_description(
    "taskで必須、他のmodeでは指定しない。委譲先の手順と返却契約を保持する`<役割名>.subagent.md`の役割名（例: `add-wi`）。"
    "役割名はサーバー自身のplugin rootの`<役割名>.subagent.md`へ解決する。"
    "別のplugin rootの文書を指定する場合はagent-toolkitの`<役割名>.subagent.md`の絶対パスを渡す。"
)


EXTRA_PARAMS_DESCRIPTION = parameter_description(
    "taskだけで受理し、他のmodeでは指定しない。省略時は入力なしとして扱う。"
    "役割文書が宣言する入力名をキー、実行時の値を文字列で渡す。"
    "入力名は委譲元向け文書の入力契約か`delegation-prompt`の`kind=inputs`で確認する。"
    "サーバーが宣言された入力名と必須値を確認し、必須入力の欠落と宣言外の入力名を含む場合は委譲先を起動しない。"
    "待機と再開の方針はサーバーが委譲先へ配送する。"
    "必須入力の`引き継ぎ記録先`を省略した場合は、サーバーが委譲元のセッションのmanaged-tempの直下に`（新規）`の記録先を用意し、"
    "その絶対パスを応答の`handoff_record_path`で返す。継続する担当へは、その値へ`（継続）`を付けて渡す。"
    "通常taskで役割文書が記録先を宣言しない場合も、サーバーが共通入力として専用記録先を加える。軽量起動では生成しない。"
)


PROMPT_DESCRIPTION = parameter_description(
    "delegate・explore・writeで必須、taskとshellでは指定しない。委譲先へ渡す依頼本文。"
    "delegateでは本文を保ち、記録先の行が無い場合にサーバーが専用の引き継ぎ記録先を加える。"
    "本文に記録先の行がある場合はその絶対パスを使い、同じパスをhandoff_record_pathで返す。"
    "explore・writeの委譲先へは、この本文のほかに委譲先であることの通知、委譲先の硬い制約、modeの役割、返却の決まりだけが届く。"
    "`<役割名>.subagent.md`を持つ定型作業はtaskで起動する。"
    "本文には委譲先が他から得られない情報だけを書き、役割文書・規範・参照先の資料が定める手順は再掲しない。"
)


WHOLE_CONTRACT_PATH_DESCRIPTION = parameter_description(
    "task・delegateで使う。自由本文のexplore・write・shellでは無視して警告し、handoff_fromとの併用は受理しない。"
    "担当へ参照を配送する全体作業契約の記録の絶対パス。"
    "役割指定taskでは内部の起動設定を判別せず渡せ、軽量役割のtaskは指定値を参照せず、契約本文・専用記録を追加しない。"
    "初回を含む通常起動では、呼出側が保持する現行の全体作業契約の絶対パスを指定する。"
    "省略時は互換のためサーバーが、直接の委譲元が受領済みの参照、委譲元の会話のmanaged-tempの`work-contract.md`の順に解決する。"
    "委譲先がさらに委譲する場合も受領済みの参照を継承する。"
    "明示したパスは自動解決より優先し、不在・ディレクトリ・UTF-8で読めないパスは起動前に拒否する。"
    "既知の現行契約と自動解決が別の記録を指す場合にも指定する。"
    "期待パスの記録が未作成で拒否されたときは、指定せずに期待パスへ記録を作成して再発行する。"
)


COMMAND_DESCRIPTION = parameter_description("shellで必須、他のmodeでは指定しない。委譲先がシェルで実行するコマンド。")


SUMMARY_POLICY_DESCRIPTION = parameter_description(
    "shellで必須、他のmodeでは指定しない。結果の要約方針。報告へ含める値と粒度を書く。"
)


LABEL_DESCRIPTION = parameter_description(
    "そのsessionを人が識別する短い名前。`show`・`atk agents list`・statuslineへ現れる。"
    "32文字以内のASCII小文字・数字・ひらがな・カタカナ・漢字・長音符・繰返し記号を使い、語はASCIIハイフンで区切る。"
    "空白・改行・不可視文字・空の語・句読点は受理しない。"
    "`<…1〜2語>`は英小文字・数字・日本語の語をハイフンで連結した1〜2語とし、依頼本文や文章をそのまま使わない。"
    "modeごとの形式と省略時の値は次のとおり。"
    "taskは省略してよく、`extra_params`に`レーン識別子`があれば`<レーン識別子>-<役割名>`、"
    "無ければ`<役割名>`を生成する"
    "（役割名はファイル名から`.subagent.md`を除いた名前。例: `lane-01-exec`、`pick-wi`）。形式外なら`task`とする。"
    "delegateは役割を表す短い語（例: `audit`）とし、省略時は`delegate`を使う。"
    "exploreは`explore-<調査対象を示す1〜2語>`（例: `explore-pyfltr`）、"
    "writeは`write-<起草対象を示す1〜2語>`（例: `write-awi`）、"
    "shellは`shell-<コマンド名など1〜2語>`（例: `shell-make-test`）とする。"
    "レビューを目的とするdelegateとexploreは`<レビュー対象を表す語>-review`（例: `pr-body-review`）とする。"
    "explore・write・shellの省略時はそれぞれ`explore`、`write`、`shell-<コマンドの最初の語のbasename>`を使う。"
    "shellの生成値が形式外なら`shell`とする。"
    "labelが`-review`で終わるsessionの完了結果には、指摘の採否を確定する手順を示す`next_action`が付く。"
    "`start`と`send_message`の応答は、そのsessionが保持する担当名（省略時は生成した値）を`label`で返す。"
)


SESSION_ID_DESCRIPTION = parameter_description(
    "対象sessionの識別子。`start`の応答または`list`が返した`session_id`をそのまま渡す。"
)


MODEL_TYPE_DESCRIPTION = parameter_description(
    "委譲先のモデルを選ぶ。工程名（`execute`・`review`・`review_fast`・`chores`・`chores_fast`・`orchestrate`・`write`）か、"
    "ASCIIカンマ区切りの`<claude|codex|agy>:<model>[/<effort>]`か`opencode:<provider>/<model>[@<effort>]`の候補列"
    "を指定する。通常は候補列を直書きせず、画像・画面レビューでもreviewまたはreview_fastを選ぶ。"
    "工程名は対応する`<工程>_model`の候補列を使う。"
    "候補は先頭から試し、起動できない候補を除いて次の候補へ切り替える。"
    "delegateでは必須。他のmodeでは省略してよく、省略時はtaskが`<役割名>.subagent.md`に対応する工程別設定、"
    "exploreとshellが`chores_fast`、writeが`write`の設定を使う。"
    "役割または前任の工程がある場合はその候補、自由本文の場合はその起動区分で選べる1工程の候補だけを直接指定できる。"
    "設定外の候補や役割の工程を`write`以外へ変える場合はmodel_overrideで区分を示す。"
    "週間上限による切替だけはmodel_override_evidence=phase:<起動した工程名>を渡す。"
    "自由本文の実装・修正は`mode=delegate, model_type=execute`を使う。レーンと役割の契約が必要なら所定の`exec`を使う。"
    "自由本文では`orchestrate`を、軽量modeでは`execute`も拒否する。"
    "ユーザーが上書きを指定した場合はmodel_override=user_instructionを渡す。"
    f"{WRITE_USE_POLICY}設定済み候補に上書きの区分は渡さない。"
    "上書きによる起動は応答の`warnings`へ示す。"
    "指定した値はそのsessionだけに使い、恒常的な変更は`atk config set`で行う。"
)


START_MODE_INPUTS: dict[str, tuple[tuple[str, ...], frozenset[str]]] = {
    "task": (("subagent_md_path",), frozenset({"subagent_md_path", "extra_params", "whole_contract_path"})),
    "delegate": (("prompt", "model_type"), frozenset({"prompt", "whole_contract_path"})),
    "explore": (("prompt",), frozenset({"prompt"})),
    "write": (("prompt",), frozenset({"prompt"})),
    "shell": (("command", "summary_policy"), frozenset({"command", "summary_policy"})),
}


START_RESULT_CONTRACT_EXEMPTIONS = {"shell": "コマンドの終了コードと保存出力で検収する"}
FREEFORM_RESULT_CONTRACT_KINDS = START_MODE_INPUTS.keys() - START_RESULT_CONTRACT_EXEMPTIONS.keys() - {"task"}


START_NORMAL_TASK_EXAMPLE = (
    '`{"cwd": "<絶対パス>", "subagent_md_path": "<通常起動の役割名>", "extra_params": {...}, '
    '"whole_contract_path": "<全体作業契約の絶対パス>"}`'
)
"""全体作業契約を配送する通常taskの公開例。"""


START_LIGHTWEIGHT_TASK_EXAMPLE = (
    '`{"cwd": "<絶対パス>", "subagent_md_path": "<軽量起動の役割名>", "extra_params": {...}, '
    '"whole_contract_path": "<全体作業契約の絶対パス>"}`'
)
"""全体作業契約の指定を受理し、参照を省く軽量taskの公開例。"""


START_MODE_EXAMPLES = {
    "task": START_LIGHTWEIGHT_TASK_EXAMPLE,
    "delegate": (
        '`{"cwd": "<絶対パス>", "mode": "delegate", "prompt": "<依頼本文>", "model_type": "chores", '
        '"whole_contract_path": "<全体作業契約の絶対パス>"}`'
    ),
    "explore": '`{"cwd": "<絶対パス>", "mode": "explore", "prompt": "<質問と調べる範囲>", "label": "explore-<対象>"}`',
    "write": '`{"cwd": "<絶対パス>", "mode": "write", "prompt": "<起草の依頼>"}`',
    "shell": (
        '`{"cwd": "<絶対パス>", "mode": "shell", "command": "<コマンド>", "summary_policy": "<要約方針>", '
        '"label": "shell-<コマンド名>"}`'
    ),
}


# Claude Codeは初期送信のツール説明とserver instructionsを、設定を変えない状態で各4,096文字に切り詰める
# （ツール検索で後から読む説明は16,384文字）。初期送信の上限内に収め、観測と結果受領の手順を先頭に置く。
# modeごとの入力と委譲先へ届く内容は`mode`の引数説明へ置く。
START_DESCRIPTION = "\n".join(
    (
        '担当交代は`{"handoff_from": "<終了した前任session_id>"}`を渡す。'
        "前任の役割・作業場・起動時の依頼を引き継ぎ、会話と記録から進捗を復元する。"
        "前任の終了と書き込みの解放を確かめ、`cwd`・`mode`・`label`など通常起動の入力は省く。" + HANDOFF_MODEL_INPUTS,
        "新規起動は`mode`で入力と起動条件を選ぶ。",
        "返した`session_id`の終了と結果本文は、引数なしの単独コマンド`atk agents wait`で受け取る。"
        "waitは`session_id`を引数に取らず、登録済みの全sessionの終了を待つ。結果が不要なら`kill`で破棄する。",
        "",
        "| mode | 用途 | 標準の入力 | 起動条件と`model_type`省略時の設定 |",
        "| --- | --- | --- | --- |",
        "| `task` | `<役割名>.subagent.md`を持つ定型作業 | "
        "`subagent_md_path`・`extra_params`・`whole_contract_path` | `<役割名>.subagent.md`の`mode:`、対応する工程別設定 |",
        "| `delegate` | 自由本文の単発作業 | `prompt`・`model_type`・`whole_contract_path` | 通常起動、省略不可 |",
        "| `explore` | 読み取り専用の調査とレビュー | `prompt` | 軽量起動、`chores_fast` |",
        "| `write` | 確定した文章の起草と小規模な定型書込 | `prompt` | 軽量起動、冒頭の使用条件で `write` |",
        "| `shell` | コマンド実行と結果の要約 | `command`・`summary_policy` | 軽量起動、`chores_fast` |",
        "",
        "軽量起動に`whole_contract_path`が含まれていた場合は、参照せず、その旨を`warnings`へ返す。",
        "modeを省き、役割文書なしでpromptとwhole_contract_pathを渡すと`delegate`、それ以外は`task`。",
        "",
        "通常起動の委譲先へは委譲先向けの共通の手順が届く。"
        "OpenCodeへは他のbackendと同じ起動の本文と`~/.claude/rules/`のユーザー規範が全modeで届き、"
        "スキルは自動登録せず配送したplugin rootの`skills/`から明示読取する。"
        "Antigravityは登録済みプラグインからスキル・役割とMCPを受け取る。"
        "軽量起動の委譲先へ届く内容とmodeごとの制約は`mode`と各引数の説明にある。"
        "必須入力の欠落、mode外の入力とtaskの宣言外の入力名は起動せず拒否し、該当・受理する入力と呼び出し方を返す。",
        "",
        "例（`cwd`は全modeで必須）:",
        f"- 通常task: {START_NORMAL_TASK_EXAMPLE}",
        f"- 軽量task: {START_LIGHTWEIGHT_TASK_EXAMPLE}。役割内部の起動設定の判別は不要。",
        '- delegate: `{"cwd": "/repo", "mode": "delegate", "prompt": "<依頼本文>", "model_type": "chores", '
        '"whole_contract_path": "/abs/work-contract.md"}`',
        '- explore: `{"cwd": "/repo", "mode": "explore", "prompt": "<質問と範囲>"}`',
        f"- write: {START_MODE_EXAMPLES['write']}。冒頭の使用条件に従う。",
        '- shell: `{"cwd": "/repo", "mode": "shell", "command": "make test", '
        '"summary_policy": "終了コードと失敗したテスト名"}`',
        "",
        "応答は`session_id`・`status`・担当名の`label`と、保持時の`root_session_id`。"
        "起動不能候補を除外して次を試す。切替時だけ除外候補と根拠、採用した`engine`・`model`・`effort`を加える。"
        "この自動切替は起動時だけに行う。起動後の可用性失敗は終了時の結果のnext_actionに従いhandoff_from付きで起動する。"
        "全候補が可用性の失敗かagyのturn失敗で終了すれば最後の終了応答を返す。"
        "最後のagy候補のbackend開始例外は除外理由付きの例外で返す。起動条件の詳細は`show`で取得する。"
        "開始後の登録・保存が失敗した場合は`persistence_warnings`と、同じ`session_id`で続ける`next_action`を加える。",
    )
)
