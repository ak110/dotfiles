"""フック通知の定型文と次の操作。条件と差し込み値の組み立ては notice_render に置く。  pyfltr: allow-comment"""

from agent_toolkit._hooks.notice import NoticeText

# 回答の言語と完了  # pyfltr: allow-comment
LANGUAGE_FINAL_REPLY = NoticeText(
    "最後の本文を日本語の説明として判定できない。",
    "次の回答は通常のテキストで日本語で書いてください。"
    "途中で送った内容は翻訳や要約で繰り返さず、引用・入力素材はそのまま残してください。",
)
DECISION_REQUEST = NoticeText(
    "最後の本文に判断を求める表現があります。",
    "確定した事実と採用済みWIを確認し、技術判断か既決事項なら回答不要と訂正して自分で処置してください。"
    "必要な問いは`agent-toolkit:confirm-with-user`の「手段の選択」に従い、重複確認を防ぐため既に届いた問いや報告は繰り返さないでください。",
)
COMPLETION_VERIFY = NoticeText(
    "作業契約に未検証の項目が残っている。",
    "完遂事項の「未検証」を原要求と照合し、許された検証を実行して結果を確かめてください。"
    "続行できなければ`agent-toolkit:report-to-user`の「終了方法の分岐」に従ってください。",
)
COMPLETION_RECOVER = NoticeText(
    "伝言を送れず、回復の結果が未確認です。",
    "同じ拒否の反復を防ぐため拒否された操作は繰り返さず、指摘には先に`agent-basics:bugfix`を適用してください。"
    "許された引き継ぎを行い、到達点と未達を確かめてください。続行不能なら`agent-toolkit:report-to-user`の「終了方法の分岐」に従ってください。",
)
COMPLETION_REPORT = NoticeText(
    "今回の成果に対する作業完了報告が残っています。",
    "済んだ操作は繰り返さず、原要求と成果・残件を照合し、`agent-toolkit:report-to-user`の書式で報告を届けてください。"
    "待機・中止・続行不能なら「終了方法の分岐」に従ってください。",
)
COMPLETION_SAVE = NoticeText(
    "今回の成果に対する報告用UWIの保存が完了していません。",
    "`agent-toolkit:report-to-user`に従い、既存の報告を確認して保存と同期を終え、ファイル名を知らせてください。",
)
COMPLETION_FILENAME = NoticeText(
    "報告用UWIの保存は済んでいます。",
    "重複作成を防ぐためUWIは作り直さず、保存したファイル名だけを知らせてください。",
)
COMPLETION_SENT = NoticeText(
    "今回の完了報告は送達済みです。",
    "重複表示を防ぐため同じ内容は再送せず、残る終了操作だけを進めてください。",
)
COMPLETION_NO_SESSION = NoticeText(
    "完了報告の会話を特定できない。",
    "この会話の送達ツールを読み直してください。",
)
COMPLETION_DELEGATION_UNAVAILABLE = NoticeText(
    "委譲結果の回収状況を確認できない。",
    "未確認の結果があれば、その旨を報告に含めてください。",
)
PROGRESS_SELF_CHECK_MAIN = (
    "通知時刻は点検結果ではない。完成条件の根拠と残工程を照合し、差があれば記録を更新して未達と処置を報告してください。"
)

# 進捗、委譲の待機と観測  # pyfltr: allow-comment
PROGRESS_SELF_CHECK_DELEGATED = (
    "取得済みの完成条件の根拠と残工程を照合してください。委譲元の判断が必要な差は直上へ通知してください。"
)
PROGRESS_SELF_CHECK_REPEAT = "同じ手順で進捗を点検してください。"
PROGRESS_SELF_CHECK_RECORDS = (
    "`agent-toolkit:report-to-user/SKILL.md`「進捗点検」の手順で、繰り返し読む作業記録の重複も確かめてください。"
)
TRUNCATED_OUTPUT_GUIDANCE = (
    "この出力は省略された。二重作用を防ぐため状態を変えるコマンドは再実行せず、保存された出力か照会のコマンドで結果を確かめてください。"
    "読み取りは、元の量が20,000トークン以下で全体が要るなら、そのコマンドだけを1つのセルで"
    "内側の`exec_command`と外側の`functions.exec`の`max_output_tokens`をともに20,000にして1回だけ取り直してください。"
    "それを超えるか一部だけが要るなら、資料の行数を別に確かめ、欠けた範囲だけを行番号で取ってください。"
    "複数のコマンドをまとめたセルなら、欠けた読み取りのコマンドだけを、コマンドごとに別のセルで取り直してください。"
    "詳細は`agent-toolkit:host-codex/SKILL.md`「出力の上限と省略時の取り直し」にある。"
    "不要な中断を防ぐため、担当内で回収できる出力省略は続行できない理由にせず上記手順で欠けた範囲を取得して作業を続ける。"
)

# 実装の結果と巡回  # pyfltr: allow-comment
COMPLETION_EXIT_REQUIRED = NoticeText(
    "このターンで完了報告を送達したが、自動終了の要求を呼んでいない。",
    "`atk agents-exit-session --after-completion`を実行してください。"
    "終了するかは同コマンドとターン終了時の判定が決めるため、その出力に従ってください。",
)

# コマンド・ファイル・起動入力  # pyfltr: allow-comment
SUBAGENT_EMPTY_RESULT = NoticeText(
    "委譲元へ返す最終応答の本文が空である。",
    "委譲元で成果・判断・未達を確認してください。",
)
VERIFICATION_FAILURE_OBSERVED = NoticeText(
    "検証・CIの失敗を観測した。",
    "失敗の診断を確かめ、`agent-basics:bugfix`の適用条件に従って対処してください。",
)
ROOT_CAUSE_BUGFIX_NOT_STARTED = NoticeText(
    "`## 原因分析`を書く前に、この文脈で`agent-basics:bugfix`の起動を確認できない。",
    "`agent-basics:bugfix`を起動し、その手順で原因と類似見直しの範囲を確かめてから原因分析を書いてください。",
)
DRAFT_WI_NOT_READ = NoticeText(
    "この文脈で`agent-toolkit:draft-wi`の起動を確認できないまま、`atk wi add`でAWIを保存しようとしている。",
    "保存の前に`agent-toolkit:draft-wi`を起動し、「直接起草と独立した検収の選択」で起草者と検収者を決めてください。"
    "ユーザーから起票を頼まれた場合は`add-awi-by-user`を使ってください。"
    "保存を終えていたら、保存したAWIを同節の条件で判定し、当たれば独立した担当の検収に出して、"
    "指摘を`atk wi edit`で反映してください"
    "（別の担当が起草し委譲元が検収した原稿には重ねない）。",
)
CORRECTION_CLASSIFICATION_MISSING = NoticeText(
    "直近のユーザー発話への応答に、有効な`分類:`の行を確認できない。",
    "`agent-toolkit:atk-mode`「発話を受けた最初の応答」に従い、発話の理解に`分類:`の行を添えてください。",
)
CORRECTION_BUGFIX_NOT_STARTED = NoticeText(
    "`分類:`に是正を含む応答の後、直近のユーザー発話以降に`agent-basics:bugfix`の起動を確認できない。",
    "`agent-toolkit:interpret-user-input`の「不具合・仕様不備の指摘」で論点を確認し、該当する指摘は診断の前に"
    "`agent-basics:bugfix`を起動してください。",
)
RECURRENCE_REVIEW_NOT_STARTED = NoticeText(
    "是正に分類した直近のユーザー発話の後、`再発防止:`を含む報告を、独立した検収の担当（役割`recurrence-review`）を"
    "起動せずに送った。",
    "`agent-toolkit:delegate/roles/recurrence-review.parent.md`で検収の担当を起動し、指摘を直してから報告し直してください。",
)
INTAKE_REQUEST_NOT_STARTED = NoticeText(
    "作業`add-awi-by-user`の起動後に、`agent-toolkit:intake-request`の起動を確認できないまま"
    "`atk wi add`を実行しようとしている。",
    "エージェントは`agent-toolkit:intake-request`を起動し、ユーザーの便益から方針と範囲を確かめてください。"
    "保存済みなら本文を読み戻して必要な箇所を直し、未保存なら見直した原稿を保存してください。",
)

# タスク起動と発話  # pyfltr: allow-comment
VERIFICATION_NOTICE_BODY = (
    "応答の前に、`agent-toolkit:interpret-user-input/references/resolve-user-input.md`"
    "「割り込み・訂正・中止」に従い、現物との比較の要否を判定してください。"
)
_UNDERSTAND_UTTERANCE_BODY = (
    "調査より先に「発話の理解」を伝えてください。送達は`agent-toolkit:confirm-with-user`「手段の選択」に従ってください。"
)
UNDERSTAND_UTTERANCE = NoticeText(_UNDERSTAND_UTTERANCE_BODY)
# 自由記述の検証の要否は発話の文面から選別せず、受領側が現物と比べて決める。  pyfltr: allow-comment
FREE_TEXT_ANSWER = NoticeText(
    VERIFICATION_NOTICE_BODY + "自由記述の回答も同節に従ってください。" + _UNDERSTAND_UTTERANCE_BODY,
)
_INTAKE_BOUNDARY = (
    "`agent-toolkit:add-awi-by-user/SKILL.md`「セッション境界」の例外か、ユーザーが今回の要求で実施を明示した変更かを"
    "確かめてください。どちらでもなければAWIとして起草し、明示があればその要求を作業契約へ記録してから進めてください。"
)

# 実行の停止と進捗の報告  # pyfltr: allow-comment
INTAKE_PROMPT = NoticeText(
    "直前の作業は `add-awi-by-user` です。独立した依頼なら目的から作業を選び直し、"
    "`agent-toolkit:report-to-user/references/termination-evidence.md`で開始を記録してください。"
    "起票の続きで変更を頼まれた場合は、" + _INTAKE_BOUNDARY
)
INTAKE_PROMPT_START_REQUEST = NoticeText(
    INTAKE_PROMPT.body,
    "依頼の方針を組む前に`agent-toolkit:intake-request`を起動してください。",
)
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
SCOPE_DELIVERY_UNCONFIRMED = NoticeText(
    "この発話の理解は送達結果を確認できていません。未表示とは限りません。",
    "重複表示と無断変更を防ぐため同じ本文は再送せず、ユーザーだけが決める未確定の範囲は反映しないでください。"
    "確定した範囲は続け、判断が要る部分だけを確認してください。",
)
SCOPE_DELIVERY_UNCONFIRMED_WITH_UWI = NoticeText(
    SCOPE_DELIVERY_UNCONFIRMED.body + "この会話には回答待ちとして記録されたUWIがあります。",
    "既存のUWIの回答状況と対象範囲を確認し、重複質問を防ぐため同じ質問は送り直さないでください。"
    "未回答の判断に依存する変更だけを保留し、確定した範囲は続けてください。",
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
    "途中成果の喪失を防ぐためユーザーの介入では停止せず、採否を確定した差分を稼働中の担当へ追送してください。"
    "記録は`atk run-script record-stall-detection -- "
    "--session-id <現在のCLAUDE_CODE_SESSION_ID> --task-id <停止対象の完全なタスクID>`で作成し、"
    "終了コード0を返した対象だけを5分以内に停止してください。",
)
TASK_STOP_OWNER_MISMATCH = NoticeText(
    "起動を回復した主体と操作の呼出主体が異なる。",
    "起動時の主体から操作してください。",
)
SUBAGENT_MONITOR_LAUNCHED = NoticeText(
    "委譲先が`Monitor`を起動した。結果を返した後も`Monitor`の通知が委譲先を再開させ、委譲元へ同じ結果が重ねて届く。",
    "待つ対象を止めた時と結果を返す前に、この`Monitor`を`TaskStop`で止めるか完了を回収してください。",
)
_TASK_STOP_TARGETS_BODY = "停止対象: {targets}"
SHELL_BLOCK_NOT_EXECUTED_NOTICE = (
    "このコマンドは全体が実行されていない。連結した他のコマンドの実行も、"
    "リダイレクトや出力オプションによるファイルの作成も行われていない。\n"
    "分割して再実行する場合は、前段が作るはずだったファイルの有無を確認してから後段を実行してください。"
)
_UPSTREAM_NOTICE_BODY = "上り通知: {visible}。 `atk agents wait` で受け取って対応してください。"
_UPSTREAM_NOTICE_OMITTED_BODY = "、ほか{omitted}担当"
HOOK_OUTPUT_OVER_LIMIT_BODY = "hookの出力上限を超過。"
HOOK_OUTPUT_NO_SESSION_NOTICE = HOOK_OUTPUT_OVER_LIMIT_BODY + "会話IDが無いため詳細を保存できなかった。"
HOOK_OUTPUT_PATH_TOO_LONG_NOTICE = HOOK_OUTPUT_OVER_LIMIT_BODY + "詳細の保存先パスが長すぎるため参照を返せなかった。"
_HOOK_OUTPUT_SAVE_FAILED_BODY = HOOK_OUTPUT_OVER_LIMIT_BODY + "詳細を保存できなかった（{error_type}）。"

# 出力の上限、回答通知と報告  # pyfltr: allow-comment
_HOOK_OUTPUT_REFERENCE_BODY = (
    HOOK_OUTPUT_OVER_LIMIT_BODY + "退避した詳細: `{path}`。通知の詳細が必要ならこのファイルを開いてください。"
)
_UWI_ANSWERED_REPOSITORY_BODY = "リポジトリ{target_repo}に新たに回答されたUWIがある: {filenames}。"
_UWI_ANSWERED_NOTICE = "{found}`agent-toolkit:manage-wi/SKILL.md`「回答後の状態遷移」に従って反映してください。"
USER_OUTPUT_MAIN_ONLY = NoticeText(
    "メイン専用ツールのため実行していない。表示・圧縮・反映の成功として扱わない。",
    "結果本文を委譲元へ最終応答で返してください。",
)
USER_OUTPUT_CONFLICTING_BODY = NoticeText(
    "`message`と`body_ref`は同時に指定できない。",
    "いずれか一方を指定してください。",
)
BACKGROUND_OUTPUT_INCOMPLETE = NoticeText(
    "未完了のバックグラウンドタスクが書き込む出力ファイルを読み取ろうとしている。",
    "読み取った途中経過は進捗の材料に限ってください。"
    "完了通知を受けた後に同じ出力ファイルを全量読み直してから結果として使ってください。",
)
PYFLTR_SHORT_STATIC_FILE = NoticeText(
    "`--short-static`の直後のファイルを検査名として消費し、検査対象から外します。対象が0件なら全体を検査します。",
    "`--short-static=<検査名> <ファイル>`の形で、検査名と対象ファイルを分けてください。",
)
SHELL_READ_DROPS_ERRORS = NoticeText(
    "読取・存在確認コマンドの標準エラーを`/dev/null`へ捨てるため、入力・パス・権限の異常の診断を失う。",
    "次回の呼び出しでは標準エラーの破棄を外してください。出力量は標準出力の対象限定・保存で抑え、"
    "標準エラーは呼び出し元へ残すか別ファイルへ保存し、別の呼び出しで読んでください。",
)
BACKUP_COPY_OUTSIDE_TEMP = NoticeText(
    "一時領域（managed-temp）の外へ退避の複製（名前に`.bak`・`.orig`・`backup`を含む書込先）を作ろうとしている。"
    "`ssh`で別ホストへ渡すスクリプトの中の書込も含む。",
    "作業ツリーへの残存物混入を防ぐため、変更前の内容を`Git`などの履歴から取り戻せる、値が分かっていて書き直せる、生成し直せる、のいずれかなら退避を作らないでください。"
    "取り戻せない時だけ、その作業の一時領域（managed-temp、別ホストではそのホストの一時`root`）へ置き、"
    "変更を確かめた後に同じ作業の中で消してください"
    "（`agent-toolkit:run-commands/SKILL.md`「設定領域を変更する前の退避」）。",
)
CONTAINER_WRITABLE_HOST_MOUNT = NoticeText(
    "`root`またはユーザー未指定のコンテナーへ、書き込み可能なホストのバインドマウントを渡している。"
    "生成物が`root`所有でホストに残り、実行中の`OS`アカウントで削除できなくなる可能性がある。",
    '元の起動のマウントを`--mount "type=bind,src=$PWD,dst=/source,readonly" '
    "--mount type=volume,dst=/work`にし、コンテナー内で`cp -a /source/. /work/`として専用領域で作業してください。"
    'ホストへ書く必要があれば`--user "$(id -u):$(id -g)"`で起動してください。'
    "非`root`実行の原則は`agent-basics:coding-standards/references/dockerfiles.md`を確認してください。"
    "正当な`root`実行は、所有者と回収方法を確認した上で継続してよい。",
)
GIT_STASH_SHARED = NoticeText(
    "`git stash`で作った共有の退避は、専用作業ツリーを片付けてもリポジトリに残ります。",
    "担当の差分は一時コミットにするか、元の作業ツリーに残したまま別の`専用worktree`へ移ってください。"
    "認可済みの既存差分の退避・復元には、作業用ブランチと退避物の手順に従ってください。",
)
GIT_COMMIT_RECHECK_FIX = "`git commit`の件名と本文の書式を確認してください。"

# Gitとファイルの編集  # pyfltr: allow-comment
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

# 出力の欠落とリポジトリの編集制約  # pyfltr: allow-comment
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

# セッションの開始、圧縮と一時領域  # pyfltr: allow-comment
FINAL_REPLY_WITHOUT_SCREEN = NoticeText(
    "この実行は画面が無いため、ユーザー向けの本文は最終応答に書いてください。",
)
DELEGATED_COMPACT_NOTICE = "作業を再開する前に次を読み直してください: "
ENTRY_START_NOTICE = "作業を始める前に、スキル`agent-toolkit:atk-mode`を起動してください。"
ENTRY_COMPACT_NOTICE = (
    "作業を再開する前にスキル`agent-toolkit:atk-mode`を起動し直してください。"
    "進めていた作業のスキルは、次に行う操作・判断の条件に該当した時に起動し直してください。"
)
CODEX_ENTRY_READ_NOTICE = (
    "規範などの資料の初読は1件ずつ別のセルで取得し、合計が外側の上限に収まると分かる時だけまとめてください。"
    "上限を超える長い単一の資料は範囲を分け、必要な範囲を欠かさず読んでください"
    "（詳細は`agent-toolkit:host-codex`「出力の上限と省略時の取り直し」）。"
    "`max_output_tokens`は内側のコマンドにも外側のセルにも指定せず既定に任せ、"
    "10,000トークンを超える見込みの時だけ両方に20,000を指定してください。"
    "出力が省略されたら、二重作用を防ぐため状態を変えるコマンドは再実行せず、届いていない部分だけを取ってください。"
)
BACKGROUND_TASKS_DISABLED_NOTICE = (
    "この`Claude Code`では`Bash`のバックグラウンド実行が無効で、`run_in_background`は使えない。"
    "無意味な失敗を避けるためバックグラウンド指定を試さないでください。"
    "`agents_server`の待機は単独の`atk agents wait`へ`Bash`の`timeout=600000`を指定してフォアグラウンドで実行し、"
    "結果と終了コードを回収してください。未終了で返った場合は同じコマンドを再発行してください。"
    "状態取りこぼしを防ぐため`sleep`や独自の待機ループで代替しないでください。"
)
QUESTIONS_WITH_TOOL = NoticeText(
    "質問はユーザーにしか決められない5事項（目的・要件・選好・認可・ユーザー固有の値）だけに限り、"
    "AWI分割数や実装方式などの技術手段は自分で決めてください。"
    "その場で回答を求めるユーザー決定事項の質問には、ツール一覧にあれば`AskUserQuestion`を使ってください"
    "（新規目的の方針の事前確認は通常の本文で1回行う）。"
    "後にツール呼び出しが続く本文は、使える場合は`send_to_user`で送ってください。"
    "最後の回答は通常のテキストで書き、重複表示を防ぐため送った本文を繰り返さないでください。",
)
AFTER_CONTEXT_COMPACTION = NoticeText(
    "会話が圧縮された。作業契約と会話の要約で、作業の目的と現行の依頼を復元してください。"
    "再開時に案内された資料を読み、ほかの資料は次に行う操作・判断の条件に該当した時に読んでください。"
    "要約には以前の操作の正確な値（コマンド、出力、エラー文、識別子、数値）が残らないため、"
    "それに依拠する前と見当たらないと答える前に、"
    "`atk run-script session-review-evidence`の`--grep`でセッション記録を検索し、原文で確かめてください。",
)
_STARTUP_REPOSITORY_FAILURE_BODY = (
    "リポジトリ設定を確認できない: {error}。`atk config repos list`で診断を確認してください。"
    "無認可の書込を防ぐため編集可否が確定するまで直接編集しないでください（読取と診断は可）。"
)
_STARTUP_INPUT_REFERENCE_BODY = "起動入力ファイル: {escaped_path}。全文を読んでください。"
SKILL_TRIAL_SAVE_TARGET_MISSING = NoticeText(
    "観測用の`run-skill`の保存先を確認できない。",
    "報告を保存せず、起動元で実行記録と隔離環境を確認してください。",
)

# 調査結果と許可の診断  # pyfltr: allow-comment
TASK_COMPLETION_RESUMED = NoticeText(
    "このターンは`Claude Code`のバックグラウンドタスク完了の自動通知で始まった。"
    "ユーザーの発話ではない。"
    "通知が示す保存出力と終了状態を回収し、未終了の担当には有効な待機か自動再開を保ってください。"
    "前のターンの終了は、このターンのツール操作を禁じない。",
)
USER_PROMPT_RESPONSE_MISSING = NoticeText(
    "人間の発話の後に、ユーザーへ届いた応答本文が無い。",
    "伝える予定だった回答・判断・確認結果を最後の応答本文に書いてください。",
)
_PERMISSION_DENIAL_COMMON = "`agent-toolkit:handle-permission-denial/SKILL.md`「共通判断」から始めてください。"


ASSEMBLY: dict[str, str] = {
    # 回答の言語と完了  # pyfltr: allow-comment
    "EXCERPT_BODY": "（残りは省略）",
    "LANGUAGE_COMPLETION_BODY": "今回の完了本文を日本語の説明として判定できない。判定対象の冒頭: {plain_text}\n",
    "LANGUAGE_COMPLETION_FIX": "検出された箇所が自身の説明なら、成果・判断・未達と指定の返却形式、引用・入力素材を保って次の"
    "説明は日本語で書いてください。日本語以外が引用・入力素材・技術的な識別子だけなら、完了本文の書き直しや再出力は不要です。",
    "COMPLETION_RETAINED_BODY": "完了報告の見送りに再確認が必要な候補が{item_count}件ある（例: {first_item}）。",
    "COMPLETION_RETAINED_FIX": "依頼と認可の範囲で確認できる項目は現物を確かめ、確認結果に沿って処置してから報告してください"
    "。確認できない項目は足りない認可・入力・環境と再開条件を示し、確認した見送りと分けてください。",
    "COMPLETION_ENDING_BODY": "最後の回答の作業完了報告の末尾に固定文「{ending}」が無い。",
    "COMPLETION_ENDING_FIX": "作業が全て終わっていれば、次の完了報告から末尾にこの固定文を置いてください。"
    "残工程や回答待ちがある報告なら、固定文は置かずに残工程と再開の条件を示してください。",
    "COMPLETION_OUTSTANDING_BODY": "委譲先の未回収の結果または応答待ちがある。\n{pending}",
    "COMPLETION_OUTSTANDING_FIX": "未回収の結果を`atk agents wait`で受け取り、応答待ちの担当へ指示を返してください。",
    "COMPLETION_UNDERSTANDING_BODY": "作業契約の完遂事項に未解決の認識確認が{count}件残っている（例: {first}）。",
    "COMPLETION_UNDERSTANDING_FIX": "ユーザーの意図に合わせて直すか認識合わせで回答を得てから該当行を消して報告してください。",
    "COMPLETION_UNRESOLVED_CORRECTION_BODY": "作業契約の完遂事項に未処理の是正が{count}件残っている（例: {first}）。",
    "COMPLETION_UNRESOLVED_CORRECTION_FIX": "先に`agent-basics:bugfix`を適用し、実施結果・見送る根拠・正式な引き継ぎを"
    "原本で確かめてから"
    "該当行を作業契約から消し、その後に完了報告を送ってください。",
    # 進捗、委譲の待機と観測  # pyfltr: allow-comment
    "PROGRESS_SELF_CHECK_ELAPSED_TEXT": "この主体の初回観測から{elapsed}たった。",
    "PROGRESS_SELF_CHECK_ELAPSED_TEXT_2": "初回観測の保存時刻が通知生成時刻より後にあるため、経過時間は不明。",
    "PROGRESS_SELF_CHECK_PREVIOUS_TEXT": "前回の通知から{previous}たった。",
    "AWAITING_RESULT_SUMMARY_BODY": "{identifier}（返却から {seconds} 秒）",
    "PENDING_DELEGATES": "未回収: {identifiers}",
    "AWAITING_DELEGATES": "応答待ち: {summary}",
    "COMPACT_OWN_WAIT": "自セッションが待機中: {identifiers}。",
    "COMPACT_NO_OWN_WAIT": "自セッションに有効な待機なし。別セッションの待機は自分の待機に数えない。",
    "COMPACT_RESTART_WAIT": "待機の再開が必要: {identifiers}。自セッションから `atk agents wait` で回収してください。",
    "COMPACT_KEEP_WAIT": "待機の再開は不要。",
    "COMPACT_AWAITING_DELEGATES": "応答待ち: {summary}。役割が求める指示を `send_message` で返してください。",
    "AGENTS_SERVER_PENDING_RESULTS_DESCRIPTION": "登録済みの未終了sessionについて、現在有効な待機・自動再開の保証を確認できな"
    "い。",
    "AGENTS_SERVER_PENDING_RESULTS_DESCRIPTION_2": "`agents_server`の`session`に、観測を試みていない作業が残っている。",
    "AGENTS_SERVER_PENDING_RESULTS_PART": "{description}\n対象session: {pending}",
    "AGENTS_SERVER_PENDING_RESULTS_PART_2": "完了通知の保存出力と終了状態を回収し、その結果で残る対象を特定してください。失敗"
    "・通知不着や別の未回収対象がある場合だけ、次の待機を選んでください。",
    "AGENTS_SERVER_PENDING_RESULTS_PART_3": "バックグラウンド実行が使えるなら実行ホストで引数なしの `atk agents wait` を単独"
    "でバックグラウンド起動し、起動を確認してからターンを終えてください。バックグラウンド実行が使えないなら同じターンでフォア"
    "グラウンド回収してください。結果が不要なら`kill(session_id)`で破棄してから終了してください。",
    "AGENTS_SERVER_PENDING_RESULTS_PART_4": "実行ホストの`atk agents wait`で観測するか、結果が不要なら`kill(session_id)`で破"
    "棄してから終了してください。",
    "AGENTS_SERVER_PENDING_RESULTS_PART_5": "応答待ち: {awaiting_result_summary}",
    "AGENTS_SERVER_PENDING_RESULTS_PART_6": "役割が求める指示を`send_message`で返してください。",
    "REPEATED_TOOL_OUTCOME_SCOPE": "同じ操作で",
    "REPEATED_TOOL_OUTCOME_SCOPE_2": "{previous_operation}と{operation}で",
    "REPEATED_TOOL_OUTCOME_PROGRESS": "最後に応答を確認した操作: {last_progress}。",
    "REPEATED_TOOL_OUTCOME_PROGRESS_2": "直近の前進は未確認。",
    "REPEATED_TOOL_OUTCOME_BODY": "{family}: {scope}「{outcome}」が続いた。{progress}同じ前提の再試行で新しい証拠が得られるか"
    "を確かめ、個別の入力と共通の依存先を別々に調べてください。処理中や送達の不明は失敗と区別し、二重実行を防ぐため元の操作を重複して起動しないでください。",
    "AGENTS_SERVER_MISSING_RESPONSE_BODY": "`list`の応答で{fields}が欠落しているか不正であり、待機対象を識別するための記録を"
    "更新できなかった。",
    "AGENTS_SERVER_MISSING_RESPONSE_COMPONENT": "待機対象の識別",
    "AGENTS_SERVER_MISSING_RESPONSE_EVIDENCE": "元の`list`応答",
    "AGENTS_SERVER_MISSING_RESPONSE_FIRST_STEP": "対象の`session_id`が分かるなら`show`で照会する",
    "AGENTS_SERVER_MISSING_RESPONSE_RETRY": "誤判定を防ぐため識別できるまで対象の状態を推定せず、修復後に読取だけを再試行する",
    "AGENTS_SERVER_MISSING_RESPONSE_BODY_2": "{operation}の応答で{fields}が欠落しているか不正であり、終了観測の必要な対象を記"
    "録できない。",
    "AGENTS_SERVER_MISSING_RESPONSE_COMPONENT_2": "起動済みセッションの追跡",
    "AGENTS_SERVER_MISSING_RESPONSE_EVIDENCE_2": "元の応答と表示された識別子",
    "AGENTS_SERVER_MISSING_RESPONSE_FIRST_STEP_2": "`atk agents wait` で識別済みの対象の終了を観測する。結果が不要なら認可の"
    "範囲で `kill` する",
    "AGENTS_SERVER_MISSING_RESPONSE_RETRY_2": "二重起動を防ぐため元の起動は再発行せず、追跡だけを回復する",
    "AGENTS_SERVER_WAIT_REGISTRATION_FAILED_BODY": "`agents_server`の待機対象を登録できない: {error}",
    "AGENTS_SERVER_WAIT_REGISTRATION_FAILED_FIX": "`atk agents wait`はこのセッションを待機対象として扱わないため、終了は`agen"
    "ts_server`の`show`で確認してください。",
    "TRUNCATED_OUTPUT_BODY": "観測した元の出力量は{tokens}トークン。{truncated_output_guidance}",
    "COMPLETION_GUIDANCE_BODY": "完了で終える場合は、`agent-toolkit:report-to-user/SKILL.md`「工程」に従い、未保存のWI原稿を先"
    "に保存し（工程3）、作業契約の要求ごとの結果を確かめ、完遂事項に`- 未処理の是正:`の行が残っていれば先に終えてください（工程"
    "5）。完了報告は`agent-toolkit:report-to-user/SKILL.md`「作業完了報告のフォーマット」で書き、送る前に"
    '`send_to_user_preflight`で前提を確かめ、`send_to_user`の`kind: "completion"`で送って送達の成功を確かめてから、最後のツー'
    "ル呼び出しとして`atk agents-exit-session --after-completion`を実行してください（工程7）。{subject}",
    "COMPLETION_GUIDANCE_SHORT_BODY": "完了で終える場合は、先の案内どおり未処理の是正を終えてから「作業完了報告のフォーマッ"
    'ト」で書き、`send_to_user_preflight`の後に`kind: "completion"`で送り、最後に`atk agents-exit-session --after-completion'
    "`を実行してください。{subject}",
    "COMPLETION_GUIDANCE_RELEASED": "保留を解いたマージ用AWI: {names}",
    "COMPLETION_GUIDANCE_SAVED": "保存・更新したWI: {names}",
    # 実装の結果と巡回  # pyfltr: allow-comment
    "WI_QUEUE_CHANGES_BODY": "WIキューに変化があった: ",
    "IMPROVEMENT_MISSING_BODY": "次の改善点に`AWI化ステータス:`がない: {lines}",
    "IMPROVEMENT_MISSING_FIX": "採らない案は報告に載せず、各項目の行頭に`気付いた改善点:`を置き、同じ行の`AWI化ステータス:`に"
    "`済 <WI名>`・`予定 <区分>`・`修正`・`不要 <区分>`のどれかを付けてください。"
    "根拠: `agent-toolkit:report-to-user/SKILL.md`「完了報告前の次の一手と改善点の回収」「進捗報告」。",
    "IMPROVEMENT_CATEGORY_VALUE": "不要",
    "IMPROVEMENT_CATEGORY_VALUE_2": "<理由>",
    "IMPROVEMENT_CATEGORY_VALUE_3": "<再開条件>",
    "IMPROVEMENT_CATEGORY_BODY": "改善点報告の区分名が、報告行の書式と一致しない。",
    "IMPROVEMENT_CATEGORY_FIX": "報告行を`AWI化ステータス: {status} <区分> {value}`の形に直してください。区分は{names}から選"
    "んでください。",
    # 作業契約と観測記録  # pyfltr: allow-comment
    "IMPROVEMENT_DEFERRAL_BODY": "見送り報告の比較項目が空または欠落している: ",
    "IMPROVEMENT_DEFERRAL_FIX": "同じ報告行に`作り込み側の候補:`・`見逃し側の候補:`・`比較結論:`を、セミコロンで区切って記録"
    "してください。見送り報告に当たらないと判断した時は、根拠を`hook通知への対応:`の行に書いてください。",
    "IMPROVEMENT_UNINVESTIGATED_TOPIC": "`AWI化ステータス: 不要`の理由が、原因を調べていないことを見送りの根拠にしている報告"
    "がある。該当行: ",
    "IMPROVEMENT_UNINVESTIGATED_FIX": "担当と処置を決めるのに足りる最小調査をし、処置・担当を決めてから、その結果に基づいて報"
    "告を更新してください。",
    "REVIEW_RECEIPT_MATERIALS_TOPIC": "レビュー返却を受領した。採否を判断する前に、返却が指定した資料を確認してください: ",
    "UNREAD_REVIEW_MATERIALS_BODY": "レビュー返却が指定した資料の取得を確認できないまま、採否を記録する操作である。",
    "UNREAD_REVIEW_MATERIALS_FIX": "{paths}を取得し、採否が変わるなら記録を直してください。",
    "UNREAD_OUTPUT_EVIDENCE_BODY": "画面へ送る根拠に未取得の退避出力がある。",
    "UNREAD_OUTPUT_EVIDENCE_FIX": "`{path}`の全文を取得し、根拠が変わるなら報告を訂正してください。",
    "DELEGATED_WORK_CONTRACT_NOTICE_BODY": "全体作業契約を読めない。原本: `{path}`。",
    "DELEGATED_WORK_CONTRACT_NOTICE_FIX": "委譲元へ原本の所在と読取可能性を確認してください。",
    "DELEGATED_WORK_CONTRACT_NOTICE_BODY_2": "全体作業契約が起動後に更新された。原本: `{path}`。",
    "DELEGATED_WORK_CONTRACT_NOTICE_FIX_2": "原本を全文読み、現行要求と「暫定規範」を確かめて続行へ適用してください。",
    "BASH_COMPLETION_RECORD_FAILED_BODY": "完了通知の結果を記録できなかった。元の操作の成否とは別の記録失敗である。",
    "BASH_COMPLETION_RECORD_FAILED_COMPONENT": "`Bash`のバックグラウンド実行の完了記録",
    "BASH_COMPLETION_RECORD_FAILED_EVIDENCE": "完了通知の終了状態と保存出力",
    "HOOK_RECORD_FAILURE_FIRST_STEP": "元の結果で成否と必要な出力を確認する",
    "HOOK_RECORD_FAILURE_RETRY": "二重実行を防ぐため元の操作は再発行せず、記録だけを回復する",
    "TOOL_START_RECORD_FAILED_BODY": "ツール呼び出しの開始記録を保存できなかった。元の操作の成否はこの診断では分からない: {er"
    "ror}",
    "TOOL_START_RECORD_FAILED_COMPONENT": "ツール開始の記録",
    "TOOL_START_RECORD_FAILED_EVIDENCE": "元の操作結果と記録の診断",
    "TOOL_START_RECORD_FAILED_FIRST_STEP": "元の操作の成否を確認する",
    "TOOL_RESULT_RECORD_FAILED_BODY": "ツール呼び出しの結果を、作業終了時の確認に使う記録へ残せなかった: {error}。元の操作の"
    "成否とは別の記録失敗である。",
    "TOOL_RESULT_RECORD_FAILED_COMPONENT": "ツール結果の記録",
    "TOOL_RESULT_RECORD_FAILED_EVIDENCE": "元のツール結果と記録の診断",
    "NORM_EXCUSE_NEXT_ACTION": "同じ害を防ぐ処置、既存対策で防げる根拠、または担当への引き継ぎを示してください。",
    "NORM_EXCUSE_BODY": "再発防止を見送る報告に当たりうる句「{phrase}」があります。{next_action}",
    "NORM_EXCUSE_FIX": "次の操作: `agent-basics:bugfix`を起動し、同スキルの「7つの問い」に従って、既存対策が防げなかった理由"
    "を区分し、文言・出し方の修正と仕組みの変更を比べてください。引用漏れなど実際の見送りでなければ、本文を変える必要はありま"
    "せん。",
    "CORRECTION_PREVENTION_BODY": "是正を受けたこのターンの報告に、対策の種類の語と要旨で始まり、"
    "`被覆`・`引き継ぎ`には所在を添えた`再発防止:`の行がありません。"
    "{kinds_guidance}",
    "CORRECTION_PREVENTION_FIX": "是正への再発防止は報告の前に同じ作業で決め（`agent-basics:handle-rule-failure`の手順4）、結果"
    "を`再発防止: <種類の語>: <要旨>`の1行で報告に含めてください。",
    "CORRECTION_PREVENTION_REVIEW_FIRST_FIX": "是正への再発防止は報告の前に同じ作業で決め（`agent-basics:handle-rule-failure`の"
    "手順4）、先に`agent-toolkit:delegate/roles/recurrence-review.parent.md`で検収の担当を起動し、合格してから"
    "`再発防止: <種類の語>: <要旨>`の1行を報告に書いてください。"
    "未検収の対策を完了と誤認させる害を防ぐため、合格前の応答や待機の伝言には書かないでください。",
    # コマンド・ファイル・起動入力  # pyfltr: allow-comment
    "CLOCK_NOTATION_BODY": "ユーザーへ届く本文の時刻「{display_time}」が`UTC`・`T`区切り・タイムゾーン表記を含む。",
    "CLOCK_NOTATION_FIX": "時刻はローカル時刻で`2026-12-01 13:50`の形（タイムゾーン表記なし・空白区切り）に直してください。",
    "GENERIC_AGENT_LAUNCH_MODE": "`delegate`または役割文書を指定する`task`",
    "GENERIC_AGENT_LAUNCH_BODY": "組み込みの汎用定義`{agent_type}`による起動です。",
    "GENERIC_AGENT_LAUNCH_FIX": "次回は対応する`mode`（{mode}）で`agents_server`の`start`を使ってください。組み込みのツールが"
    "必要な場合は、`agent-toolkit:delegate/SKILL.md`「実行手段」の条件を確かめ、理由を報告してください。",
    "GENERIC_AGENT_BLOCK_BODY": "組み込みの汎用定義`{agent_type}`による`{tool_name}`の起動を拒否した。"
    "委譲は`agents_server`の`start`が標準で、汎用定義の作業は対応する`mode`で行える。",
    "GENERIC_AGENT_BLOCK_FIX": "同じ依頼を、`mode`が{mode}の`agents_server`の`start`へ発行してください。"
    "`{tool_name}`が要る場合は、`agent-toolkit:delegate/SKILL.md`「実行手段」の条件に当たることを確かめ、理由を報告してから、"
    "ツール名と入力全体を変えずに再発行してください。再発行が通った後は、この主体の汎用定義の起動を拒否しません。",
    "TRAILING_TOOL_BOUNDARY_BODY": "warn: `{name}`の末尾にツール境界タグ`</content>`と`</invoke>`が混入している。",
    "TRAILING_TOOL_BOUNDARY_FIX": "末尾のツール境界タグを削除してください。",
    "POWERSHELL_LINE_ENDINGS_BODY": "`{tool_name}.{field}`に`LF`だけの内容を検出した。この書き込みでは`UTF-8`の`BOM`が失われ"
    "て日本語が文字化けし、`.gitattributes`の`*.ps1 text eol=crlf`規約とも一致しない。対象: {name}",
    "POWERSHELL_LINE_ENDINGS_FIX": "`agent-basics:coding-standards/references/encoding.md`「書込ツールの改行・BOM保全」に従い"
    "、既存ファイルには`Edit`ツールを使ってください。新規ファイルは`Bash`で`UTF-8`の`BOM`と`CRLF`改行を指定して"
    "書き込んでください。",
    "UNQUOTED_HEREDOC_BLOCK": "本文のバッククォートが展開されるため、ファイルの作成や連結した処理を含め、"
    "呼び出し全体を実行しなかった。",
    "UNQUOTED_HEREDOC_TOPIC": "区切り語を引用しないヒアドキュメントの本文にコマンド置換がある。`bash`はこの本文を展開し、置換"
    "の中のコマンドを実行する。コマンド置換: ",
    "UNQUOTED_HEREDOC_FIX": "本文をそのまま書く場合は区切り語を引用してください（`<<'EOF'`）。置換の結果を本文へ入れる場合は"
    "、事前に変数へ代入して本文では`$VAR`で参照してください。リテラルのバッククォートと`$(`は直前に`\\`を置いてエスケープして"
    "ください（「\\`」・「\\$(」）。",
    "GIT_BASH_PATH_BODY": "`PATH`へドライブ文字形式の要素（{display}）を加えている。`Git Bash`の`PATH`はコロン区切りのため、"
    "ドライブ文字形式の要素は`C`と`/...`の2要素に分かれ、この`PATH`では意図したディレクトリが検索対象にならない。`PATH`に依存"
    "する結果は、修正した指定で実行して確かめてください。",
    "GIT_BASH_PATH_FIX": "`/c/Users/...`の形で書くか、`\"$(cygpath -u '<Windows形式のパス>')\"`で変換した値を`PATH`へ加えて再"
    "実行してください。",
    "CONFIRMATION_WITHOUT_SUBJECT_BODY": "有効な確認区分と対象がないため送信を止めました: {display}。",
    "CONFIRMATION_WITHOUT_SUBJECT_QUESTIONS": "質問{index}",
    "CONFIRMATION_WITHOUT_SUBJECT_FIX": "ユーザーだけが決められるなら、該当する問いに「確認区分: 区分: 決めてもらう対象」と、"
    "手元の証拠で決められない理由を書いて送り直す。区分は目的・要件・選好・認可・ユーザー固有の値。"
    "認可は`confirm-with-user`「認可を要する操作」と、`atk config repos`の`edit`で許されない編集に限る。"
    "無断変更を防ぐため確認が必要な事項は回答前に進めない。選好は結果についてのユーザーの好みに限り、"
    "技術判断（設計・規範の文面と置き場所・実装方式）や作業の選び方・着手時機・費用・手段は区分に当たらないため、"
    "判断負担の転嫁を防ぐよう尋ねずに決めて問いを取り下げる。"
    "方針の事前確認は、取り下げずに通常の本文で聞く。",
    "DECISION_FACT_QUESTION_BODY": "質問{index}の確認対象「{subject}」は、この会話で調査により確定し"
    "た事実として登録済みである: {value}（出所: {source}）。認可以外の区分では、確定した事実をユ"
    "ーザーへ尋ね直さない。",
    "DECISION_FACT_QUESTION_FIX": "登録済みの事実で判断を進め、この質問を外して残りを送るか、質問をやめてください。"
    "事実が誤っているか古い場合は、調べ直した値を`atk run-script decision-signal -"
    "- fact`で登録し直すか、`atk run-script decision-signal -- remov"
    "e --kind fact --subject <対象>`で外してから送ってください。ユーザーの認可が要る問"
    "いは、区分を`認可`とし、認可する操作を対象に書いてください。",
    "DECISION_PENDING_EDIT_BODY": "`{path}`への編集は、回答待ちの確認「{subject}」の適用先に当たる（{state}）。",
    "DECISION_PENDING_NO_ANSWER": "登録後の回答なし",
    "DECISION_PENDING_UNVERIFIED_QUOTE": "記録した逐語を、登録後のユーザーの発話に確認できない",
    "DECISION_PENDING_EDIT_FIX": "回答に依存しない他の箇所の編集は続けられます。"
    "未合意の変更を防ぐため、回答を得るまでこの適用先の該当箇所は変えないでください。"
    "登録後に`AskUserQuestion`で同じ確認区分の対象を尋ねた回答と、登録時に"
    "結び付けたUWIの回答は自動で数えます。会話の発話で受けた回答は`atk run-script decisio"
    "n-signal -- answer --subject <対象> --quote <発話の逐語>`で記録して"
    "ください。確認が不要になった場合は理由を報告に書き、`atk run-script decision-sign"
    "al -- remove --kind pending --subject <対象>`で外してください。",
    "USER_FACING_LANGUAGE_BODY": "対象の入力欄: `{field_name}`。この入力本文を日本語の説明として判定できない。",
    # タスク起動と発話  # pyfltr: allow-comment
    "PLAN_FILE_CHECK_BODY": "処理対象WI一覧 {file_path} への書き込み後は、一覧の構造を確かめてください: 起動部分へ`run-script"
    " wi-processing-list-check -- {file_path_other}{work_dir}`を続けてください。一覧の対象リポジトリがこのセッションの作業デ"
    "ィレクトリと異なる場合は、`--work-dir`の値に対象リポジトリの絶対パスを指定してください。",
    "ENTRY_WORK_MODE_NOTICE": "続く `{mode}` はモードの指定である。",
    "ENTRY_WORK_BODY": "起動入力の先頭の語 `{work}` は作業の指定である。スキル`agent-toolkit:{work_other}`を起動し、その手順"
    "に従ってください。{mode_notice}指定の後ろにある本文だけを入力として扱ってください。",
    "FREE_TEXT_TASK_LAUNCH_BODY": "`start`の`{mode}`で渡した`prompt`が`{document}`の手順を実行する命令を持つ。この警告では起"
    "動を止めていない。",
    "FREE_TEXT_TASK_LAUNCH_FIX": "今回の起動結果を確認し、二重稼働を防ぐため同じ作業を重複起動しないでください。"
    "次にこの役割を起動する際は、`agents_server`の`start`へ`mode`を指定せず、"
    "`subagent_md_path={role_name}`と宣言済みの入力名だけを持つ`extra_params`を渡し"
    "てください。サーバー自身のプラグインルートとは別のバージョンの文書を使う場合だけ、`subagent_md_path`へ`{document}`を渡し"
    "てください。",
    "TASK_LAUNCH_MISSING_INPUTS_FIX": "欠けた入力を補い、1行目を`{expected_first}`、2行目以降を`<入力名>: <値>`の行と半角空白"
    "2字で字下げした続きの行だけにして起動し直してください。受理する入力名: {accepted}。",
    "TASK_LAUNCH_EXTRA_LINES_BODY": "`Agent`の本文が`{document}`を指しながら、1行目の命令と宣言済みの入力以外の行を含む。\n宣"
    "言外の行:\n{shown}",
    "TASK_LAUNCH_EXTRA_LINES_FIX": "次回は1行目を`{expected_first}`とし、2行目以降は`<入力名>: <値>`の行と半角空白2字で字下げ"
    "した続きの行だけにしてください。受理する入力名: {accepted}。"
    "今回の起動結果を確認し、二重稼働を防ぐため同じ作業を重複起動しないでください。"
    "次回の入力から宣言外の行を除いてください。",
    "RECOVER_UTTERANCE_RECORD_EVIDENCE": "会話の原文と記録の診断",
    "RECOVER_UTTERANCE_RECORD_FIRST_STEP": "原文から現在の要求を確認して保持する",
    "RECOVER_UTTERANCE_RECORD_RETRY": "重複記録を防ぐため発話を再送せず、欠けた記録だけを回復する",
    "UTTERANCE_RECORD_FAILED_BODY": "今回のユーザー発話を、作業終了時の確認に使う記録へ残せなかった: {error}",
    "UTTERANCE_RECORD_FAILED_COMPONENT": "発話の記録",
    "UTTERANCE_WORK_CONTRACT_RECORD_FAILED_BODY": "今回のユーザー発話と現行の作業契約との対応を記録できない: {error}",
    "UTTERANCE_WORK_CONTRACT_RECORD_FAILED_COMPONENT": "作業契約の記録",
    "EXAMPLE_SCOPE_URL": "URL（{span}行目）",
    "EXAMPLE_SCOPE_MATERIAL": "貼り付け資料など（{span}行目）",
    "EXAMPLE_SCOPE_CANDIDATES": "同じ発話で依頼の対象の候補を探す範囲: {candidates}。"
    "例示がこれらの資料についての問いの一例かを「発話の理解」で判断してください。\n",
    "EXAMPLE_SCOPE_BODY": "「発話の理解」では、例が対象の範囲の一例か、依頼の理由として挙げた具体例かを、"
    "同じ発話の他の論点との関係とともに示してください。`agent-toolkit:interpret-user-input/references/resolve-user-input.md`"
    "「原文の保持と取り込み」に従い、原文の対象と例示の関係を判断してください。明示された限定は保ち、範囲を仮定する前に例示"
    "以外の候補を「発話の理解」へ挙げてください。"
    "次の各文について、原文・該当例・追加・除外の4項目で範囲を示してください。\n{sentences}\n",
    "QUEUED_UTTERANCE_BODY": "ターンの途中にユーザー発話が届いた（冒頭: {head}）。この発話にも、調査より先に「発話の理解」を"
    "伝えてください。送達は`agent-toolkit:confirm-with-user`「手段の選択」に従ってください。",
    "X_POST_FETCH_BODY": "`agent-basics:fetch-sources`を起動しないまま、`X`の投稿（投稿ID {post_id}）を取得しようとしている。"
    "投稿者が続きをリプライで書くと、対象の投稿だけでは欠落に気付けない。",
    "X_POST_FETCH_FIX": "`agent-basics:fetch-sources`を起動して手順に従い、判断の根拠に使う投稿では投稿者のスレッド"
    "（`https://api.fxtwitter.com/2/thread/{post_id}`）も取得してください。今回の取得は止めない。",
    "WI_FILENAME_LOOKUP_BODY": "発話にWIのファイル名がある: {names}。本文は`atk wi show {names}`で取得できる。"
    "`--target-repo`を省くと全リポジトリから探すため、ファイルシステムを検索する前にこのコマンドを使ってください。",
    "EXAMPLE_SCOPE_PART": "調査へ着手する前に、読み取り専用の`explore`へ分担する案と自分で分割取得しながら続ける案を、起動・"
    "初回読込・検収・統合を含む総費用で比べてください。",
    # 実行の停止と進捗の報告  # pyfltr: allow-comment
    "INTAKE_EDIT_TARGET_BODY": "作業は `add-awi-by-user` です。編集対象: {path!r}。",
    # 出力の上限、回答通知と報告  # pyfltr: allow-comment
    "USER_OUTPUT_INVALID_REFERENCE_FIX": "同じ会話の拒否通知にある`body_ref`を指定してください。",
    # Gitとファイルの編集  # pyfltr: allow-comment
    "GIT_AUTOSQUASH_AMBIGUOUS_ACTION": "`amend/reword`の`fixup`を作らず`autosquash`を中止してください。",
    "GIT_AUTOSQUASH_AMBIGUOUS_ACTION_2": "`{flag}`を外し、`git commit -m '{value}! {oid}'` で作り直してください。",
    "GIT_AUTOSQUASH_AMBIGUOUS_BODY": "未公開の履歴に同じ件名のコミットがあり、`autosquash`の統合先を一意に決められない。",
    "GIT_AUTOSQUASH_AMBIGUOUS_FIX": " `agent-toolkit:commit-changes/SKILL.md`「fixupの実行上の制約」を参照してください。",
    "GIT_MULTIPLE_REVISIONS_BODY": "`git rev-parse`の単一リビジョン検証へ{revisions_count}つのリビジョン（{revisions}）を渡し"
    "ている。`--short`または`--verify`は1回に1つのリビジョンだけを受理し、複数指定は失敗する。`--quiet`によって診断と終了コー"
    "ドが変わるため、終了コード128とは限らない。",
    "GIT_MULTIPLE_REVISIONS_FIX": "元の`--short`・`--short=<長さ>`・`--verify`などのオプションを保ち、リビジョンごとに`git re"
    "v-parse <元のオプション> <revision>`を個別に実行して入力と出力の対応を保ってください。",
    "LOCKFILE_EDIT_BODY": "{tool_name}によるロックファイル・生成物の直接編集を検出した。対象: {quoted_paths}",
    "MANIFEST_EDIT_BODY": "`{tool_name}`で`{label}`の依存の節を編集しようとしている。",
    "REPLACEMENT_CHARACTER_BODY": "`{tool_name}.{field}`にU+FFFD（文字化け）を検出した。文脈: {sample!r}",
    "REPLACEMENT_CHARACTER_FIX": "U+FFFDを意図した文字へ置き換えて再実行してください。",
    "ATK_OUTPUT_LOSS_PART": "シェルの`&`によるバックグラウンド実行",
    "ATK_OUTPUT_LOSS_PART_2": "`atk`から後段へ出力を渡すパイプ",
    "ATK_OUTPUT_LOSS_PART_3": "出力のリダイレクト",
    "ATK_OUTPUT_LOSS_ACTION": "次回の呼び出しでは{causes}を外し、サブコマンドと引数は変えずに単独で実行してください。",
    "ATK_OUTPUT_LOSS_PART_6": "長い出力は`atk`が示す保存先から読んでください。",
    "ATK_OUTPUT_LOSS_PART_7": "`Claude Code`でバックグラウンドで待つ場合は`Bash`の`run_in_background`を使い、返されたタスクの"
    "識別子で結果を受領してください。",
    "ATK_OUTPUT_LOSS_PART_8": "待機はフォアグラウンドで行い、"
    "CLI自身の期限で返る結果と終了コードを同じターン内に回収してください。",
    "ATK_OUTPUT_LOSS_TIMEOUT": "`Claude Code`の`Bash`では`timeout=600000`を指定してください。",
    "ATK_OUTPUT_LOSS_BODY": "`{label}`の結果と終了状態を直接受領できない入力（{causes}）を検出した。",
    # 出力の欠落とリポジトリの編集制約  # pyfltr: allow-comment
    "REPOSITORY_EDIT_RESTRICTION_FIX": "直接編集せず、`agent-toolkit:draft-wi/SKILL.md`を全文読んでください。同書の手順に従い"
    "、対象リポジトリに`{repo_id}`を指定してAWIを投入してください（`clone`は不要）。",
    "REPOSITORY_EDIT_RESTRICTION_FIX_2": "編集せず、必要な変更をユーザーへ報告してください。",
    "REPOSITORY_EDIT_RESTRICTION_FIX_3": "未登録のため、`agent-toolkit:confirm-with-user/SKILL.md`「未登録リポジトリの編集」"
    "に従って登録を確認してください。承認後に`atk config repos add {repo_id} --edit allow`を実行してください。",
    "REPOSITORY_EDIT_REGISTRATION_DEFAULT": "未登録（既定の`deny`）",
    "REPOSITORY_EDIT_RESTRICTION_BODY": "リポジトリ {repo_id}は{value}のため直接編集できない。",
    # セッションの開始、圧縮と一時領域  # pyfltr: allow-comment
    "SUBAGENT_ENTRY_BODY": "委譲を受けた担当は、作業の前に共通の手順書`{playbook}`を全文読んでください。",
    "DELEGATED_COMPACTION_TARGETS": "委譲先に共通の手順書`{playbook}`",
    "DELEGATED_COMPACTION_TARGETS_2": "起動の入力が示した役割文書",
    "DELEGATED_COMPACTION_PART": "目的を見返すための自身の作業契約`{contract}`（現在の依頼）",
    "DELEGATED_COMPACTION_PART_2": "上位の目的と現行の制約を見失わないための全体作業契約`{whole_contract}`",
    "DELEGATED_COMPACTION_PART_3": "自身の引き継ぎ記録`{handoff}`",
    "CLAUDE_CONVERSATION_SOURCE_BODY": "会話の原文の所在を入力から取得できない。`CLAUDE_CODE_SESSION_ID`を確認し、"
    "`atk run-script session-review-evidence -- --claude-session-id <確認したID> --user-events`で取得してください。",
    "CLAUDE_CONVERSATION_SOURCE_BODY_2": "この会話の原文が必要な場合は`{command}`で取得してください。",
    "BATCH_ANALYSIS_RECORD_BODY": "`batch`の分析記録: `{path}`。記録が無ければ "
    "`atk run-script session-review-state -- prepare-analysis` を実行してください。",
    "NO_MISSING_BATCH_ANALYSIS_ITEMS": "なし",
    "BATCH_ANALYSIS_RECORD_BODY_2": "`batch`の分析記録: `{path}`。未完了の対象: {missing}。",
    "SESSION_TEMP_BODY": "このセッションのmanaged-temp: {path}\n一時ファイルは直下へ置いてください。`/tmp`は使わないでくださ"
    "い。テスト・ツールは`TMPDIR`などの一時領域の環境変数を変えずに実行してください。委譲先のmanaged-temp・専用一時領域の通知"
    "を優先してください。未通知ならこの領域を指定してください。指定の入出力ファイルは読み書きしてよい。",
    "SUBAGENT_TEMP_BODY": "このサブエージェント専用の一時領域: {path}\n一時ファイルはこの領域の直下へ置いてください。`/tmp`は"
    "使わないでください。テスト・ツールは`TMPDIR`などの一時領域の環境変数を変えずに実行してください。親のセッションのmanaged-"
    "temp: {session_path}\n親の領域は、委譲元が個別に指定した入力や出力のファイルの読み書きに使ってよい。",
    "CLAUDE_CODE_MODE_SYNCED_BODY": '共有設定`claude_code_mode`に合わせて`{path}`の`env.{variable}`を`"{value}"`へ書き換えた'
    "。素の`claude`では次の起動から反映される。",
    "CODEX_NOTICE_REFERENCE_FIX": "保存した通知を取得し、必要な対処を行ってください。",
    "CODEX_NOTICE_UNAVAILABLE_REASONS": "会話IDが無いため保存できなかった。",
    "CODEX_NOTICE_UNAVAILABLE_REASONS_2": "hook入力の会話ID",
    "CODEX_NOTICE_UNAVAILABLE_REASONS_3": "保存先のパスが通知枠を超えた。",
    "CODEX_NOTICE_UNAVAILABLE_REASONS_4": "短いパスに収まる配置",
    "CODEX_NOTICE_UNAVAILABLE_REASONS_5": "通知の一時保存に失敗した（{error_type}）。",
    "CODEX_NOTICE_UNAVAILABLE_REASONS_6": "保存先の権限と空き容量",
    "CODEX_NOTICE_UNAVAILABLE_RETRY": "元の操作の未適用を確認できた場合だけ再試行してください。",
    "CODEX_NOTICE_UNAVAILABLE_RETRY_2": "二重実行を防ぐため元の操作は再発行せず、通知だけを回復してください。",
    "CODEX_NOTICE_UNAVAILABLE_BODY": "{cause} 詳細は未配送。",
    "CODEX_NOTICE_UNAVAILABLE_FIX": "`agent-toolkit:run-commands/references/managed-temp.md` を読み、{check}を確認してくださ"
    "い。{retry}",
    # 調査結果と許可の診断  # pyfltr: allow-comment
    "SKILL_REPORT_UNSAVED_BODY": "`atk run-skill`が起動したこのセッションで、この実行の報告用UWIの保存（コミットと必要なプッ"
    "シュ）を確認できない。\n作業の完了・未完了は判定していない。",
    "SKILL_REPORT_UNSAVED_FIX": "残る工程を進めた上で、完了報告の手順書`{playbook}`を全文読み、その手順で報告用UWIを保存して"
    "コミット・プッシュしてください。前提不足などで完了できない場合も、未完了の内容を報告用UWIへ保存してから終えてください。",
    "QUEUED_TASK_RESULTS_LISTED": "- task-id: {task_id} 出力ファイル: {path}",
    "QUEUED_TASK_RESULTS_BODY": "完了済みの`Agent`または`Task`の返却通知が未配送である。\n{listed}",
    "QUEUED_TASK_RESULTS_FIX": "返却通知が配送されたら、その本文を結果として扱ってください。再取得は不要です。",
    "QUEUED_TASK_RESULTS_COMPONENT": "完了タスクの出力取得",
    "QUEUED_TASK_RESULTS_EVIDENCE": "タスクの識別子と出力先が未通知という診断",
    "QUEUED_TASK_RESULTS_FIRST_STEP": "タスクの状態と保存した実行結果を照会して出力先を探してください",
    "QUEUED_TASK_RESULTS_RETRY": "二重実行を防ぐためタスクは再起動しないでください。取得だけを再試行してください",
    "QUEUED_TASK_RESULTS_BODY_2": "完了済みのバックグラウンドタスクの通知が未配送である。\n{listed}",
    "QUEUED_TASK_RESULTS_FIX_2": "出力ファイルがある対象は全量を読み、工程を進めてください。出力先がない対象は次の手順で回復"
    "してください。",
    "PERMISSION_DENIAL_GUIDANCE": " 必須の検査・レビュー・監視を省くか代える操作の拒否は意図どおりの停止であり、"
    "その省略の承認をユーザーへ求めず（UWIの選択肢にも入れない）、検査を保ったまま目的を達する方法を比べて選んでください。"
    "それ以外の`classifier`の拒否を偽陽性と判断できる場合は、同書「偽陽性と判断できる拒否への対応」に従"
    "ってください。具体的な承認と実際の操作が一致し、既存の承認を適用できる時は質問しないでください。適用できなければ同じ操作"
    "を再試行せず、拒否の事実と偽陽性の根拠を伝え、同節の手順で認可を確かめてください。承認を得て実行した後は、回答の種類に"
    "よらず同節の手順6（同種の誤拒否への許可ルールの修正などの対策）まで行ってください。",
    "PERMISSION_DENIAL_GUIDANCE_2": " 拒否の対象・操作・診断と必要な認可を委譲元へ報告してください。"
    "権限境界の逸脱と重複確認を防ぐため、自分では質問や再試行をしないでください。",
    "PERMISSION_DENIAL_BODY": "ホストがツール呼び出しを拒否した。",
    "PERMISSION_DENIAL_BODY_WITH_TOOL": "前の`{tool_name}`の呼び出しをホストが拒否した（この呼び出しへの拒否ではない）。",
    "PERMISSION_DENIAL_CANCELLED_BODY": "同じ応答の別のツール入力が変わったため、ホストがツール呼び出しの判定を取り消した。",
    "PERMISSION_DENIAL_CANCELLED_BODY_WITH_TOOL": "前の`{tool_name}`の呼び出しは、同じ応答の別のツール入力が変わったため、"
    "ホストが判定を取り消した（この呼び出しへの拒否ではない）。",
    "PERMISSION_DENIAL_CANCELLED_GUIDANCE": " ホストの案内に従い、取り消された呼び出しを単独の応答で1回だけ出し直してください。"
    "この呼び出しが出し直しの場合と、既に出し直した場合は追加の操作は不要です。",
}

PROVISIONAL_CHANGES = (
    "AWIの先行適用（{scope}）。次の2ファイルは依頼文の読取範囲にかかわらず読取対象です。回答だけの依頼でも先に読取ツールで開いてください。\n"
    "次の判断前に{path}と`agent-toolkit:work-contract`（{skill}）の「先行適用」を読み、"
    "同じ出所の旧判断を外して、今回の対象に当たる方針を適用してください。"
    "認可や必須の確認は変わりません。"
)
PROVISIONAL_UNAVAILABLE = "AWIの先行適用を照合できません。旧判断を保留し、`private-notes`の同期と配布版を確認してください。"
