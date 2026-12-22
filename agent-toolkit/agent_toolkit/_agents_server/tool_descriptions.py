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


SEND_MESSAGE_DESCRIPTION = """実行中の担当へ追加指示を送るか、終了済みの担当に同じsessionで次のturnを始めさせる。

本文は`prompt`、役割文書が宣言する定型指示は`instruction`と`extra_params`で渡す。委譲先が他から得られない情報だけを送る。

レビューの定型指示を送る前に、次の入力をそろえる。
- WI原稿の`再判定せよ`: `extra_params`の`指摘の扱い`に記録ファイルの絶対パスを指定する。
  指摘ごとに`扱い: 修正済み|不採用|解釈相違`から1つを選ぶ。
  修正済みは`検収結果:`に元の検収を確かめた箇所かコマンドと観測結果を書く。
  不採用・解釈相違は`根拠:`に理由を書く。値は欄名と同じ行に置く。
  複数原稿は`要求識別子: <識別子>`で分け、前回の指摘が0件の原稿には`前回指摘: なし`と差分を書く。
  例（修正済みの指摘1件）:
  ```text
  扱い: 修正済み
  検収結果: 元の検収手順を修正版の2節に適用し、指定の再開条件で続行できた
  ```
  欄の定義は`agent-toolkit:review-wi-draft/SKILL.md`「初回と再判定・差戻し」を参照する。
- 実行レビューの`再レビューせよ`: `round`に今回の1以上の番号を渡す。
  指摘管理表がある場合は前回の対象行に`atk review-table respond`で応答を記録する。
- `レビュー指摘の対応をせよ`: 渡す`レビュー指摘管理表`に、修正に先立つ採否を記録する。
  採否の記録には`atk review-table respond --decision-file`を使う。

完了した担当へ別の仕事を頼む時も、`new_assignment`を付けなければ同じ会話を続ける。
会話を続けず、後任に記録から引き継がせる時だけ`new_assignment=true`を指定する。
待つのは配送の確定までで（`timeout`の省略時は270秒）、委譲先の応答の完了は待たない。結果は`atk agents wait`で受け取る。

応答の`delivery`:
- `steered`: 実行中turnの配送キューへ入れた。既読は示さず、単一の長いコマンドの実行中はturnの区切りまで届かない。
- `queued`: 実行中turnを中断せずに預かった（Antigravity。IDが`a2-`で始まる担当ではOpenCodeも）。
  そのturnの終了（中断を含む）の後、預かった順に1つの次のturnとして渡す。
- `reply_started`: 新しいturnを開始した。
- `reply_handoff_required`・`reply_failed`・`reply_ambiguous`・`reply_duplicate`: 応答の`next_action`に従う。
応答の`label`で意図した担当へ届いたかを確かめる。
未回収の結果を消費して新しいturnを始めた時は、その結果を`previous_result`（`status`・`agent_message`と、ある場合は`error`）で返す。
この結果は`atk agents wait`で再取得できない。
`previous_result_body="path"`では、1,000文字を超える本文を`atk agents wait`と同じ保存先へ書き、
`agent_message`の代わりに`agent_message_path`を返す。
配送が未確定（`reply_ambiguous`や応答の喪失）なら、未配送と確定するまで再送せず、
応答の`delivery_id`で`show`を照会する手順を`agent-toolkit:delegate/references/wait.md`「追送の配送が未確定の場合」で確かめる。
Antigravityでは実行中turnを中断せず`queued`で預かる。実行中turnを止めたいときは`kill`で中断する。
OpenCodeでは、IDが`a2-`で始まる担当を除き、実行中turnへ配送しないため、`atk agents wait`で終了を観測してから送る。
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
    "指示名は委譲元向け文書の入力契約か`atk run-script delegation-prompt -- --kind inputs <役割名>`で確認する。"
)

SEND_MESSAGE_PREVIOUS_RESULT_BODY_DESCRIPTION = parameter_description(
    "消費した`previous_result`の本文の返し方。既定のinlineは`agent_message`に全文を返す。"
    "pathは1,000文字を超える本文を保存し、`agent_message_path`を返す（保存できなければ全文を返す）。"
    "エージェントが本文を読む時はpathを指定し、`agent_message_path`が返ったら結果を受領する前にそのファイルを全文読む。"
)


SEND_MESSAGE_DELIVERY_ID_DESCRIPTION = parameter_description(
    "再送しても一度だけ届けるための呼出元の配送ID。配送の前に予約として記録し、受理で確定する。"
    "既知のIDには配送せず、受理済みならreply_duplicate、受理を確定できなかったならreply_ambiguousを返す。"
    "未知のIDでは新たに配送するため、成否不明の指示は同じIDでも照会目的で再発行しない。"
)

SEND_MESSAGE_EXTRA_PARAMS_DESCRIPTION = parameter_description(
    'instructionの宣言済み入力だけを渡す。例: instruction=再レビューせよ、extra_params={"round":"2"}。'
    "入力名は委譲元向け文書の入力契約か`atk run-script delegation-prompt -- --kind inputs <役割名>`で確認する。"
)

SEND_MESSAGE_MESSAGE_DESCRIPTION = parameter_description(
    "promptの別名。send_to_userのmessageと同じ名前で本文を渡す取り違えを受け付けるためにあり、promptと同時には指定しない。"
)

SEND_MESSAGE_CONTRACT_CHANGES_DESCRIPTION = parameter_description(
    "作業契約に残す実際の要求変更だけを指定する。終了済みの担当へ別の依頼を送る時は必ず指定する。"
    "現在の依頼に一意にある原文をキー、新しい文を値とする。値が空なら取消、キーが空なら`## 完遂事項`末尾への追加"
    "（値は`- `で始まる箇条書きにする）。目的は今の文を知っていれば置換し、"
    "知らなければ追加だけを渡して追送本文に新しい目的を書く。"
    "状況照会では省略する。追送本文でも同じ変更を伝える。配送に失敗した場合は契約を変更しない。"
)


StartMode = Literal["task", "delegate", "explore", "write", "shell"]
"""`start`の`mode`が受理する値。`tool_names.START_MODES`と同じ集合を保つ。"""


CWD_DESCRIPTION = parameter_description(
    "通常起動の全modeで必須。handoff_from指定時は、前任と別の作業ディレクトリで続ける場合だけ渡す。委譲先の作業ディレクトリで、shellではコマンドを実行するディレクトリとなる。既存ディレクトリの絶対パスを渡す。"
)


WRITE_USE_POLICY = (
    "`write`は規範・開発文書・AWI・UWIなどの日本語の起草・改稿に使い、対象外はユーザー指定時だけ使う。"
    "対象は agent-toolkit:delegate/SKILL.md「工程別モデル設定」の手順3。"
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
    "前任の終了後に分かった事実と依頼はpromptへ渡すと、後任の起動本文の末尾へ前任の作業の復元と区別した節として届き、"
    "後任は最初のturnで処理する（前任がshellの時は渡せない）。"
    "可用性失敗の前任候補は保持期限にかかわらず除外する。実行中の前任は終了を待つかkillしてから指定する。"
    "応答のsession_idは後任であり、atk agents waitの待機対象になる。"
    "復元したcwdとmodel_typeも応答へ返す。"
)


MODE_DESCRIPTION = parameter_description(
    "起動の種類。handoff_from指定時は省略する。省略時は、役割文書なしでpromptとwhole_contract_pathを渡すと`delegate`、"
    "それ以外は`task`。\n"
    "- task: `<役割名>.subagent.md`の定型作業。手順・権限・返却形式は役割文書が定める。\n"
    "- delegate: 自由本文の委譲。委譲先向けの共通の手順が届く。\n"
    "- explore: 単一対象の読み取り専用の調査・レビュー。依頼には対象と完了の条件を示す。ファイルを変更しない。"
    "複数の独立した対象の網羅は`delegate`へ渡す。\n"
    "- write: 確定済みの文章起草と小規模な定型書込。ファイルの読取・検索・作成・編集だけを行う。\n"
    "- shell: コマンドを実行して結果を要約する。対象を変更するコマンドも実行する。\n"
    "explore・write・shellは軽量起動で、委譲先へは依頼本文と最小限の決まりだけが届き、"
    "共通の手順・プロジェクト規範（`AGENTS.md`など）・スキルは届かない。作業に要る前提は依頼本文に書く。\n"
    "modeごとの必須・禁止の入力は各引数の説明に従い、欠落と混在は起動せずに拒否する。"
)


SUBAGENT_MD_PATH_DESCRIPTION = parameter_description(
    "taskで必須、他のmodeでは指定しない。委譲先の手順と返却契約を保持する`<役割名>.subagent.md`の役割名（例: `add-wi`）。"
    "役割名はサーバー自身のplugin rootの`<役割名>.subagent.md`へ解決する。"
    "別のplugin rootの文書を指定する場合はagent-toolkitの`<役割名>.subagent.md`の絶対パスを渡す。"
)


EXTRA_PARAMS_DESCRIPTION = parameter_description(
    "taskだけで受理し、他のmodeでは指定しない。省略時は入力なしとして扱う。"
    "役割文書が宣言する入力名をキー、実行時の値を文字列で渡す。"
    "入力名は委譲元向け文書の入力契約か`atk run-script delegation-prompt -- --kind inputs <役割名>`で確認する。"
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
    "explore・writeの委譲先へは、この本文に加え、委譲先の通知、硬い制約、作業対象と認可、modeの役割、返却の決まりが届く。"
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
    "ASCIIの大文字は小文字へ、語の間の空白はハイフンへ変えて受理し、不可視文字・空の語・句読点は受理しない。"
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
    "レーンの作業ツリーでのdelegate・writeは、指定した名前に今のレーンの表示番号を付けて`lane-NN-<名前>`とし、"
    "省略時は`lane-NN-exec`とする（WIのファイル名の形の名前はそのまま保つ）。"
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
        "新規起動は、Agentツールと同様に自由文を`prompt`へ渡す。役割を選ぶ場合は"
        "`subagent_type`ではなく`subagent_md_path`に役割名か役割文書のパスを渡す。",
        "通常の自由文委譲は`delegate`、役割文書による定型作業は`task`。"
        "軽量起動は`explore`（調査）、`write`（起草）、`shell`（コマンド）。入力と制約は`mode`を参照。"
        "どのmodeでも、委譲先が他から得られない情報だけを渡し、役割文書や渡した資料の手順は再掲しない。",
        "入力が不足・混在していれば起動せず、修正方法を返す。",
        "返った`session_id`の終了と結果本文は`atk agents wait`で受け取る。waitはsession_idを引数に取らない。",
        "Claude Codeでは`start`を他のツール呼び出しと同じ応答に並べず、単独の応答で出す。"
        "hookがstartの入力を書き換えるため、同じ応答の他の呼び出しの判定が取り消される。"
        "起動後の`atk agents wait`は、startの応答を受け取った後の別の応答で出す。",
        "",
        "例（`cwd`は全modeで必須）:",
        f"- 通常task: {START_NORMAL_TASK_EXAMPLE}",
        f"- 軽量task: {START_LIGHTWEIGHT_TASK_EXAMPLE}",
        '- delegate: `{"cwd": "/repo", "mode": "delegate", "prompt": "<依頼本文>", "model_type": "chores", '
        '"whole_contract_path": "/abs/work-contract.md"}`',
        '- explore: `{"cwd": "/repo", "mode": "explore", "prompt": "<質問と範囲>"}`',
        f"- write: {START_MODE_EXAMPLES['write']}",
        '- shell: `{"cwd": "/repo", "mode": "shell", "command": "make test", '
        '"summary_policy": "終了コードと失敗したテスト名"}`',
        "",
        "応答は`session_id`・`status`・担当名の`label`。"
        "起動できない候補は除外して次を試し、切り替えた時は除外理由と採用した`engine`・`model`・`effort`を加える。"
        "入力の誤りは起動せずに拒否し、受理する入力と呼び出し方を返す。"
        "起動後の失敗と警告は応答や終了時の結果の`next_action`に従う。",
    )
)
