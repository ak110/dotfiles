"""フック通知の本文と次の操作を、発行条件を変えずに見直せる場所へまとめる。  pyfltr: allow-comment"""

from collections.abc import Mapping, Sequence
lazy import shlex
lazy from typing import Literal

from agent_toolkit._hooks.notice import NoticeText
lazy from agent_toolkit._common.next_action import recover_from_failure
lazy from agent_toolkit._common.persisted_output_reference import CODEX_NOTICE_REFERENCE_PREFIX
lazy from agent_toolkit._common.response_language_check import WARNING_FIX


def _excerpt(text: str, length: int) -> str:
    return text if len(text) <= length else text[:length] + "（残りは省略）"


LANGUAGE_FINAL_REPLY = NoticeText(
    "最後の本文を日本語の説明として判定できない。",
    "次の回答は通常のテキストで日本語で書いてください。"
    "途中で送った内容は翻訳や要約で繰り返さず、引用・入力素材はそのまま残してください。",
)


def language_completion(*, plain_text: str) -> NoticeText:
    return NoticeText(
        f"今回の完了本文を日本語の説明として判定できない。判定対象の冒頭: {plain_text[:80]}\n",
        "検出された箇所が自身の説明なら、成果・判断・未達と指定の返却形式、引用・入力素材を保って次の説明は日本語で書いてください。"
        "日本語以外が引用・入力素材・技術的な識別子だけなら、完了本文の書き直しや再出力は不要です。",
    )


def completion_retained(*, item_count: int, first_item: str) -> NoticeText:
    return NoticeText(
        f"完了報告の見送りに再確認が必要な候補が{item_count}件ある（例: {first_item[:160]}）。",
        "依頼と認可の範囲で確認できる項目は現物を確かめ、確認結果に沿って処置してから報告してください。"
        "確認できない項目は足りない認可・入力・環境と再開条件を示し、確認した見送りと分けてください。",
    )


COMPLETION_NO_SESSION = NoticeText(
    "完了報告の会話を特定できない。",
    "この会話の送達ツールを読み直してください。",
)
COMPLETION_DELEGATION_UNAVAILABLE = NoticeText(
    "委譲結果の回収状況を確認できない。",
    "未確認の結果があれば、その旨を報告に含めてください。",
)


def completion_outstanding(*, pending: str) -> NoticeText:
    # 一覧の全文を共通の出力制限で保存するため、ここでは一部を切り出さない。 pyfltr: allow-comment
    return NoticeText(
        f"委譲先の未回収の結果または応答待ちがある。\n{pending}",
        "未回収の結果を`atk agents wait`で受け取り、応答待ちの担当へ指示を返してください。",
    )


PROGRESS_SELF_CHECK_MAIN = (
    "通知時刻は点検結果ではない。`agent-toolkit:report-to-user/references/progress-reporting.md`「進捗点検」で完成条件の根拠と残工程を照合し、"
    "差があれば記録を更新して未達と処置を報告してください。"
)
PROGRESS_SELF_CHECK_DELEGATED = (
    "取得済みの完成条件の根拠と残工程を照合してください。委譲元の判断が必要な差は直上へ通知してください。"
)


def progress_self_check(*, elapsed: str | None, previous: str | None, substance: str, answered: str) -> NoticeText:
    # 未回収・回答済み項目の案内は共通の出力制限で全文を保存できるようにする。  pyfltr: allow-comment
    elapsed_text = (
        f"この主体の初回観測から{elapsed}たった。"
        if elapsed is not None
        else "初回観測の保存時刻が通知生成時刻より後にあるため、経過時間は不明。"
    )
    previous_text = f"前回の通知から{previous}たった。" if previous is not None else ""
    return NoticeText(elapsed_text + previous_text + substance + answered)


def awaiting_result_summary(awaiting: dict[str, int]) -> str:
    return ", ".join(f"{identifier}（返却から {seconds} 秒）" for identifier, seconds in awaiting.items())


def agents_server_pending_results(
    *, pending: Sequence[str], awaiting: dict[str, int], continued: bool, background_wait: bool, recover_wait: bool
) -> NoticeText:
    # 全識別子を保ち、一覧が長い時は共通の出力制限で全文を保存する。  pyfltr: allow-comment
    lines: list[str] = []
    actions: list[str] = []
    if pending:
        description = (
            "登録済みの未終了sessionについて、現在有効な待機・自動再開の保証を確認できない。"
            if continued
            else "`agents_server`の`session`に、観測を試みていない作業が残っている。"
        )
        lines.append(f"{description}\n対象session: {', '.join(pending)}")
        if recover_wait:
            actions.append(
                "完了通知の保存出力と終了状態を回収し、その結果で残る対象を特定してください。"
                "失敗・通知不着や別の未回収対象がある場合だけ、次の待機を選んでください。"
            )
        elif background_wait:
            actions.append(
                "バックグラウンド実行が使えるなら実行ホストで引数なしの `atk agents wait` を単独でバックグラウンド起動し、"
                "起動を確認してからターンを終えてください。バックグラウンド実行が使えないなら同じターンでフォアグラウンド回収してください。"
                "結果が不要なら`kill(session_id)`で破棄してから終了してください。"
            )
        else:
            actions.append(
                "実行ホストの`atk agents wait`で観測するか、結果が不要なら`kill(session_id)`で破棄してから終了してください。"
            )
    if awaiting:
        lines.append(f"応答待ち: {awaiting_result_summary(awaiting)}")
        actions.append("役割が求める指示を`send_message`で返してください。")
    return NoticeText("\n".join(lines), "".join(actions))


def repeated_tool_outcome(
    *, family: str, operation: str, previous_operation: str | None, outcome: str, last_progress: str | None
) -> NoticeText:
    scope = "同じ操作で" if previous_operation is None else f"{previous_operation}と{operation}で"
    progress = f"最後に応答を確認した操作: {last_progress}。" if last_progress else "直近の前進は未確認。"
    return NoticeText(
        f"{family}: {scope}「{outcome}」が続いた。{progress}"
        "同じ前提の再試行で新しい証拠が得られるかを確かめ、個別の入力と共通の依存先を別々に調べてください。"
        "処理中や送達の不明は失敗と区別し、元の操作を重複して起動しないでください。"
    )


def agents_server_missing_response(*, operation: str, missing: Sequence[str]) -> NoticeText:
    fields = ", ".join(missing)
    if operation == "list":
        return NoticeText(
            f"`list`の応答で{fields}が欠落しているか不正であり、待機対象を識別するための記録を更新できなかった。",
            recover_from_failure(
                component="待機対象の識別",
                evidence="元のlist応答",
                first_step="対象のsession_idが分かるならshowで照会する",
                retry="識別できるまで対象の状態を推定せず、修復後に読取だけを再試行する",
            ),
        )
    return NoticeText(
        f"{operation}の応答で{fields}が欠落しているか不正であり、終了観測の必要な対象を記録できない。",
        recover_from_failure(
            component="起動済みセッションの追跡",
            evidence="元の応答と表示された識別子",
            first_step="`atk agents wait` で識別済みの対象の終了を観測する。結果が不要なら認可の範囲で `kill` する",
            retry="元の起動は再発行せず、追跡だけを回復する",
        ),
    )


def agents_server_wait_registration_failed(*, error: str) -> NoticeText:
    # 診断の全文が長い時は、共通の出力制限で保存する。  pyfltr: allow-comment
    return NoticeText(
        f"`agents_server`の待機対象を登録できない: {error}",
        "`atk agents wait`はこのセッションを待機対象として扱わないため、終了は`agents_server`の`show`で確認してください。",
    )


TRUNCATED_OUTPUT_GUIDANCE = (
    "この出力は省略された。判断に必要な未取得部分を補ってください。"
    "対象や条件を限定するか、収まる範囲に分けて再実行するか、"
    "内側の`exec_command`と外側の`functions.exec`の`max_output_tokens`をともに省略前の量以上へ上げて1回だけ再実行してください。"
    "省略は担当内で回収できる不足であり、続行できない理由にしない。"
)


def truncated_output(*, tokens: str) -> NoticeText:
    return NoticeText(f"観測した元の出力量は{tokens}トークン。{TRUNCATED_OUTPUT_GUIDANCE}")


def implement_release_complete(*, released: Sequence[str]) -> NoticeText:
    # WI名は全件を示し、長い通知は共通の出力制限で全文を保存する。  pyfltr: allow-comment
    return NoticeText(
        "完了で終える場合は、`agent-toolkit:report-to-user/SKILL.md`「工程」に従い、"
        "未保存のWI原稿を先に保存し（工程3）、作業契約の要求ごとの結果を確かめ（工程5）、"
        '完了報告を`send_to_user`の`kind: "completion"`で送って送達の成功を確かめてから、'
        "最後のツール呼び出しとして`atk agents-exit-session --after-completion`を実行してください（工程7）。"
        f"保留を解いた`source: implement`のAWI: {'、'.join(released)}"
    )


def process_loop_control(*, abort: bool, instructions: str | None, schedule: str | None) -> NoticeText:
    # 追加指示・日程の内容を保ち、長い時は共通の出力制限で全文を保存する。  pyfltr: allow-comment
    lines = []
    if abort:
        lines.append(
            "process-loopへの中断要求がある。新たな選定を止め、書き込み担当と公開の結果を回収し、"
            "完了報告（completion_report: true）を保存してから `atk agents-exit-session` で終了してください。"
        )
    if instructions:
        lines.append("process-loopへの追加指示:\n" + instructions)
    if schedule:
        lines.append(schedule)
    return NoticeText("\n\n".join(lines))


def wi_queue_changes(*, changes: Sequence[str]) -> NoticeText:
    # 対象の一覧は選定に使う。長い時は共通の出力制限で全文を保存する。  pyfltr: allow-comment
    return NoticeText(
        "WIキューに変化があった: " + "、".join(changes) + "。"
        "`agent-toolkit:process-wi/references/process-wi-additions.md`「常駐中の取り込み」に従って選定へ加えるかを判断してください。"
    )


def busy_turns(*, count: int) -> NoticeText:
    return NoticeText(
        f"ツール呼び出しも待機中の作業もないターンが{count}回続いた。",
        "作業が進まない理由を確認し、残る作業を進めるか、途中経過を報告して終了してください。",
    )


COMPLETION_EXIT_REQUIRED = NoticeText(
    "このターンで完了報告を送達したが、自動終了の要求を呼んでいない。",
    "`atk agents-exit-session --after-completion`を実行してください。"
    "終了するかは同コマンドとターン終了時の判定が決めるため、その出力に従ってください。",
)


def improvement_category(*, status: str, categories: Sequence[str]) -> NoticeText:
    value = "<理由>" if status == "不要" else "<再開条件>"
    names = "・".join(f"`{name}`" for name in categories)
    return NoticeText(
        "改善点報告の区分名が、報告行の書式と一致しない。",
        f"報告行を`AWI化ステータス: {status} <区分> {value}`の形に直してください。区分は{names}から選んでください。",
    )


def improvement_deferral(*, missing_fields: Sequence[str]) -> NoticeText:
    return NoticeText(
        "見送り報告の比較項目が空または欠落している: " + "、".join(missing_fields) + "。",
        "同じ報告行に`作り込み側の候補:`・`見逃し側の候補:`・`比較結論:`を、"
        "セミコロンで区切って記録してください。見送り報告に当たらないと判断した時は、根拠を`hook通知への対応:`の行に書いてください。",
    )


def improvement_uninvestigated(*, lines: Sequence[str]) -> NoticeText:
    topic = "`AWI化ステータス: 不要`の理由が、原因を調べていないことを見送りの根拠にしている報告がある。該当行: "
    joined = " / ".join(lines)
    shown = _excerpt(joined, 1200)
    return NoticeText(
        topic + shown,
        "担当と処置を決めるのに足りる最小調査をし、処置・担当を決めてから、その結果に基づいて報告を更新してください。",
        topic + joined if shown != joined else None,
    )


def review_receipt_materials(*, paths: Sequence[str]) -> NoticeText:
    topic = "レビュー返却を受領した。採否を判断する前に、返却が指定した資料を確認してください: "
    # 全ての資料名を共有の出力制限による保存・参照の対象にする。 pyfltr: allow-comment
    return NoticeText(topic + "、".join(paths))


def unread_review_materials(*, paths: Sequence[str]) -> NoticeText:
    # 読む資料を特定できるよう、長い一覧は共通の出力制限で全文を保存する。  pyfltr: allow-comment
    return NoticeText(
        "レビュー返却が指定した資料の取得を確認できないまま、採否を記録する操作である。",
        f"{'、'.join(paths)}を取得し、採否が変わるなら記録を直してください。",
    )


def unread_output_evidence(*, path: str) -> NoticeText:
    # 回収先のパスは省略せず、長い場合は共通の出力制限で全文を保存する。  pyfltr: allow-comment
    return NoticeText(
        "画面へ送る根拠に未取得の退避出力がある。",
        f"`{path}`の全文を取得し、根拠が変わるなら報告を訂正してください。",
    )


def delegated_work_contract_notice(*, path: str, readable: bool) -> NoticeText:
    # 契約の所在を省略せず、必要なら共通の出力制限で全文を保存する。  pyfltr: allow-comment
    if not readable:
        return NoticeText(
            f"全体作業契約を読めない。原本: `{path}`。",
            "委譲元へ原本の所在と読取可能性を確認してください。",
        )
    return NoticeText(
        f"全体作業契約が起動後に更新された。原本: `{path}`。",
        "原本を全文読み、現行要求と「暫定規範」を確かめて続行へ適用してください。",
    )


def bash_completion_record_failed() -> NoticeText:
    return NoticeText(
        "完了通知の結果を記録できなかった。元の操作の成否とは別の記録失敗である。",
        recover_from_failure(
            component="背景Bashの完了記録",
            evidence="完了通知の終了状態と保存出力",
            first_step="元の結果で成否と必要な出力を確認する",
            retry="元の操作は再発行せず、記録だけを回復する",
        ),
    )


def tool_start_record_failed(*, error: str) -> NoticeText:
    return NoticeText(
        f"ツール呼び出しの開始記録を保存できなかった。元の操作の成否はこの診断では分からない: {error}",
        recover_from_failure(
            component="ツール開始の記録",
            evidence="元の操作結果と記録の診断",
            first_step="元の操作の成否を確認する",
            retry="元の操作は再発行せず、記録だけを回復する",
        ),
    )


def tool_result_record_failed(*, error: str) -> NoticeText:
    return NoticeText(
        f"ツール呼び出しの結果を、作業終了時の確認に使う記録へ残せなかった: {error}。元の操作の成否とは別の記録失敗である。",
        recover_from_failure(
            component="ツール結果の記録",
            evidence="元のツール結果と記録の診断",
            first_step="元の結果で成否と必要な出力を確認する",
            retry="元の操作は再発行せず、記録だけを回復する",
        ),
    )


def norm_excuse(*, phrase: str) -> NoticeText:
    next_action = "同じ害を防ぐ処置、既存対策で防げる根拠、または担当への引き継ぎを示してください。"
    return NoticeText(
        f"再発防止を見送る報告に当たりうる句「{_excerpt(phrase, 120)}」があります。{next_action}",
        "次の操作: `agent-basics:bugfix`を起動し、同スキルの「7つの問い」に従って、"
        "既存対策が防げなかった理由を区分し、文言・出し方の修正と仕組みの変更を比べてください。"
        "引用漏れなど実際の見送りでなければ、本文を変える必要はありません。",
        f"再発防止を見送る報告に当たりうる句「{phrase}」があります。{next_action}" if len(phrase) > 120 else None,
    )


SUBAGENT_EMPTY_RESULT = NoticeText(
    "委譲元へ返す最終応答の本文が空である。",
    "委譲元で成果・判断・未達を確認してください。",
)


def clock_notation(*, display_time: str) -> NoticeText:
    return NoticeText(
        f"ユーザーへ届く本文の時刻「{display_time}」が`UTC`・`T`区切り・タイムゾーン表記を含む。",
        "時刻はローカル時刻で`2026-12-01 13:50`の形（タイムゾーン表記なし・空白区切り）に直してください。",
    )


def generic_agent_launch(*, agent_type: str) -> NoticeText:
    mode = "`explore`" if agent_type == "Explore" else "`delegate`または役割文書を指定する`task`"
    return NoticeText(
        f"組み込みの汎用定義`{agent_type}`による起動です。",
        f"次回は対応する`mode`（{mode}）で`agents_server`の`start`を使ってください。"
        "組み込みのツールが必要な場合は、`agent-toolkit:delegate`「起動手段」の手順3を読み、理由を報告してください。",
    )


def trailing_tool_boundary(*, path: str) -> NoticeText:
    def body(name: str) -> str:
        return f"warn: `{name}`の末尾にツール境界タグ`</content>`と`</invoke>`が混入している。"

    shown = _excerpt(path, 240)
    return NoticeText(
        body(shown),
        "末尾のツール境界タグを削除してください。",
        body(path) if shown != path else None,
    )


def powershell_line_endings(*, tool_name: str, field: str, path: str) -> NoticeText:
    def body(name: str) -> str:
        return (
            f"`{tool_name}.{field}`に`LF`だけの内容を検出した。"
            "この書き込みでは`UTF-8`の`BOM`が失われて日本語が文字化けし、"
            f"`.gitattributes`の`*.ps1 text eol=crlf`規約とも一致しない。対象: {name}"
        )

    shown = _excerpt(path, 240)
    return NoticeText(
        body(shown),
        "`agent-basics:coding-standards/references/encoding.md`「書込ツールの改行・BOM保全」に従い、"
        "既存ファイルには`Edit`ツールを使ってください。"
        "新規ファイルを`Bash`で`UTF-8`の`BOM`と`CRLF`改行を指定して書き込め。",
        body(path) if shown != path else None,
    )


def unquoted_heredoc(*, substitutions: Sequence[str]) -> NoticeText:
    shown = "、".join(f"「{text if len(text) <= 120 else text[:120] + '…'}」" for text in substitutions)
    topic = (
        "区切り語を引用しないヒアドキュメントの本文にコマンド置換がある。"
        "`bash`はこの本文を展開し、置換の中のコマンドを実行する。コマンド置換: "
    )
    return NoticeText(
        topic + _excerpt(shown, 480),
        "本文をそのまま書く場合は区切り語を引用してください（`<<'EOF'`）。"
        "置換の結果を本文へ入れる場合は、事前に変数へ代入して本文では`$VAR`で参照してください。"
        "リテラルのバッククォートと`$(`は直前に`\\`を置いてエスケープしてください（「\\`」・「\\$(」）。",
        topic + shown if len(shown) > 480 else None,
    )


def git_bash_path(*, entries: Sequence[str]) -> NoticeText:
    def body(display: str) -> str:
        return (
            f"`PATH`へドライブ文字形式の要素（{display}）を加えている。"
            "`Git Bash`の`PATH`はコロン区切りのため、ドライブ文字形式の要素は`C`と`/...`の2要素に分かれ、"
            "この`PATH`では意図したディレクトリが検索対象にならない。"
            "`PATH`に依存する結果は、修正した指定で実行して確かめてください。"
        )

    joined = "、".join(entries)
    return NoticeText(
        body(_excerpt(joined, 480)),
        "`/c/Users/...`の形で書くか、`\"$(cygpath -u '<Windows形式のパス>')\"`で変換した値を`PATH`へ加えて再実行してください。",
        body(joined) if len(joined) > 480 else None,
    )


def confirmation_without_subject(*, indexes: Sequence[int]) -> NoticeText:
    def body(display: str) -> str:
        return f"確認区分と対象がない問い: {display}。この送信は止めません。"

    questions = "、".join(f"質問{index}" for index in indexes)
    return NoticeText(
        body(_excerpt(questions, 480)),
        "技術・`QCD`・既存の認可で決まることは自分で決めてください。"
        "ツールや手続きの不足を理由に案を退けた場合は、ツールや手続きを直して実行する案とも比べてください。"
        "ユーザーにしか決められない点があるときは、区分名だけでなく、"
        "何を決めてもらうかと手元の証拠では決められない理由を質問本文に書いてください。"
        "書式: 確認区分: 区分: 決めてもらう対象（区分は目的・要件・選好・認可・ユーザー固有の値）。",
        body(questions) if len(questions) > 480 else None,
    )


def user_facing_language(*, field_name: str) -> NoticeText:
    return NoticeText(
        f"対象の入力欄: `{field_name}`。この入力本文を日本語の説明として判定できない。",
        WARNING_FIX,
    )


VERIFICATION_FAILURE_OBSERVED = NoticeText(
    "検証・CIの失敗を観測した。",
    "失敗の診断を確かめ、`agent-basics:bugfix`の適用条件に従って対処してください。",
)


def plan_file_check(*, file_path: str, cwd: str) -> NoticeText:
    work_dir = f" --work-dir {shlex.quote(cwd)}" if cwd else ""
    return NoticeText(
        f"処理対象WI一覧 {file_path} への書き込み後は、一覧の構造を確かめてください:"
        f" 起動部分へ`run-script wi-processing-list-check -- {shlex.quote(file_path)}{work_dir}`を続けてください。"
        "一覧の対象リポジトリがこのセッションの作業ディレクトリと異なる場合は、"
        "`--work-dir`の値に対象リポジトリの絶対パスを指定してください。",
    )


VERIFICATION_NOTICE_BODY = (
    "応答の前に、`agent-toolkit:interpret-user-input/SKILL.md`"
    "「割り込み・訂正・中止」に従い、現物との比較の要否を判定してください。"
)
"""自由記述の検証の要否は発話の文面から選別せず、受領側が現物と比べて決める。  pyfltr: allow-comment"""
_UNDERSTAND_UTTERANCE_BODY = (
    "調査より先に「発話の理解」を伝えてください。"
    "送達は`agent-toolkit:confirm-with-user/references/delivery.md`「手段の選択」に従ってください。"
)
UNDERSTAND_UTTERANCE = NoticeText(_UNDERSTAND_UTTERANCE_BODY)
FREE_TEXT_ANSWER = NoticeText(
    VERIFICATION_NOTICE_BODY + "自由記述の回答も同節に従ってください。" + _UNDERSTAND_UTTERANCE_BODY,
)


def entry_work(*, work: str, mode: str | None) -> NoticeText:
    # 作業とモードは起動時に登録済みの名前から選ぶため、任意長の入力ではない。  pyfltr: allow-comment
    mode_notice = f"続く `{mode}` はモードの指定である。" if mode else ""
    return NoticeText(
        f"起動入力の先頭の語 `{work}` は作業の指定である。"
        f"スキル`agent-toolkit:{work}`を起動し、その手順に従ってください。"
        f"{mode_notice}指定の後ろにある本文だけを入力として扱ってください。"
    )


def free_text_task_launch(*, mode: str, document: str, role_name: str) -> NoticeText:
    # 次回の起動に使う役割名・パスは省略せず、長い時は共通の出力制限で全文を保存する。  pyfltr: allow-comment
    return NoticeText(
        f"`start`の`{mode}`で渡した`prompt`が`{document}`の手順を実行する命令を持つ。この警告では起動を止めていない。",
        "今回の起動結果を確認し、同じ作業を重複起動しないでください。"
        f"次にこの役割を起動する際は、`agents_server`の`start`へ`mode`を指定せず、`subagent_md_path={role_name}`と"
        "宣言済みの入力名だけを持つ`extra_params`を渡してください。"
        f"サーバー自身のプラグインルートとは別のバージョンの文書を使う場合だけ、`subagent_md_path`へ`{document}`を渡してください。",
    )


def task_launch_missing_inputs(*, error: str, expected_first: str, accepted: Sequence[str]) -> NoticeText:
    # 再起動に使う命令行と入力名は省略せず、長い時は共通の出力制限で全文を保存する。  pyfltr: allow-comment
    return NoticeText(
        error,
        f"欠けた入力を補い、1行目を`{expected_first}`、2行目以降を`<入力名>: <値>`の行と"
        "半角空白2字で字下げした続きの行だけにして起動し直してください。"
        f"受理する入力名: {', '.join(accepted)}。",
    )


def task_launch_extra_lines(
    *, document: str, expected_first: str, accepted: Sequence[str], violations: Sequence[str]
) -> NoticeText:
    shown = "\n".join(f"  {line}" for line in violations[:5])
    return NoticeText(
        f"`Agent`の本文が`{document}`を指しながら、1行目の命令と宣言済みの入力以外の行を含む。\n宣言外の行:\n{shown}",
        f"次回は1行目を`{expected_first}`とし、2行目以降は`<入力名>: <値>`の行と"
        "半角空白2字で字下げした続きの行だけにしてください。"
        f"受理する入力名: {', '.join(accepted)}。"
        "今回の起動結果を確認し、同じ作業を重複起動しないでください。次回の入力から宣言外の行を除いてください。",
    )


def _recover_utterance_record(*, component: str) -> str:
    return recover_from_failure(
        component=component,
        evidence="会話の原文と記録の診断",
        first_step="原文から現在の要求を確認して保持する",
        retry="発話を再送せず、欠けた記録だけを回復する",
    )


def utterance_record_failed(*, error: str) -> NoticeText:
    # どちらの記録も診断の詳細は復旧に必要なため、長い場合は共通の出力制限で全文を保存する。  pyfltr: allow-comment
    return NoticeText(
        f"今回のユーザー発話を、作業終了時の確認に使う記録へ残せなかった: {error}",
        _recover_utterance_record(component="発話の記録"),
    )


def utterance_work_contract_record_failed(*, error: str) -> NoticeText:
    return NoticeText(
        f"今回のユーザー発話と現行の作業契約との対応を記録できない: {error}",
        _recover_utterance_record(component="作業契約の記録"),
    )


def example_scope(*, is_investigation: bool) -> NoticeText:
    body = (
        "「発話の理解」では、対象の全体と例示を分けて示してください。"
        "`agent-toolkit:interpret-user-input/SKILL.md`"
        "「原文の保持と取り込み」に従い、原文の対象と例示の関係を判断してください。"
        "明示された限定は保ち、例示以外の候補を探してから範囲を確定してください。"
    )
    if is_investigation:
        body += (
            "調査へ着手する前に、読み取り専用の`explore`へ分担する案と自分で分割取得しながら続ける案を、"
            "起動・初回読込・検収・統合を含む総費用で比べてください。"
        )
    return NoticeText(body)


_INTAKE_BOUNDARY = (
    "`agent-toolkit:add-awi-by-user/SKILL.md`「セッション境界」の例外か、ユーザーが今回の要求で実施を明示した変更かを"
    "確かめてください。どちらでもなければAWIとして起草し、明示があればその要求を作業契約へ記録してから進めてください。"
)
INTAKE_PROMPT = NoticeText("作業は `add-awi-by-user` です。この発話に変更の依頼があれば、" + _INTAKE_BOUNDARY)


def intake_edit_target(*, path: str) -> NoticeText:
    # 編集対象のパスは省略せず、長い通知は共通の出力制限で全文を回収できる形にする。  pyfltr: allow-comment
    return NoticeText(f"作業は `add-awi-by-user` です。編集対象: {path!r}。" + _INTAKE_BOUNDARY)


CLOCK_MASKED_TIME = NoticeText(
    "時刻の一部が伏せ字になっている。観測値か推定と分かる時間帯を示す。",
    "根拠とする時計の出力を確かめてください。",
)

CLOCK_NOT_OBSERVED = NoticeText(
    "同じ呼出主体の対応する日時取得結果を確認できない。",
    "根拠とする時計の出力を確かめてください。",
)

CLOCK_TIME_MISMATCH = NoticeText(
    "明示された現在時刻が時計の値と離れている。",
    "時計の値を取得し直し、観測時点を確認してください。",
)

REPORT_DELIVERY_CONTINUED_AFTER_TEXT = NoticeText(
    "送達指定のある会話で、通常本文だけの応答の後、ユーザーの発話が無いままツール呼び出しが続いています。",
    "途中の報告は `send_to_user` で送ってからツールを呼び、通常の本文はターンの最後の回答だけにしてください。",
)

REPORT_DELIVERY_SHARED_WITH_TOOL = NoticeText(
    "送達指定のある会話で、ツール呼び出しと同じ応答に通常本文があります。",
    "後にツール呼び出しが続く報告や確認の前置きは `send_to_user` で送り、最後の回答は通常のテキストで書いてください。",
)

TASK_STOP_OWNER_UNCONFIRMED = NoticeText(
    "TaskStopの対象には、バックグラウンドタスクの所有記録も停滞検知完了記録も無い。",
    "自セッションが起動した対象はバックグラウンドタスクの所有記録に一致する識別子を指定してください。"
    "その他の対象は、`active_tool_uses`と`api_error`が無く活動が止まっていることを確かめて停滞を確定し、"
    "対象別の停滞検知完了記録を作成してからTaskStopを実行してください。"
    "ユーザーの介入では停止せず、採否を確定した差分を稼働中の担当へ追送してください。"
    "記録は`atk run-script record-stall-detection -- "
    "--session-id <現在のCLAUDE_CODE_SESSION_ID> --task-id <停止対象の完全なタスクID>`で作成し、"
    "終了コード0を返した対象だけを5分以内に停止してください。",
)

TASK_STOP_OWNER_MISMATCH = NoticeText(
    "起動を回復した主体と操作の呼出主体が異なる。",
    "起動時の主体から操作してください。",
)


_TASK_STOP_TARGETS_BODY = "停止対象: {targets}"


def task_stop_targets(*, targets: Sequence[str]) -> str:
    return _TASK_STOP_TARGETS_BODY.format(targets=_excerpt(", ".join(targets), 800))


SHELL_BLOCK_NOT_EXECUTED_NOTICE = (
    "このコマンドは全体が実行されていない。連結した他のコマンドの実行も、"
    "リダイレクトや出力オプションによるファイルの作成も行われていない。\n"
    "分割して再実行する場合は、前段が作るはずだったファイルの有無を確認してから後段を実行してください。"
)


_THROUGHPUT_FOLLOWUP_BODY = "次の報告で補ってください。{gap}"
_UPSTREAM_NOTICE_BODY = "上り通知: {visible}。 `atk agents wait` で受け取って対応してください。"
_UPSTREAM_NOTICE_OMITTED_BODY = "、ほか{omitted}担当"
_THROUGHPUT_FIGURES_BODY = "進捗点検の4件数: {figures}"
_THROUGHPUT_BOTTLENECKS_BODY = "進捗点検の律速: {bottlenecks}"
_THROUGHPUT_ACTIONS_NEEDED_BODY = (
    "該当条件（{conditions}）と、打ち手を報告してください。書式: 打ち手: 分類：対象；変更前→変更後。 分類: {categories}"
)


def throughput_report_followup(*, gap: str) -> str:
    return _THROUGHPUT_FOLLOWUP_BODY.format(gap=gap)


def upstream_notice_summary(*, arrivals: Sequence[str]) -> str:
    visible = "、".join(_excerpt(arrival, 160) for arrival in arrivals[:5])
    omitted = len(arrivals) - 5
    if omitted > 0:
        visible += _UPSTREAM_NOTICE_OMITTED_BODY.format(omitted=omitted)
    return _UPSTREAM_NOTICE_BODY.format(visible=visible)


def throughput_figures(*, figures: str) -> str:
    return _THROUGHPUT_FIGURES_BODY.format(figures=_excerpt(figures, 200))


def throughput_bottlenecks(*, bottlenecks: str) -> str:
    return _THROUGHPUT_BOTTLENECKS_BODY.format(bottlenecks=_excerpt(bottlenecks, 600))


def throughput_actions_needed(*, conditions: Sequence[str], categories: Sequence[str]) -> str:
    return _THROUGHPUT_ACTIONS_NEEDED_BODY.format(
        conditions=_excerpt("、".join(conditions), 300),
        categories=_excerpt("、".join(categories), 300),
    )


THROUGHPUT_ACTION_REPEATED_NOTICE = "前の区間と同じ条件が続いています。前の報告とは別の打ち手を実行して1行で報告してください。"


HOOK_OUTPUT_OVER_LIMIT_BODY = "hookの出力上限を超過。"
HOOK_OUTPUT_NO_SESSION_NOTICE = HOOK_OUTPUT_OVER_LIMIT_BODY + "会話IDが無いため詳細を保存できなかった。"
HOOK_OUTPUT_PATH_TOO_LONG_NOTICE = HOOK_OUTPUT_OVER_LIMIT_BODY + "詳細の保存先パスが長すぎるため参照を返せなかった。"
_HOOK_OUTPUT_SAVE_FAILED_BODY = HOOK_OUTPUT_OVER_LIMIT_BODY + "詳細を保存できなかった（{error_type}）。"
_HOOK_OUTPUT_REFERENCE_BODY = (
    HOOK_OUTPUT_OVER_LIMIT_BODY + "退避した本文: `{path}`。必要な通知を読むにはこのファイルを開いてください。"
)


def hook_output_save_failed(*, error_type: str) -> str:
    return _HOOK_OUTPUT_SAVE_FAILED_BODY.format(error_type=error_type)


def hook_output_reference(*, path: str) -> str:
    return _HOOK_OUTPUT_REFERENCE_BODY.format(path=path)


_UWI_ANSWERED_REPOSITORY_BODY = "リポジトリ{target_repo}に新たに回答されたUWIがある: {filenames}。"
_UWI_ANSWERED_NOTICE = (
    "{found}`agent-toolkit:manage-wi/references/answer-transitions.md`「回答後の状態遷移」に従って反映してください。"
)


def uwi_answered(*, answered: Mapping[str, Sequence[str]]) -> str:
    # 回答済みの全UWIを対象にするため、共通の出力制限で一覧の全文を退避する。 pyfltr: allow-comment
    found = "".join(
        _UWI_ANSWERED_REPOSITORY_BODY.format(target_repo=target_repo, filenames=", ".join(filenames))
        for target_repo, filenames in sorted(answered.items())
    )
    return _UWI_ANSWERED_NOTICE.format(found=found)


USER_OUTPUT_MAIN_ONLY = NoticeText(
    "メイン専用ツールのため実行していない。表示・圧縮・反映の成功として扱わない。",
    "結果本文を委譲元へ最終応答で返してください。",
)

USER_OUTPUT_CONFLICTING_BODY = NoticeText(
    "`message`と`body_ref`は同時に指定できない。",
    "いずれか一方を指定してください。",
)


def user_output_invalid_reference(*, diagnostic: str) -> NoticeText:
    return NoticeText(diagnostic, "同じ会話の拒否通知にある`body_ref`を指定してください。")


BACKGROUND_OUTPUT_INCOMPLETE = NoticeText(
    "未完了のバックグラウンドタスクが書き込む出力ファイルを読み取ろうとしている。",
    "読み取った途中経過は進捗の材料に限ってください。"
    "完了通知を受けた後に同じ出力ファイルを全量読み直してから結果として使ってください。",
)

SHELL_READ_DROPS_ERRORS = NoticeText(
    "読取・存在確認コマンドの標準エラーを`/dev/null`へ捨てるため、入力・パス・権限の異常の診断を失う。",
    "標準エラーの破棄を外して再実行してください。出力量は標準出力の対象限定・保存で抑え、"
    "標準エラーは呼び出し元へ残すか別ファイルへ保存し、別の呼び出しで読んでください。",
)

CONTAINER_WRITABLE_HOST_MOUNT = NoticeText(
    "`root`またはユーザー未指定のコンテナーへ、書き込み可能なホストのバインドマウントを渡している。"
    "生成物が`root`所有でホストに残り、実行中の`OS`アカウントで削除できなくなる可能性がある。",
    '元の起動のマウントを`--mount "type=bind,src=$PWD,dst=/source,readonly" '
    "--mount type=volume,dst=/work`にし、コンテナー内で`cp -a /source/. /work/`として専用領域で作業してください。"
    'ホストへ書く必要があれば`--user "$(id -u):$(id -g)"`で起動してください。'
    "非`root`実行の原則は`agent-basics:coding-standards/references/dockerfiles.md`「基本」を確認してください。"
    "正当な`root`実行は、所有者と回収方法を確認した上で継続してよい。",
)

GIT_STASH_SHARED = NoticeText(
    "`git stash`で作った共有の退避は、専用作業ツリーを片付けてもリポジトリに残ります。",
    "担当の差分は一時コミットにするか、元の作業ツリーに残したまま別の`専用worktree`へ移ってください。"
    "認可済みの既存差分の退避・復元には、作業用ブランチと退避物の手順に従ってください。",
)

GIT_COMMIT_SEPARATOR_MISSING = NoticeText(
    "`commit`の件名と本文の間の空行が欠けている。",
    "件名の次に空行を1行入れてください。",
)


def git_commit_work_item_filename(*, filename: str) -> NoticeText:
    return NoticeText(
        f"コミットメッセージに作業項目のファイル名（`{filename}`）が含まれている。",
        "公開するコミットへ作業項目のファイル名を書かないでください。"
        "メッセージから作業項目のファイル名を含む行を除いてください。",
    )


def git_commit_guidance(*, violations: Sequence[NoticeText]) -> NoticeText:
    # 修正箇所を特定するには全項目が要る。長い場合は共通の出力制限で全文を保存する。  pyfltr: allow-comment
    return NoticeText(
        "\n".join(item.body for item in violations),
        " ".join(item.fix for item in violations if item.fix is not None),
    )


def git_autosquash_ambiguous(*, flag: str, oid: str, revise: bool) -> NoticeText:
    action = (
        "amend/rewordのfixupを作らずautosquashを中止してください。"
        if revise
        else (f"`{flag}`を外し、`git commit -m '{'fixup' if flag == '--fixup' else 'squash'}! {oid}'` で作り直してください。")
    )
    return NoticeText(
        "未公開の履歴に同じ件名のコミットがあり、`autosquash`の統合先を一意に決められない。",
        action + " `agent-toolkit:commit-changes/references/history-rewrite.md`「fixupの実行上の制約」を参照してください。",
    )


def git_multiple_revisions(*, revisions: Sequence[str]) -> NoticeText:
    # 再実行するリビジョンを省略せず、長い場合は共通の出力制限で全文を回収できる形にする。  pyfltr: allow-comment
    return NoticeText(
        f"`git rev-parse`の単一リビジョン検証へ{len(revisions)}つのリビジョン（{'、'.join(revisions)}）を渡している。"
        "`--short`または`--verify`は1回に1つのリビジョンだけを受理し、複数指定は失敗する。"
        "`--quiet`によって診断と終了コードが変わるため、終了コード128とは限らない。",
        "元の`--short`・`--short=<長さ>`・`--verify`などのオプションを保ち、リビジョンごとに"
        "`git rev-parse <元のオプション> <revision>`を個別に実行して入力と出力の対応を保ってください。",
    )


_LOCKFILE_EDIT_FIX = {
    "uv.lock": "依存の追加には`uv add`、削除には`uv remove`を使ってください。",
    "pnpm-lock.yaml": "依存の追加には`pnpm add`、削除には`pnpm remove`を使ってください。",
    "package-lock.json": "依存の追加には`npm install <pkg>`を使ってください。",
    "yarn.lock": "依存の追加には`yarn add`を使ってください。",
    "Cargo.lock": "依存の追加には`cargo add`を使ってください。",
    "mise.lock": "ツール管理には`mise use`・`mise install`を使ってください。",
    "generated": "このパスを直接編集せず、パッケージ管理ツールで再生成してください。",
}
_MANIFEST_EDIT_FIX = {
    "pyproject.toml": (
        "`[project.dependencies]`・`[project.optional-dependencies]`の編集は、"
        "`uv.lock`を同期させるため`uv add`・`uv remove`を使ってください。"
        "`[tool.*]`とバージョンの編集はそのまま進めてよい。"
    ),
    "package.json": (
        "依存の編集は、`pnpm-lock.yaml`を同期させるため`pnpm add`・`pnpm remove`を使ってください。"
        "`scripts`とメタデータの編集はそのまま進めてよい。"
    ),
}


def lockfile_edit(*, tool_name: str, label: str, paths: Sequence[str]) -> NoticeText:
    # 再生成の対象を特定できるよう、長い一覧も共通の出力制限で全文を回収できる形にする。  pyfltr: allow-comment
    quoted_paths = "、".join(f"`{path}`" for path in paths)
    return NoticeText(
        f"{tool_name}によるロックファイル・生成物の直接編集を検出した。対象: {quoted_paths}",
        _LOCKFILE_EDIT_FIX[label],
    )


def manifest_edit(*, tool_name: str, label: str) -> NoticeText:
    return NoticeText(f"`{tool_name}`で`{label}`の依存の節を編集しようとしている。", _MANIFEST_EDIT_FIX[label])


def replacement_character(*, tool_name: str, field: str, value: str, position: int) -> NoticeText:
    sample = value[max(0, position - 10) : position + 11]
    return NoticeText(
        f"`{tool_name}.{field}`にU+FFFD（文字化け）を検出した。文脈: {sample!r}",
        "U+FFFDを意図した文字へ置き換えて再実行してください。",
    )


def search_options_after_terminator(*, label: str, options: Sequence[str]) -> NoticeText:
    # 移動対象のオプションは全て必要なので、長い場合は共通の出力制限で全文を保存する。  pyfltr: allow-comment
    return NoticeText(
        f"`{label}`のオプション終端`--`の後ろにオプション（{'、'.join(options)}）がある。"
        "`--`の後ろは全てデータとして扱われるため、これらはパスとして解釈され、"
        "存在しないパスとして失敗するか、エラーを出力せずに結果を限定する。",
        "そのコマンド自身のオプションを`--`より前へ移し、`--`の後ろには検索パターンとパスだけを置いて再実行してください。"
        "`-`で始まるパスを渡す場合は`./`を前置してください。",
    )


def atk_output_loss(
    *, is_wait: bool, shell_background: bool, output_pipe: bool, redirected: bool, host_background: bool
) -> NoticeText:
    label = "atk agents wait" if is_wait else "atk"
    causes = []
    removals = []
    if shell_background:
        causes.append("シェルの`&`によるバックグラウンド実行")
    if output_pipe:
        causes.append("atkから後段へ出力を渡すパイプ")
    elif redirected:
        causes.append("出力のリダイレクト")
    if output_pipe or redirected:
        removals.append("パイプまたはリダイレクト")
    if shell_background:
        removals.append("シェルの`&`")
    action = "と".join(removals) + f"を外して`{label}`を単独で発行してください。"
    if output_pipe or redirected:
        action += "長い出力は`atk`が示す保存先から読んでください。"
    if shell_background:
        action += (
            "`Claude Code`でバックグラウンドで待つ場合は`Bash`の`run_in_background`を使い、"
            "返されたタスクの識別子で結果を受領してください。"
            if host_background
            else "待機は単独のフォアグラウンド実行とし、CLI自身の期限で返る結果と終了コードを同じターン内に回収してください。"
            "`Claude Code`の`Bash`では`timeout=600000`を指定し、未終了なら同じコマンドを再発行してください。"
        )
    return NoticeText(
        f"`{label}`の結果と終了状態を直接受領できない入力（{'、'.join(causes)}）を検出した。",
        action,
    )


PROCESS_OWNER_NOT_CONFIRMED = NoticeText(
    "blocked: パターン一致によるプロセス終了（`pkill`／`killall`）は、対象プロセスの所有を確認できないため禁止する。",
    "自身が起動しPIDで特定したプロセスに対して`kill <PID>`を使ってください。"
    "遮断対象はコマンド名・起動引数・コマンド置換・変数展開したコマンド名・実行名の本文に限る。"
    "検索・表示するだけなら、そのコマンドの引数へ語を移すか、`p[k]ill`のように文字クラスで書いてください。",
)

PROCESS_SEARCH_MATCHES_SELF = NoticeText(
    "`pgrep -f`のパターンがこのコマンド自身の本文に一致するため、コマンドを実行するシェル自身を検出し、待機や判定が誤る。",
    "自身が起動したプロセスは起動時のPID（`$!`）か、"
    "ホストのバックグラウンド実行・`atk agents wait`の識別子で待ってください。"
    "プロセスの一覧が必要なら、`[p]ytest`のように先頭の1文字を文字クラスで書き、パターンが本文に一致しない形にしてください。",
)

PROCESS_LOOP_ROTATION_EXIT_MISSING = NoticeText(
    "統括の交代は予約済みだが、終了操作を確認できない。",
    "配下の終了を待たず、報告を再送せずに、`atk agents-exit-session`で終了してください。",
)

PROCESS_LOOP_FINISHED_EXIT_MISSING = NoticeText(
    "報告用の`UWI`は保存済みだが、巡回統括の終了操作を確認できない。",
    "未送達の報告があれば送達し、送達済みなら再送せず、`atk agents-exit-session`で終了してください。",
)

COMMIT_TARGET_FROM_ENV_UNRESOLVED = NoticeText(
    "環境変数で変更されたコミット先のリポジトリを解決できない。",
    "対象の指定には`git -C`か`--git-dir`を使い、対象を選ぶ環境変数の代入を外して再実行してください。",
)

REPOSITORY_AUTHORIZATION_UNAVAILABLE = NoticeText(
    "リポジトリの編集可否を確認できない。",
    "`atk config repos list`で設定の診断を確認し、登録を直して再実行してください。",
)

COMMIT_REPOSITORY_UNRESOLVED = NoticeText(
    "コミット先のリポジトリを解決できない。",
    "作業ディレクトリと`git -C`の値を実在する絶対パスで指定して再実行してください。",
)
GIT_WORKTREE_UNCONFIRMED = NoticeText(
    COMMIT_REPOSITORY_UNRESOLVED.body,
    "対象が実在するGit作業ツリーであることを確認して再実行してください。",
)
ORCHESTRATOR_REPOSITORY_DENIAL_PREFIX = "巡回の統括は登録リポジトリ"


def orchestrator_repository_denial(*, repo_id: str) -> NoticeText:
    return NoticeText(
        f"{ORCHESTRATOR_REPOSITORY_DENIAL_PREFIX}{repo_id}とその作業ツリーを直接変更しない。",
        "編集・検証・統合はレーン担当へ、`push`・リリースは公開担当へ指示してください。"
        "終わったレーンの回収は`atk lane delete`か`git worktree remove`で行えます。",
    )


def repository_edit_restriction(*, repo_id: str, edit: str | None) -> NoticeText:
    if edit == "awi":
        fix = (
            "直接編集せず、`agent-toolkit:draft-wi/SKILL.md`を全文読んでください。"
            f"同書の手順に従い、対象リポジトリに`{repo_id}`を指定してAWIを投入してください（cloneは不要）。"
        )
    elif edit == "deny":
        fix = "編集せず、必要な変更をユーザーへ報告してください。"
    else:
        fix = (
            "未登録のため、`agent-toolkit:confirm-with-user/SKILL.md`"
            "「未登録リポジトリの編集」に従って登録を確認してください。"
            f"承認後に`atk config repos add {shlex.quote(repo_id)} --edit allow`を実行してください。"
        )
    return NoticeText(f"リポジトリ`{repo_id}`は{edit or '未登録（既定の`deny`）'}のため直接編集できない。", fix)


FINAL_REPLY_WITHOUT_SCREEN = NoticeText(
    "この実行は画面が無いため、ユーザー向けの本文は最終応答に書いてください。",
)

DELEGATED_COMPACT_NOTICE = "作業を再開する前に次を読み直してください: "


def subagent_entry(*, playbook: str) -> NoticeText:
    return NoticeText(f"委譲を受けた担当である。作業の前に、委譲先の入口`{playbook}`を全文読んでください。")


def delegated_compaction(*, playbook: str, contract: str | None, whole_contract: str | None, handoff: str | None) -> NoticeText:
    # すべてのパスを示し、通知が長い時は共通の出力制限で全文を保存する。  pyfltr: allow-comment
    targets = [f"委譲先の入口`{playbook}`", "起動の入力が示した役割文書"]
    if contract is not None:
        targets.insert(0, f"目的を見返すための自身の作業契約`{contract}`（現在の依頼）")
    if whole_contract is not None:
        targets.append(f"上位の目的と現行の制約を見失わないための全体作業契約`{whole_contract}`")
    if handoff is not None:
        targets.append(f"自身の引き継ぎ記録`{handoff}`")
    return NoticeText(DELEGATED_COMPACT_NOTICE + "、".join(targets) + "。")


def claude_conversation_source(*, command: str | None) -> NoticeText:
    if command is None:
        return NoticeText(
            "会話の原文の所在を入力から取得できない。`CLAUDE_CODE_SESSION_ID`を確認し、"
            "`atk run-script session-review-evidence -- --claude-session-id <確認したID> --user-events`で取得してください。"
        )
    return NoticeText(f"この会話の原文が必要な場合は`{command}`で取得してください。")


def batch_analysis_record(*, path: str, missing: Sequence[str] | None) -> NoticeText:
    # 未完了の対象を伝える一覧が長い時は、共通の出力制限で全文を保存する。  pyfltr: allow-comment
    if missing is None:
        return NoticeText(
            f"`batch`の分析記録: `{path}`。"
            "記録が無ければ `atk run-script session-review-state -- prepare-analysis` を実行してください。"
        )
    return NoticeText(f"`batch`の分析記録: `{path}`。未完了の対象: {', '.join(missing) if missing else 'なし'}。")


ENTRY_START_NOTICE = "作業を始める前に、スキル`agent-toolkit:atk-mode`を起動してください。"
ENTRY_COMPACT_NOTICE = (
    "作業を再開する前にスキル`agent-toolkit:atk-mode`を起動し直してください。"
    "進めていた作業のスキルは、次に行う操作・判断の条件に該当した時に起動し直してください。"
)
CODEX_ENTRY_READ_NOTICE = (
    "最初に規範を読む時から、資料の大きさを確かめ、内側のコマンドと外側のセルの両方の出力上限に収まる範囲で取得してください。"
    "複数の資料を1回の取得に連結せず、省略されたら未取得の範囲だけを読み直してください。"
)
BACKGROUND_TASKS_DISABLED_NOTICE = (
    "この`Claude Code`では`Bash`のバックグラウンド実行が無効で、`run_in_background`は使えない。"
    "バックグラウンド指定を試さないでください。"
    "`agents_server`の待機は単独の`atk agents wait`へ`Bash`の`timeout=600000`を指定してフォアグラウンドで実行し、"
    "結果と終了コードを回収してください。未終了で返った場合は同じコマンドを再発行してください。"
    "`sleep`や独自の待機ループで代替しないでください。"
)

QUESTIONS_WITH_TOOL = NoticeText(
    "その場で回答を求める質問・選択には、ツール一覧にあれば`AskUserQuestion`を使ってください。"
    "後にツール呼び出しが続く本文は、使える場合は`send_to_user`で送ってください。"
    "最後の回答は通常のテキストで書き、送った本文を繰り返さないでください。",
)

AFTER_CONTEXT_COMPACTION = NoticeText(
    "会話が圧縮された。作業契約と会話の要約で、作業の目的と現行の依頼を復元してください。"
    "再開時に案内された資料を読み、ほかの資料は次に行う操作・判断の条件に該当した時に読んでください。",
)


_STARTUP_RESERVATION_FAILURE_BODY = (
    "{error}。起動側のワーカーのログを読み、`atk wi process-loop status`で予約を確認してください。"
    "原因の解消後は`atk wi process-loop resume ID`で再予約してください。"
    "取り消す場合は`atk wi process-loop resume-cancel`を使ってください。"
)
_STARTUP_REPOSITORY_FAILURE_BODY = (
    "リポジトリ設定を確認できない: {error}。`atk config repos list`で診断を確認してください。"
    "編集可否が確定するまで直接編集しないでください。"
)
_STARTUP_INPUT_REFERENCE_BODY = "起動入力ファイル: {escaped_path}。全文を読んでください。"


def startup_reservation_failure(*, error: str) -> str:
    return _STARTUP_RESERVATION_FAILURE_BODY.format(error=_excerpt(error, 400))


def startup_repository_failure(*, error: str) -> str:
    return _STARTUP_REPOSITORY_FAILURE_BODY.format(error=_excerpt(error, 400))


def startup_input_reference(*, escaped_path: str) -> str:
    return _STARTUP_INPUT_REFERENCE_BODY.format(escaped_path=escaped_path)


def session_temp(*, path: str) -> NoticeText:
    # 案内どおりに操作するには完全なパスが要るため、共通の出力制限で全文を回収できる形にする。  pyfltr: allow-comment
    return NoticeText(
        f"このセッションのmanaged-temp: {path}\n"
        "一時ファイルは直下へ置いてください。`/tmp`は使わないでください。"
        "テスト・ツールは`TMPDIR`などの一時領域の環境変数を変えずに実行してください。"
        "委譲先のmanaged-temp・専用一時領域の通知を優先してください。"
        "未通知ならこの領域を指定してください。指定の入出力ファイルは読み書きしてよい。"
    )


def subagent_temp(*, path: str, session_path: str) -> NoticeText:
    # 両方のパスが必要なため、長い通知は共通の出力制限で全文を回収できる形にする。  pyfltr: allow-comment
    return NoticeText(
        f"このサブエージェント専用の一時領域: {path}\n"
        "一時ファイルはこの領域の直下へ置いてください。`/tmp`は使わないでください。"
        "テスト・ツールは`TMPDIR`などの一時領域の環境変数を変えずに実行してください。"
        f"親のセッションのmanaged-temp: {session_path}\n"
        "親の領域は、委譲元が個別に指定した入力や出力のファイルの読み書きに使ってよい。"
    )


def claude_code_mode_synced(*, path: str, variable: str, value: str) -> NoticeText:
    # 変更した設定を特定できるようパスを省略せず、長い時は共通の出力制限に任せる。  pyfltr: allow-comment
    return NoticeText(
        f"共有設定`claude_code_mode`に合わせて`{path}`の`env.{variable}`を"
        f'`"{value}"`へ書き換えた。素の`claude`では次の起動から反映される。'
    )


def codex_notice_reference(*, path: str) -> NoticeText:
    # 完全なパスが通知枠に収まらない場合は呼び出し側で保存を見送り、その理由を案内する。  pyfltr: allow-comment
    return NoticeText(f"{CODEX_NOTICE_REFERENCE_PREFIX}{path}", "保存した通知を取得し、必要な対処を行ってください。")


def codex_notice_unavailable(
    *, problem: Literal["session", "path", "storage"], operation_denied: bool, error_type: str = ""
) -> NoticeText:
    reasons = {
        "session": ("会話IDが無いため保存できなかった。", "hook入力の会話ID"),
        "path": ("保存先のパスが通知枠を超えた。", "短いパスに収まる配置"),
        "storage": (f"通知の一時保存に失敗した（{error_type}）。", "保存先の権限と空き容量"),
    }
    cause, check = reasons[problem]
    retry = (
        "元の操作の未適用を確認できた場合だけ再試行してください。"
        if operation_denied
        else "元の操作は再発行せず、通知だけを回復してください。"
    )
    return NoticeText(
        f"{cause} 詳細は未配送。",
        f"`agent-toolkit:run-commands/references/managed-temp.md` を読み、{check}を確認してください。{retry}",
    )


SKILL_TRIAL_SAVE_TARGET_MISSING = NoticeText(
    "観測用の`run-skill`の保存先を確認できない。",
    "報告を保存せず、起動元で実行記録と隔離環境を確認してください。",
)


def skill_report_unsaved(*, playbook: str) -> NoticeText:
    # 読む資料を一意に特定するため、長いパスは共通の出力制限で全文を回収できる形にする。  pyfltr: allow-comment
    return NoticeText(
        "`atk run-skill`が起動したこのセッションで、この実行の報告用UWIの保存（コミットと必要なプッシュ）を確認できない。\n"
        "作業の完了・未完了は判定していない。",
        f"残る工程を進めた上で、完了報告の手順書`{playbook}`を全文読み、"
        "その手順で報告用UWIを保存してコミット・プッシュしてください。"
        "前提不足などで完了できない場合も、未完了の内容を報告用UWIへ保存してから終えてください。",
    )


TASK_COMPLETION_RESUMED = NoticeText(
    "このターンは`Claude Code`のバックグラウンドタスク完了の自動通知で始まった。"
    "ユーザーの発話ではない。"
    "通知が示す保存出力と終了状態を回収し、未終了の担当には有効な待機か自動再開を保ってください。"
    "前のターンの終了は、このターンのツール操作を禁じない。",
)


def queued_task_results(*, items: Sequence[tuple[str, str | None]], agent_tasks: bool) -> NoticeText:
    # 結果回収に必要な識別子とパスは省略せず、長い場合は共通の出力制限で全文を保存する。  pyfltr: allow-comment
    listed = "\n".join(
        f"- task-id: {task_id}" if path is None else f"- task-id: {task_id} 出力ファイル: {path}" for task_id, path in items
    )
    if agent_tasks:
        return NoticeText(
            f"完了済みの`Agent`または`Task`の返却通知が未配送である。\n{listed}",
            "返却通知が配送されたら、その本文を結果として扱ってください。再取得は不要です。",
        )
    fix = recover_from_failure(
        component="完了タスクの出力取得",
        evidence="タスクの識別子と出力先が未通知という診断",
        first_step="タスクの状態と保存runを照会して出力先を探してください",
        retry="タスクは再起動しないでください。取得だけを再試行してください",
    )
    return NoticeText(
        f"完了済みのバックグラウンドタスクの通知が未配送である。\n{listed}",
        "出力ファイルがある対象は全量を読み、工程を進めてください。出力先がない対象は次の手順で回復してください。" + fix,
    )


USER_PROMPT_RESPONSE_MISSING = NoticeText(
    "人間の発話の後に、ユーザーへ届いた応答本文が無い。",
    "伝える予定だった回答・判断・確認結果を最後の応答本文に書いてください。",
)

_PERMISSION_DENIAL_COMMON = "`agent-toolkit:handle-permission-denial/SKILL.md`「共通判断」から始めてください。"


def permission_denial(*, main_agent: bool) -> NoticeText:
    guidance = (
        " classifierの拒否を偽陽性と判断できる場合は、同書「偽陽性と判断できる拒否への対応」に従ってください。"
        "具体的な承認と実際の操作が一致し、既存の承認を適用できる時は質問しないでください。"
        "適用できなければ同じ操作を再試行せず、拒否の事実と偽陽性の根拠を伝え、"
        "`AskUserQuestion`で「偽陽性として実行を承認する」「該当の操作を撤回する」"
        "「サブエージェント側でレビューを終えてから判断する」の3択で認可だけを尋ねてください。"
        if main_agent
        else " 拒否の対象・操作・診断と必要な認可を委譲元へ報告してください。自分では質問や再試行をしないでください。"
    )
    return NoticeText("ホストがツール呼び出しを拒否した。", _PERMISSION_DENIAL_COMMON + guidance)
