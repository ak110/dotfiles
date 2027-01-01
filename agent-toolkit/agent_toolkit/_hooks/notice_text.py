from agent_toolkit._common import output_policy, user_utterance
from agent_toolkit._hooks.notice import NoticeText

APPROVED_SETTING_CHANGE = "設定の変更は、ユーザーが承認したUWIの内容と一致している。"
LANGUAGE_FINAL_REPLY = NoticeText(
    "最後の本文を日本語の説明として判定できない。",
    "次の回答は通常のテキストで日本語で書いてください。"
    "途中で送った内容は翻訳や要約で繰り返さず、引用・入力素材はそのまま残してください。",
)
REPEATED_TEST_FAILURES_FIX = (
    "次に直す前に、`agent-basics:bugfix`に従って原因を確かめ、やり方を変えてください。"
    "変えたやり方は、次の報告に1行で書いてください。"
)
ANSWERED_UWIS_FIX = (
    "`atk wi list --configured-repos --type=uwi --state=inbox --answered=yes`で全件を確かめ、"
    "`agent-toolkit:manage-wi/references/records.md`「回答後の状態遷移」と"
    "`agent-toolkit:process-wi/SKILL.md`「処理中の取り込みと追加」に従って扱ってください。"
)
ORPHAN_WORKTREES_FIX = (
    "`atk lane delete --list --repo <統合先worktree>`で残っている理由を確かめ、"
    "要らないものを`atk lane delete --repo <統合先worktree> --orphan <作業ツリー>`で片付けてください。"
)
TRUNCATED_OUTPUT_GUIDANCE = (
    "この出力は省略された。二重作用を防ぐため状態を変えるコマンドは再実行せず、欠けた範囲だけを取り直して作業を続けてください"
    "（`agent-toolkit:host-codex/SKILL.md`「出力の上限と省略時の取り直し」）。"
)

SECRET_VALUES_REDACTED = (
    "ツールは実行済みで、以下はその結果である。秘匿値だけを`[伏せた秘匿値: 名前]`に置き換えた。"
    "再実行せず、値が要る操作では、環境変数や設定ファイルなど値の元の場所を参照するコマンドにしてください。"
)
REDACTED_VALUE_WRITE = NoticeText(
    "書き込む内容に、秘匿値を伏せた印が含まれている。このまま書くと、ファイルにある本物の値が印で上書きされる。",
    "印を含まない範囲だけを編集するか、環境変数や設定ファイルなど値の元の場所を参照する内容に直してください。",
)

SUBAGENT_EMPTY_RESULT = NoticeText(
    "委譲元へ返す最終応答の本文が空である。",
    "委譲元で成果・判断・未達を確認してください。",
)

VERIFICATION_NOTICE_BODY = (
    "応答の前に、`agent-toolkit:atk-mode/SKILL.md`「原文の保持と取り込み」に従い、現物との比較の要否を判定してください。"
)
_UNDERSTAND_UTTERANCE_BODY = (
    "調査より先に「発話の理解」を伝えてください。送達は`agent-toolkit:confirm-with-user`「手段の選択」に従ってください。"
)
UNDERSTAND_UTTERANCE = NoticeText(_UNDERSTAND_UTTERANCE_BODY)
FREE_TEXT_ANSWER = NoticeText(
    VERIFICATION_NOTICE_BODY + "自由記述の回答も同節に従ってください。" + _UNDERSTAND_UTTERANCE_BODY,
)

REPORT_DELIVERY_CONTINUED_AFTER_TEXT = NoticeText(
    "送達指定のあるセッションで、通常本文だけの応答の後、ユーザーの発話が無いままツール呼び出しが続いています。",
    "途中の報告は `send_to_user` で送ってからツールを呼び、通常の本文はターンの最後の回答だけにしてください。"
    "作業が全部終わった時の完了報告は、最後でも `send_to_user` の `kind: completion` で送ります。",
)
SCOPE_DELIVERY_UNCONFIRMED = NoticeText(
    "この発話の理解は送達結果を確認できていません。未表示とは限りません。",
    "重複表示と無断変更を防ぐため同じ本文は再送せず、ユーザーだけが決める未確定の範囲は反映しないでください。"
    "確定した範囲は続け、判断が要る部分だけを確認してください。",
)
SCOPE_DELIVERY_UNCONFIRMED_WITH_UWI = NoticeText(
    SCOPE_DELIVERY_UNCONFIRMED.body + "このセッションには回答待ちとして記録されたUWIがあります。",
    "既存のUWIの回答状況と対象範囲を確認し、重複質問を防ぐため同じ質問は送り直さないでください。"
    "未回答の判断に依存する変更だけを保留し、確定した範囲は続けてください。",
)
REPORT_DELIVERY_SHARED_WITH_TOOL = NoticeText(
    "送達指定のあるセッションで、ツール呼び出しと同じ応答に通常本文があります。",
    "後にツール呼び出しが続く報告や確認の前置きは `send_to_user` で送り、最後の回答は通常のテキストで書いてください。"
    "作業が全部終わった時の完了報告は、最後でも `send_to_user` の `kind: completion` で送ります。",
)
COMPLETION_REPORT_MISSING = NoticeText(
    "完了報告も質問もないまま、ターンを終えようとしています。同じ発話では、この停止を繰り返しません。",
    "終わったなら、`agent-toolkit:report-to-user/SKILL.md`「工程」の4に従って完了報告を送ってください。"
    "残っていれば続けてください。ユーザーの返事を待つなら、本文で問わずに質問かUWIにしてください。",
)
GENERIC_AGENT_LAUNCH = NoticeText(
    "汎用の担当を`Agent`で起動しようとした。`Agent`の担当は、同時に動かす人数の上限に数えられない。",
    "同じ依頼を`atk agents start`で出してください。"
    "満員で断られたら、`atk agents wait`で空きを待ってから頼み直します。"
    "`Agent`で代えてよい条件は`agent-toolkit:delegate/SKILL.md`「実行手段」にあります。"
    "当たる時は、依頼本文に`Agentを使う理由: <理由>`の行を足して出し直してください。",
)
NATIVE_AGENT_LAUNCH = NoticeText(
    "組み込みの委譲（`invoke_subagent`・`run_workflow`）で担当を起動しようとした。"
    "この担当は、同時に動かす人数の上限に数えられず、利用枠と工程別のモデルの選択も通らない。",
    "同じ依頼を`atk agents start`（役割があるものは`--role <役割名>`）で出してください。"
    "満員で断られたら、`atk agents wait`で空きを待ってから頼み直します。"
    "組み込みの委譲で代えてよい条件は`agent-toolkit:delegate/SKILL.md`「実行手段」にあります。"
    "当たる時は、`invoke_subagent`の`Prompt`か`run_workflow`の`Description`に`Agentを使う理由: <理由>`の行を足して"
    "出し直してください。",
)
SUBAGENT_MONITOR_LAUNCHED = NoticeText(
    "委譲先が`Monitor`を起動した。結果を返した後も`Monitor`の通知が委譲先を再開させ、委譲元へ同じ結果が重ねて届く。",
    "待つ対象を止めた時と結果を返す前に、この`Monitor`を`TaskStop`で止めるか完了を回収してください。",
)
SHELL_NOT_EXECUTED = "このコマンドは全体が実行されていない。"
SHELL_NO_OUTPUT = "リダイレクトや出力オプションによるファイルの作成も行われていない。"
SHELL_CHAIN_NOT_EXECUTED = (
    "連結した他のコマンドも実行されていない。"
    "分割して再実行する場合は、前段が作るはずだったファイルの有無を確認してから後段を実行してください。"
)
_UPSTREAM_NOTICE_BODY = "上り通知: {visible}。 `atk agents wait` で受け取って対応してください。"
_UPSTREAM_NOTICE_OMITTED_BODY = "、ほか{omitted}担当"
HOOK_OUTPUT_OVER_LIMIT_BODY = "フックの出力上限を超過。"
HOOK_OUTPUT_NO_SESSION_NOTICE = HOOK_OUTPUT_OVER_LIMIT_BODY + "セッションIDが無いため詳細を保存できなかった。"
HOOK_OUTPUT_PATH_TOO_LONG_NOTICE = HOOK_OUTPUT_OVER_LIMIT_BODY + "詳細の保存先パスが長すぎるため参照を返せなかった。"
_HOOK_OUTPUT_SAVE_FAILED_BODY = HOOK_OUTPUT_OVER_LIMIT_BODY + "詳細を保存できなかった（{error_type}）。"

_HOOK_OUTPUT_REFERENCE_BODY = (
    HOOK_OUTPUT_OVER_LIMIT_BODY + "退避した詳細: `{path}`。通知の詳細が必要ならこのファイルを開いてください。"
)
_UWI_ANSWERED_REPOSITORY_BODY = "リポジトリ{target_repo}に新たに回答されたUWIがある: {filenames}。"
_UWI_ANSWERED_NOTICE = (
    "{found}"
    + user_utterance.CORRECTION_GUIDANCE
    + "反映は`agent-toolkit:manage-wi/references/records.md`「回答後の状態遷移」に従ってください。"
)
USER_OUTPUT_MAIN_ONLY = NoticeText(
    "メイン専用ツールのため実行していない。表示・圧縮・反映の成功として扱わない。",
    "結果本文を委譲元へ最終応答で返してください。",
)
SUBAGENT_KILL_MAIN_ONLY = NoticeText(
    "サブエージェントからの`atk agents kill`で、対象が`process-loop`の会話か、対象を読み取れないため実行していない。",
    "自分が起動した会話なら、`atk agents kill <会話ID>`のように会話IDを直接書いて再実行してください。"
    "`process-loop`の会話の中断が要るなら、理由と会話IDを最終応答でメインの会話へ返してください。",
)
USER_OUTPUT_CONFLICTING_BODY = NoticeText(
    "`message`と`body_ref`は同時に指定できない。",
    "いずれか一方を指定してください。",
)
ASK_USER_REVIEW_REQUIRED = NoticeText(
    "ユーザーへの確認を出す前に、`uwi-question-review`担当による送信前レビューの合格記録が確認できないため呼び出しを止めた。",
    "`atk agents start --role uwi-question-review`で原稿と根拠の所在を渡して送信前レビューを受け、"
    "`判定: ask_user`を得てから出し直してください。"
    "担当を起動できない時だけ、`atk agents review-unavailable --reason '<理由>'`で理由を残してから出し直してください。",
)
BACKUP_COPY_OUTSIDE_TEMP = NoticeText(
    "一時領域（managed-temp）の外へ退避の複製（名前に`.bak`・`.orig`・`backup`を含む書込先）を作ろうとしている。"
    "`ssh`で別ホストへ渡すスクリプトの中の書込も含む。",
    "作業ツリーへの残存物混入を防ぐため、変更前の内容を`Git`などの履歴から取り戻せる、値が分かっていて書き直せる、生成し直せる、のいずれかなら退避を作らないでください。"
    "取り戻せない時だけ、その作業の一時領域（managed-temp、別ホストではそのホストの一時ルート）へ置き、"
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
FREQUENT_RUN_WATCH = NoticeText(
    "`gh run watch`の照会間隔が短いと、GitHubの共有`API`枠が尽きてほかのリポジトリの操作も止まります。迂回しないでください。",
    "CIは`atk run-script wait-ci`で待ってください。単一の実行を監視する時は`gh run watch`に`--interval 15`以上を指定してください。",
)
PRIVATE_TERMS_UNAVAILABLE = NoticeText(
    "非公開の語の一覧が空か読めないため、投稿内容を照合していません。",
    "設定画面で非公開の語の一覧を確認してください。",
)
POSTED_CONTENT_NOT_CHECKED = NoticeText(
    "GitHubへの投稿のうち、{locations}の内容を実行前に読めなかったため、非公開の語と照合していません（投稿は止めていません）。",
    "公開した内容に、勤め先などを特定できる語がないかを確かめ、あれば取り除いてください。"
    "次からは、内容を直接書くか、固定のパスのファイルへ先に保存して`--body-file <パス>`で渡すと、投稿の前に照合できます。",
)
GITHUB_COMMAND_NOT_READ = NoticeText(
    "コマンドの書き方を解析できなかったため、GitHubへの投稿があるかと、その内容に非公開の語がないかを確かめていません"
    "（実行は止めていません）。",
    "投稿したなら、公開した内容に、勤め先などを特定できる語がないかを確かめ、あれば取り除いてください。"
    "次からは、投稿を単独のコマンドに分け、本文をファイルへ保存して`--body-file <パス>`で渡すと、投稿の前に照合できます。",
)
GIT_STASH_SHARED = NoticeText(
    "`git stash`で作った共有の退避は、専用作業ツリーを片付けてもリポジトリに残ります。",
    "担当の差分は一時コミットにするか、元の作業ツリーに残したまま別の`専用worktree`へ移ってください。"
    "認可済みの既存差分の退避・復元には、作業用ブランチと退避物の手順に従ってください。",
)
GIT_COMMIT_RECHECK_FIX = "`git commit`の件名と本文の書式を確認してください。"

PROCESS_OWNER_NOT_CONFIRMED = NoticeText(
    "blocked: パターン一致によるプロセス終了（`pkill`／`killall`）は、対象プロセスの所有を確認できないため禁止する。",
    "自身が起動しPIDで特定したプロセスに対して`kill <PID>`か、その子だけを止める`pkill -P <PID>`を使ってください。",
)
ERREXIT_IGNORED = NoticeText(
    "blocked: コマンドの直下に書いた`set -e`は、`Bash`ツールでは無視される。"
    "操作が失敗しても残りが実行され、最後の操作が成功すれば全体も成功で終わる。",
    "前の操作の成功が要る所を`&&`でつなぐか、全体を`bash -c`かスクリプトのファイルで動かしてください。"
    "失敗しても続けてよければ、同じコマンドをもう一度実行すれば動きます（この案内は1つの会話で1回だけ出ます）。",
)
HOME_SCANNED = NoticeText(
    "blocked: ホームディレクトリやディスク（`/`）の全体の再帰走査は、数分かかって時間切れになりやすい。",
    "探す場所が分かっていれば、そのディレクトリだけを指定してください。"
    "agent-toolkitの状態ファイル（`state.db`など）は、`atk info`が示す状態ディレクトリの下にあります。"
    "WIの本文は`atk wi show <ファイル名>`で読め、添付の場所は`atk wi attachments <ファイル名>`で分かります。"
    "全体の走査が要るなら、同じコマンドをもう一度実行すれば動きます（この案内は1つの会話で1回だけ出ます）。",
)
RECORDS_SCANNED = NoticeText(
    "blocked: 全部の会話の記録を読む走査は、数分かかって時間切れになりやすい。",
    "ユーザーの発話は、`atk run-script session-review-evidence -- --scan-all --user-events --user-match-fixed '<語句>'`"
    "（正規表現なら`--user-match-regex`）で、索引から数秒で探せます。"
    "ほかの内容は、`atk run-script session-review-evidence -- --scan-all --grep '<正規表現>' --since '<開始の時刻>'`で探し、"
    "期間を絞るほど速くなります。"
    "全部の走査が要るなら、同じコマンドをもう一度実行すれば動きます（この案内は1つの会話で1回だけ出ます）。",
)
PROCESS_SEARCH_MATCHES_SELF = NoticeText(
    "`pgrep -f`のパターンがこのコマンド自身の本文に一致するため、コマンドを実行するシェル自身を検出し、待機や判定が誤る。",
    "自身が起動したプロセスは起動時のPID（`$!`）か、"
    "ホストのバックグラウンド実行・`atk agents wait`の識別子で待ってください。"
    "プロセスの一覧が必要なら、`[p]ytest`のように先頭の1文字を文字クラスで書き、パターンが本文に一致しない形にしてください。",
)
NEWEST_OUTPUT_IS_OWN = NoticeText(
    "blocked: 一番新しい`tasks/*.output`を選んで待つと、このコマンド自身の出力が選ばれ、待つ処理が終わっても待ちが終わらない。",
    "バックグラウンド実行の完了はホストが知らせるため、待たずに別の作業を進めるかターンを終えてください。"
    "途中の出力を見る時は、起動の結果に出たパスを指定してください。",
)
REPOSITORY_AUTHORIZATION_UNAVAILABLE = NoticeText(
    "リポジトリの編集可否を確認できない。",
    "`atk config repos list`で設定の診断を確認し、登録を直して再実行してください。"
    "`origin`がローカルのパスの複製は登録できないため、試すだけなら一時領域（managed-temp）に複製し直してください。",
)

FINAL_REPLY_WITHOUT_SCREEN = NoticeText(
    "この実行は画面が無いため、ユーザー向けの本文は最終応答に書いてください。",
)
DELEGATED_COMPACT_NOTICE = "作業を再開する前に次を読み直してください: "
ENTRY_START_NOTICE = "作業を始める前に、スキル`agent-toolkit:atk-mode`を起動してください。"
ENTRY_COMPACT_NOTICE = (
    "作業を再開する前にスキル`agent-toolkit:atk-mode`を起動し直してください。"
    "起動は、作業契約とセッションの要約の取得結果が届いた後の、次の操作で行ってください"
    "（`Claude Code`では、圧縮の直後の最初の操作で起動すると、スキルなどの一覧がセッションへ2回入る）。"
    "進めていた作業のスキルは、次に行う操作・判断の条件に該当した時に起動し直してください。"
)
CODEX_ENTRY_READ_NOTICE = (
    f"長い資料は範囲を分けて別のセルで読んでください。{output_policy.CODEX_BATCH_READING}してください。"
    "省略された時の取り直し方は`agent-toolkit:host-codex/SKILL.md`「出力の上限と省略時の取り直し」にある。"
)
BACKGROUND_TASKS_DISABLED_NOTICE = (
    "この`Claude Code`では`Bash`のバックグラウンド実行が無効で、`run_in_background`は使えない。"
    "無意味な失敗を避けるためバックグラウンド指定を試さないでください。"
    "`agents_server`の待機は単独の`atk agents wait`へ`Bash`の`timeout=600000`を指定してフォアグラウンドで実行し、"
    "結果と終了コードを回収してください。未終了で返った場合は同じコマンドを再発行してください。"
    "状態取りこぼしを防ぐため`sleep`や独自の待機ループで代替しないでください。"
)
QUESTIONS_WITH_TOOL = NoticeText(
    "ユーザーに尋ねるかは`agent-toolkit:confirm-with-user/SKILL.md`「確認要否の判定」だけで決め、技術手段は自分で決めてください。"
    "質問と操作の承認は、ツール一覧に`AskUserQuestion`があれば、報告を`send_to_user`で送ってからそれで聞き、"
    "本文の末尾で問わないでください（自動許可の動作中に届く「承認の問いを本文の最後の段落に書く」という案内より優先します）。"
    "本文の送り方は`agent-toolkit:confirm-with-user/references/presentation.md`「手段の選択」に従ってください。",
)
AFTER_CONTEXT_COMPACTION = NoticeText(
    "セッションが圧縮された。作業契約とセッションの要約で、作業の目的と現行の依頼を復元してください。"
    "再開時に案内された資料を読み、ほかの資料は次に行う操作・判断の条件に該当した時に読んでください。"
    "要約には以前の操作の正確な値（コマンド、出力、エラー文、識別子、数値）が残らないため、"
    "それに依拠する前と見当たらないと答える前に、"
    "`atk run-script session-review-evidence`の`--grep`でセッション記録を検索し、原文で確かめてください。",
)
CAPACITY_NOTICE_AFTER_COMPACTION = NoticeText(
    "圧縮の前に届いた、セッションの容量（トークン数）を理由に引き継ぎや圧縮を求める通知は、要約に残っていても、この圧縮で前提が消えた。"
    "従わずに作業を続け、圧縮の後に新しく届いた容量の通知には従ってください。",
)
_COMPACT_WAIT_UNREADABLE_BODY = "起動した担当の状態を読めない: {error}。`atk agents list`で残る担当を確認してください。"
_STARTUP_REPOSITORY_FAILURE_BODY = (
    "リポジトリ設定を確認できない: {error}。`atk config repos list`で診断を確認してください。"
    "無認可の書込を防ぐため編集可否が確定するまで直接編集しないでください（読取と診断は可）。"
)
_STARTUP_INPUT_REFERENCE_BODY = "起動入力ファイル: {escaped_path}。全文を読んでください。"
SKILL_TRIAL_SAVE_TARGET_MISSING = NoticeText(
    "観測用の`run-skill`の保存先を確認できない。",
    "報告を保存せず、起動元で実行記録と隔離環境を確認してください。",
)

TASK_COMPLETION_RESUMED = NoticeText(
    "このターンは`Claude Code`のバックグラウンドタスク完了の自動通知で始まった。"
    "ユーザーの発話ではない。"
    "通知が示す保存出力と終了状態を回収し、未終了の担当には有効な待機か自動再開を保ってください。"
    "前のターンの終了は、このターンのツール操作を禁じない。",
)
_PERMISSION_DENIAL_COMMON = "`agent-toolkit:handle-permission-denial/SKILL.md`「共通判断」から始めてください。"


PRIVATE_TERM_FIX = "指摘した語を一般的な表現に直してから投稿してください。"

ASSEMBLY: dict[str, str] = {
    "SETTING_ASK": "次の設定変更を許可しますか？",
    "CODE_MODE_ON": "対話中の`Claude Code`で`Code Mode`を有効にする",
    "CODE_MODE_OFF": "対話中の`Claude Code`で`Code Mode`を無効にする",
    "SETTING_SAVED": "保存する設定：{item}",
    "SETTING_TEMPORARY": "一時指定：{item}",
    "SETTING_UNTIL": "（{until}まで）",
    "SETTING_BUDGET_DEADLINE": "{item}（{amount}）の期限：{before} → {after}",
    "SETTING_INDEFINITE": "明示解除まで",
    "SETTING_RESET": "保存値を削除して既定値に戻す：{item}",
    "SETTING_CLEAR": "一時指定を解除：{item}",
    "SETTING_CLEAR_ALL": "すべての一時指定を解除",
    "SETTING_UNKNOWN": "コマンドで指定した設定",
    "PRIVATE_TERM": "{location}: 非公開の語 {term!r} が含まれています。",
    "EXCERPT_BODY": "（残りは省略）",
    "LANGUAGE_COMPLETION_BODY": "今回の完了本文を日本語の説明として判定できない。判定対象の冒頭: {plain_text}\n",
    "LANGUAGE_COMPLETION_FIX": "検出された箇所が自身の説明なら、成果・判断・未達と指定の返却形式、引用・入力素材を保って次の"
    "説明は日本語で書いてください。日本語以外が引用・入力素材・技術的な識別子だけなら、完了本文の書き直しや再出力は不要です。",
    "REPEATED_TEST_FAILURES": "前の点検の後に、同じ試験が繰り返し失敗し、成功を確かめていない: {tests}。",
    "REPEATED_TEST_FAILURE": "`{test}`（{count}回）",
    "ANSWERED_UWIS": "回答が届いたのに、まだ着手していないUWIがある: {names}。",
    "ANSWERED_UWIS_UNKNOWN": "回答が届いて未着手のUWIがあるかを確かめられない（{error}）。",
    "ORPHAN_WORKTREES_REMOVABLE": "使うレーンがなく、回収できる作業ツリーがある: {paths}。",
    "ORPHAN_WORKTREES_RETAINED": "使うレーンがなく、24時間を過ぎても残っている作業ツリーがある: {paths}。",
    "ORPHAN_WORKTREES_UNKNOWN": "使うレーンのない作業ツリーの一覧を取得できない（{error}）。",
    "LISTED_REST": "、ほか{count}件",
    "AWAITING_RESULT_SUMMARY_BODY": "{identifier}（返却から {seconds} 秒）",
    "PENDING_DELEGATES": "未回収: {identifiers}",
    "COMPACT_OWN_WAIT": "自セッションが待機中: {identifiers}。",
    "COMPACT_NO_OWN_WAIT": "自セッションに有効な待機なし。別セッションの待機は自分の待機に含めない。",
    "COMPACT_RESTART_WAIT": "待機の再開が必要: {identifiers}。自セッションから `atk agents wait` で回収してください。",
    "COMPACT_KEEP_WAIT": "待機の再開は不要。",
    "COMPACT_AWAITING_DELEGATES": "応答待ち: {summary}。役割が求める指示を `atk agents send-message` で返してください。",
    "AGENTS_SERVER_PENDING_RESULTS_PART": "起動した担当に、結果を受け取っていないものがある。\n担当: {pending}",
    "AGENTS_SERVER_PENDING_RESULTS_PART_2": "完了通知の保存出力と終了状態を回収し、その結果で残る対象を特定してください。失敗"
    "・通知不着や別の未回収対象がある場合だけ、次の待機を選んでください。",
    "AGENTS_SERVER_WAIT_ALL_BODY": "起動した担当に、結果を受け取っていないものがある。",
    "AGENTS_SERVER_WAIT_ALL": "起動した子を待つだけなら、最終行を`待機中: {pending}`として終え、"
    "再開の伝言で結果を受け取ってください。先に終わった子の結果は、残りの子が動いていても数分で届きます。",
    "AGENTS_SERVER_PENDING_RESULTS_PART_3": "バックグラウンド実行が使えるなら実行ホストで引数なしの `atk agents wait` を単独"
    "でバックグラウンド起動し、起動を確認してからターンを終えてください。バックグラウンド実行が使えないなら同じターンでフォア"
    "グラウンド回収してください。結果が不要なら`atk agents kill <session_id> --stop`で破棄してから終了してください。",
    "AGENTS_SERVER_PENDING_RESULTS_PART_4": "実行ホストの`atk agents wait`で観測するか、結果が不要なら"
    "`atk agents kill <session_id> --stop`で破棄してから終了してください。",
    "AGENTS_SERVER_PENDING_RESULTS_PART_5": "応答待ち: {awaiting_result_summary}",
    "AGENTS_SERVER_PENDING_RESULTS_PART_6": "役割が求める指示を`atk agents send-message`で返してください。",
    "REPEATED_TOOL_OUTCOME_SCOPE": "同じ操作で",
    "REPEATED_TOOL_OUTCOME_SCOPE_2": "{previous_operation}と{operation}で",
    "REPEATED_TOOL_OUTCOME_PROGRESS": "最後に応答を確認した操作: {last_progress}。",
    "REPEATED_TOOL_OUTCOME_PROGRESS_2": "直近の前進は未確認。",
    "REPEATED_TOOL_OUTCOME_BODY": "{family}: {scope}「{outcome}」が続いた。{progress}同じ前提の再試行で新しい証拠が得られるか"
    "を確かめ、個別の入力と共通の依存先を別々に調べてください。処理中や送達の不明は失敗と区別し、二重実行を防ぐため元の操作を重複して起動しないでください。",
    "TRUNCATED_OUTPUT_BODY": "観測した元の出力量は{tokens}トークン。{truncated_output_guidance}",
    "WI_QUEUE_CHANGES_BODY": "WIキューに変化があった: ",
    "REVIEW_RECEIPT_MATERIALS_TOPIC": "レビュー返却を受領した。採否を判断する前に、返却が指定した資料を確認してください: ",
    "BASH_COMPLETION_RECORD_FAILED_BODY": "完了通知の結果を記録できなかった。元の操作の成否とは別の記録失敗である。",
    "BASH_COMPLETION_RECORD_FAILED_COMPONENT": "`Bash`のバックグラウンド実行の完了記録",
    "BASH_COMPLETION_RECORD_FAILED_EVIDENCE": "完了通知の終了状態と保存出力",
    "HOOK_RECORD_FAILURE_FIRST_STEP": "元の結果で成否と必要な出力を確認する",
    "HOOK_RECORD_FAILURE_RETRY": "二重実行を防ぐため元の操作は再発行せず、記録だけを回復する",
    "TRAILING_TOOL_BOUNDARY_BODY": "warn: `{name}`の末尾にツール境界タグ`</content>`と`</invoke>`が混入している。",
    "TRAILING_TOOL_BOUNDARY_FIX": "末尾のツール境界タグを削除してください。",
    "POWERSHELL_MISSING_BOM_BODY": "`Write`で保存したファイルに`ASCII`以外の文字があり、先頭にBOMがない。対象: {name}",
    "POWERSHELL_MISSING_BOM_FIX": "`Windows PowerShell 5.1`で実行する場合は、"
    "文字化けを防ぐため`BOM付きUTF-8`で書き込んでください。",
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
    "USER_FACING_LANGUAGE_BODY": "対象の入力欄: `{field_name}`。この入力本文を日本語の説明として判定できない。",
    "ENTRY_WORK_MODE_NOTICE": "続く `{mode}` はモードの指定である。",
    "ENTRY_WORK_BODY": "起動入力の先頭の語 `{work}` は作業の指定である。スキル`agent-toolkit:{work_other}`を起動し、その手順"
    "に従ってください。{mode_notice}指定の後ろにある本文だけを入力として扱ってください。",
    "EXAMPLE_SCOPE_URL": "URL（{span}行目）",
    "EXAMPLE_SCOPE_MATERIAL": "貼り付け資料など（{span}行目）",
    "EXAMPLE_SCOPE_CANDIDATES": "同じ発話で対象の候補を探す範囲: {candidates}。\n",
    "EXAMPLE_SCOPE_BODY": "例示の文がある。例の外にも対象があるかを確かめ、狭めも広げもせず進めてください"
    "（`agent-toolkit:atk-mode/SKILL.md`「原文の保持と取り込み」）。"
    "例が対象そのものなら、そのまま続けてください。\n{sentences}\n",
    "QUEUED_UTTERANCE_BODY": "ターンの途中にユーザー発話が届いた（冒頭: {head}）。この発話にも、調査より先に「発話の理解」を"
    "伝えてください。送達は`agent-toolkit:confirm-with-user`「手段の選択」に従ってください。",
    "WI_FILENAME_LOOKUP_BODY": "発話にWIのファイル名がある: {names}。本文は`atk wi show {names}`で取得できる。"
    "`--target-repo`を省くと全リポジトリから探すため、ファイルシステムを検索する前にこのコマンドを使ってください。",
    "USER_OUTPUT_INVALID_REFERENCE_FIX": "同じセッションの拒否通知にある`body_ref`を指定してください。",
    "GIT_AUTOSQUASH_AMBIGUOUS_ACTION": "`amend/reword`の`fixup`を作らず`autosquash`を中止してください。",
    "GIT_AUTOSQUASH_AMBIGUOUS_ACTION_2": "`{flag}`を外し、`git commit -m '{value}! {oid}'` で作り直してください。",
    "GIT_AUTOSQUASH_AMBIGUOUS_BODY": "未公開の履歴に同じ件名のコミットがあり、`autosquash`の統合先を一意に決められない。",
    "GIT_AUTOSQUASH_AMBIGUOUS_FIX": " `agent-toolkit:commit-changes/SKILL.md`「fixupの実行上の制約」を参照してください。",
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
    "REPOSITORY_EDIT_RESTRICTION_FIX": "直接編集せず、`agent-toolkit:draft-wi/SKILL.md`を全文読んでください。同書の手順に従い"
    "、対象リポジトリに`{repo_id}`を指定してAWIを投入してください（クローンは不要）。",
    "REPOSITORY_EDIT_RESTRICTION_FIX_2": "編集せず、必要な変更をユーザーへ報告してください。",
    "REPOSITORY_EDIT_RESTRICTION_FIX_3": "未登録のため、`agent-toolkit:confirm-with-user/SKILL.md`「未登録リポジトリの編集」"
    "に従って登録を確認してください。承認後に`atk config repos add {repo_id} --edit allow`を実行してください。",
    "REPOSITORY_EDIT_REGISTRATION_DEFAULT": "未登録（既定の`deny`）",
    "REPOSITORY_EDIT_RESTRICTION_BODY": "リポジトリ {repo_id}は{value}のため直接編集できない。",
    "SUBAGENT_ENTRY_BODY": "委譲を受けた担当は、作業の前に共通の手順書`{playbook}`を全文読んでください。",
    "DELEGATED_COMPACTION_TARGETS": "委譲先に共通の手順書`{playbook}`",
    "DELEGATED_COMPACTION_TARGETS_2": "起動の入力が示した役割文書",
    "DELEGATED_COMPACTION_PART": "目的を見返すための自身の記録`{record}`",
    "DELEGATED_COMPACTION_PART_2": "上位の目的と現行の制約を見失わないための全体作業契約`{whole_contract}`",
    "DELEGATED_COMPACTION_PART_3": "自身の引き継ぎ記録`{handoff}`",
    "CLAUDE_CONVERSATION_SOURCE_BODY": "セッションの原文の所在を入力から取得できない。`CLAUDE_CODE_SESSION_ID`を確認し、"
    "`atk run-script session-review-evidence -- --claude-session-id <確認したID> --user-events`で取得してください。",
    "CLAUDE_CONVERSATION_SOURCE_BODY_2": "このセッションの原文が必要な場合は`{command}`で取得してください。",
    "BATCH_ANALYSIS_RECORD_BODY": "バッチの分析記録: `{path}`。記録が無ければ "
    "`atk run-script session-review-state -- prepare-analysis` を実行してください。",
    "NO_MISSING_BATCH_ANALYSIS_ITEMS": "なし",
    "BATCH_ANALYSIS_RECORD_BODY_2": "バッチの分析記録: `{path}`。未完了の対象: {missing}。",
    "SESSION_TEMP_BODY": "このセッションのmanaged-temp: {path}\n一時ファイルは直下へ置いてください。終了後に自動で消えるので、使い捨てのファイルは`rm`で消さず、消す時は変数を使わずに具体的なパスを書いてください。`/tmp`は使わないでくださ"
    "い。テスト・ツールは`TMPDIR`などの一時領域の環境変数を変えずに実行してください。委譲先のmanaged-temp・専用一時領域の通知"
    "を優先してください。未通知ならこの領域を指定してください。指定の入出力ファイルは読み書きしてよい。",
    "SUBAGENT_TEMP_BODY": "このサブエージェント専用の一時領域: {path}\n一時ファイルはこの領域の直下へ置いてください。終了後に自動で消えるので、使い捨てのファイルは`rm`で消さず、消す時は変数を使わずに具体的なパスを書いてください。`/tmp`は"
    "使わないでください。テスト・ツールは`TMPDIR`などの一時領域の環境変数を変えずに実行してください。親のセッションのmanaged-"
    "temp: {session_path}\n親の領域は、委譲元が個別に指定した入力や出力のファイルの読み書きに使ってよい。",
    "CLAUDE_CODE_MODE_SYNCED_BODY": '共有設定`claude_code_mode`に合わせて`{path}`の`env.{variable}`を`"{value}"`へ書き換えた'
    "。素の`claude`では次の起動から反映される。",
    "CODEX_NOTICE_REFERENCE_FIX": "保存した通知を取得し、必要な対処を行ってください。",
    "CODEX_NOTICE_UNAVAILABLE_REASONS": "セッションIDが無いため保存できなかった。",
    "CODEX_NOTICE_UNAVAILABLE_REASONS_2": "フック入力のセッションID",
    "CODEX_NOTICE_UNAVAILABLE_REASONS_3": "保存先のパスが通知枠を超えた。",
    "CODEX_NOTICE_UNAVAILABLE_REASONS_4": "短いパスに収まる配置",
    "CODEX_NOTICE_UNAVAILABLE_REASONS_5": "通知の一時保存に失敗した（{error_type}）。",
    "CODEX_NOTICE_UNAVAILABLE_REASONS_6": "保存先の権限と空き容量",
    "CODEX_NOTICE_UNAVAILABLE_RETRY": "元の操作の未適用を確認できた場合だけ再試行してください。",
    "CODEX_NOTICE_UNAVAILABLE_RETRY_2": "二重実行を防ぐため元の操作は再発行せず、通知だけを回復してください。",
    "CODEX_NOTICE_UNAVAILABLE_BODY": "{cause} 詳細は未配送。",
    "CODEX_NOTICE_UNAVAILABLE_FIX": "`agent-toolkit:run-commands/references/managed-temp.md` を読み、{check}を確認してくださ"
    "い。{retry}",
    "SKILL_REPORT_UNSAVED_BODY": "`atk run-skill`が起動したこのセッションで、この実行の報告用UWIの保存を"
    "確認できない。\n作業の完了・未完了は判定していない。",
    "SKILL_REPORT_UNSAVED_FIX": "残る工程を進めた上で、完了報告の手順書`{playbook}`を全文読み、その手順で報告用UWIを保存"
    "してください。前提不足などで完了できない場合も、未完了の内容を報告用UWIへ保存してから終えてください。",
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
    "PERMISSION_DENIAL_GUIDANCE": " 必須の検査・レビュー・監視を省く承認はユーザーへ求めず、検査を保つ方法を選んでください。"
    "誤拒否の疑いは、同書「偽陽性と判断できる拒否への対応」に従ってください。",
    "PERMISSION_DENIAL_GUIDANCE_2": " 自律モードで処理中のWIを持つ時は、"
    "同書「偽陽性と判断できる拒否への対応」に従い、別の案・記録・質問UWIまで自分で進めてください。"
    "ほかの時は、拒否の対象・操作・診断と必要な認可を委譲元へ報告し、自分では質問しないでください。"
    "どちらでも、拒否に依存しない作業は続けてください。"
    "権限境界の逸脱を防ぐため、承認の前は再試行をしないでください。"
    "承認の後は、そのWIを引き受けた担当が1回だけ実行します。",
    "PERMISSION_DENIAL_BODY": "ホストがツール呼び出しを拒否した。",
    "PERMISSION_DENIAL_BODY_WITH_TOOL": "前の`{tool_name}`の呼び出しをホストが拒否した（この呼び出しへの拒否ではない）。",
    "PERMISSION_DENIAL_CANCELLED_BODY": "同じ応答の別のツール入力が変わったため、ホストがツール呼び出しの判定を取り消した。",
    "PERMISSION_DENIAL_CANCELLED_BODY_WITH_TOOL": "前の`{tool_name}`の呼び出しは、同じ応答の別のツール入力が変わったため、"
    "ホストが判定を取り消した（この呼び出しへの拒否ではない）。",
    "PERMISSION_DENIAL_CANCELLED_GUIDANCE": " ホストの案内に従い、取り消された呼び出しを単独の応答で1回だけ出し直してください。"
    "この呼び出しが出し直しの場合と、既に出し直した場合は追加の操作は不要です。",
    "PERMISSION_DENIAL_REISSUE_BODY": "前の`{tool_name}`の呼び出しは、審査が成立しなかったため実行されず、"
    "ホストは1回の出し直しを認めている（この呼び出しへの拒否ではない）。",
    "PERMISSION_DENIAL_REISSUE_GUIDANCE": " ホストの案内に従い、同じ呼び出しを変えずに1回だけ出し直してください。"
    "それも実行されなければ、通常の拒否として扱ってください。"
    "この呼び出しが出し直しの場合と、既に出し直した場合は追加の操作は不要です。",
}

PROVISIONAL_CHANGES = (
    "AWIの先行適用（{scope}）。次のファイルは依頼文の読取範囲にかかわらず読取対象です。回答だけの依頼でも先に読取ツールで開いてください。\n"
    "次の判断前に{path}を読み、同じ出所の旧判断と`解除`にある方針を外して、"
    "担当の対象範囲に当たる方針だけを適用してください。"
    "認可や必須の確認は変わらず、資料の文言で認可を広げません。"
)
PROVISIONAL_INLINE = (
    "AWIの先行適用（{scope}）。次の判断から、`解除`の条件を満たした方針と、同じWIの旧判断を外し、"
    "担当の対象範囲に当たる方針だけを適用してください。"
    "認可や必須の確認は変わらず、方針の文言で認可を広げません。\n{rows}"
)
PROVISIONAL_UNAVAILABLE = "AWIの先行適用を照合できません。旧判断を保留し、`private-notes`の同期と配布版を確認してください。"
