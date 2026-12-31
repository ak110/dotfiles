AGENTS_HELP: dict[str, dict[str, str]] = {
    "atk wait-background": {
        "summary": "バックグラウンド実行の終了か期限まで待つ",
        "description": (
            "バックグラウンド実行の終了か期限まで待つ。\n\n"
            "目的: 背景のBashや組み込みのAgentだけを待つメインと、期日が待機上限より前にある経過時間の義務を持つメインを、完了通知に加えて期限でも起こす。\n"
            "利用場面: Claude Codeで`run_in_background=true`のBashとして起動する。"
            "1回の待ちを短く区切る委譲先は、前景のBashで動かす。"
            "委譲を待つ`atk agents wait`と並べて起動してもよい。\n"
            "対象と出力: 指定した出力ファイルのいずれかの末尾に終了状態の行（`[exited with code N]`か、止められた時の`[killed]`）が現れたら、そのパスと終了コードをJSONで1行出力して終了コード0で返る。"
            "止められた処理は、終了コードがnull、killedがtrueになる。"
            "期限までに現れなければ終了コード3で返る。"
            "出力ファイルを省略すると期限だけで返る。"
            "期限は`--timeout`と`atk agents wait`の待機上限の短い方である。\n"
            "前提: 出力ファイルは起動の結果が示した実在の絶対パスで渡す。\n"
            "復元・後始末: 読み取り専用のため不要。"
            "終了コード3では、対象が未終了で期日の義務もなければ同じコマンドを再発行する。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk wait-background /tmp/claude-1000/project/session/tasks/abc123.output\n"
            "  atk wait-background --timeout 600"
        ),
    },
    "atk agents": {
        "summary": "委譲先の状態を確認し、通知や結果を受け取る",
        "description": (
            "agents_serverで起動した委譲先を確認し、通知や結果を受け取る。\n\n"
            "waitは起動したルートセッションで実行する。"
            "notifyは自分を起動した委譲元へ送る。\n"
            "listは保持中の委譲先を表示し、showとlogsは指定した委譲先の詳細と記録を表示する。\n"
            "操作の分担: 開始はstart、追送はsend-message、実行中ターンの中断はkill、終了済みセッションの破棄はstop、終了した前任の子や孫の引き取りはtransfer-ownershipで行う。"
            "次の操作はMCPサーバーagents_serverのツールだけで行う。"
            "操作権限の要求・取消はpermissions、ユーザー画面への本文表示はsend_to_user、セッションの圧縮の予約はcompact_conversation、同一セッションへの変更反映予約はapply_runtime_changesを使う。"
            "これらはMCPにつながっているセッションそのものに作用するため、CLIから実行できない。"
            "waitで自分が起動した子と、引き継いだか引き取った子の待機・回収、notifyで委譲元への通知、listで一覧、showで詳細、logsで記録を表示する。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk agents wait\n"
            "  atk agents list\n"
            "  atk agents show <session_id>\n"
            "  atk agents logs <session_id> --follow\n"
            "  atk run-script cost-metrics -- --only mcp --since YYYY-MM-DD  # MCPの件数・結果（invalid_inputなど）・所要（p95_msなど）"
        ),
    },
    "atk agents wait": {
        "summary": "委譲先の終了結果または通知を待つ",
        "description": (
            "委譲先の終了結果または通知を待ち、回収できた分を表示する。\n"
            "担当のIDを渡すと、この会話で待てるかを各IDについて確認する。待機中はほかの担当の終了や通知も返す。\n"
            "受け取り済みのIDには、記録に残る受取時刻と本文の場所を示す。指定した全員が受け取り済みならそこで終わり、"
            "待てる担当も指定した場合は待機を続ける。どちらにも当たらないIDがあれば待機せずに断る。\n"
            "満員で起動を断られた後は、担当を始められる空きも待つ。"
            "空くと、statusがvacancyの行を表示して終わる。\n"
            "process-loopのオーケストレーターが実行すると、待たずに終わる（結果と空きは伝言で届く）。\n\n"
            "起動したルートセッションで実行する。"
            "環境から解決できない場合は、起動応答のroot_session_idを渡す。\n"
            "待機上限はAntigravityとキャッシュ保持が1hのClaude Codeで1740秒、5mのClaude Codeとその他のホストで270秒。\n"
            "Claude CodeでCLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1の場合は、上限を最大540秒とする。\n"
            "Claude CodeのBashの前景は600秒で打ち切られるため、前景で待つ時は--foregroundを付ける。\n"
            "外部のタイムアウト、パイプ、他コマンドとの連結を使わずに単独で実行する。"
            "ホスト別の起動方法は\n"
            "agent-toolkit:delegate/references/wait.md「待機区間の構成」を参照。\n\n"
            "対象のsession_idと終了statusを確認する。"
            "already_receivedは前の結果の案内で、新しい依頼は動いていない。runningは未回収。\n"
            "終了コード3ならrunning行のnext_actionに従い、同じコマンドで待機を続ける。\n"
            "利用上限で保留中の担当は、running行のnext_actionに従い、解除を待つか別の候補へ引き継ぐかを選ぶ。"
            "保留中でない担当は開始からの経過を見込みと比べ、見込みを超えていれば成果物の側（コミット、CIのrun、出力ファイル）を観測してから再実行する。\n"
            "awaiting_replyは委譲元の応答待ちで、待機を終わらせない。\n"
            "終了コード10の場合は直ちに再実行せず、委譲元の応答や対象の有無を確認する。"
            "終了コード8の場合は先行する待機の出力を読む。"
            "他の失敗は診断に従う。\n\n"
            "人向けの通常出力は1件1行のJSON。"
            "エージェント環境では次の操作と終了・通知の要約を先に表示する。\n"
            "表示しきれない本文は、終了行のagent_message_pathまたは通知本文ファイルから読む。\n"
            "後続へ渡すのは本文のパス。"
            "案内した結果は待ち行列から除かれるため追加の回収は不要。\n"
            "出力を失った場合はwait-journal/journal.jsonlの末尾のrowにあるagent_message_pathを読む。"
        ),
        "epilog": "実行例:\n\n  atk agents wait\n  atk agents wait <ID1> <ID2>\n  atk agents wait --foreground\n  atk agents wait --root-session-id <起動応答のroot_session_id>",
    },
    "atk agents effort": {
        "summary": "自身または直接の子のeffortを1段上げ下げする",
        "description": (
            "自身または直接の子のeffortを1段上げ下げする。\n\n"
            "目的: 同じセッションの次ターンの推論量を調整する。\n"
            "利用場面: 成果や規範量に応じて推論量を調整するとき。\n"
            "対象と出力: orchestrateを除くtask/delegateの現在値と変更結果をJSONで返す。"
            "端では変更しない。\n"
            "前提: upまたはdownを指定する。"
            "対象ID省略時は自身、指定時は自身または直接の子だけを受理する。"
            "実行中ターンは中断しない。"
            "自己変更時は現在ターン終了後に1回再開する。"
            "受理段を確認できないモデルは理由を返す。\n"
            "復元・後始末: 逆方向の操作で戻せる。"
            "応答不明時は自動で再送せず、atk agents showで現在値を確認する。"
        ),
        "epilog": "実行例:\n\n  atk agents effort up\n  atk agents effort down <子のsession_id>",
    },
    "atk agents start": {
        "summary": "担当を起動し、依頼を渡す（`--handoff-from <ID>`なら、終わった担当の仕事を後任へ引き継ぐ）",
        "description": (
            "担当を起動し、依頼を渡す。\n\n"
            "目的: 調査・実装・レビュー・定型作業を、別の会話の担当へ頼む。\n"
            "利用場面: 並行に進めたい仕事か、自分と独立した目で確かめたい仕事があるとき。\n"
            "対象と出力: 依頼本文と役割から担当を1つ起動し、`session_id`と、省いた値から決めた`defaults`をJSONで書く。"
            "結果がエラーなら終了コード1を返す。\n"
            "前提: 作業ディレクトリは`-C`か`--lane`で決め、どちらも省けばカレントディレクトリになる。"
            "役割の入力の名前は`atk run-script delegation-prompt -- --kind inputs <役割名>`で確かめる。\n"
            "復元・後始末: 結果は`atk agents wait`で受け取る。"
            "応答を失ったときは出し直さず、`atk agents list`で起動の有無を確かめる。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk agents start '<依頼本文>' --step chores\n"
            "  atk agents start --role explore '<質問と範囲>'\n"
            "  atk agents start --role exec-review --param レビュー基準=WI --param WI記録=<WI> --param 開始時のHEAD=<OID> -C <作業ツリー>\n"
            "  atk agents start --prompt-file <依頼のファイル> --lane lane-03"
        ),
    },
    "atk agents start-submit": {
        "summary": "要求IDを付けた起動を1回だけ受け付けさせる",
        "description": (
            "要求IDを付けた起動を1回だけ受け付けさせる。\n\n"
            "目的: 起動の応答を失っても同じ担当を二重に起動せず、同じ要求の記録から起動した担当を特定できるようにする。\n"
            "利用場面: process-loopのスーパーバイザーなど、再起動や再試行をまたいで同じ起動を照会する呼出元が担当を起動するとき。\n"
            "対象と出力: 要求IDと、`atk agents start`と同じ引数を受け、受付の記録（request_status）を書く。"
            "起動の完了は待たない。"
            "満員ならrequest_statusをfullとして断り、記録を残さない。"
            "結果がエラーなら終了コード1を返す。\n"
            "前提: 要求IDは、呼出元が起動の前に決めて持つUUID v4とする。"
            "記録は呼出元のセッションごとに持つ。\n"
            "復元・後始末: 応答を失ったときは別のIDで起動し直さず、`atk agents start-status`で同じIDを照会する。"
            "満員で断られたときは、`atk agents wait`で空きを待ち、同じIDで出し直せる。"
        ),
        "epilog": "実行例:\n\n  atk agents start-submit <UUID v4> '<依頼本文>' --step chores",
    },
    "atk agents start-status": {
        "summary": "要求IDの起動結果を照会する",
        "description": (
            "要求IDの起動結果を照会する。\n\n"
            "目的: 受け付けた起動と引き継ぎの成否を、起動の応答を失った後も同じ記録から確かめられるようにする。\n"
            "利用場面: `atk agents start-submit`で受け付けた起動の結果か、前任の`atk agents show`が`handoff_request_id`を返した引き継ぎの結果を確かめるとき。\n"
            "対象と出力: request_status（not_found、pending、started、failed、unknown）と、startedならsession_idを書く。"
            "担当の今の状態は`atk agents show`で確かめる。"
            "結果がエラーなら終了コード1を返す。\n"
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
            "対象と出力: 本文か定型の指示を届け、配送の結果（delivery）をJSONで書く。"
            "担当の応答は待たない。"
            "結果がエラーなら終了コード1を返す。\n"
            "delivery: steeredは実行中のターンへ届いた（既読は示さず、長いコマンドの実行中はターンの区切りまで届かない）。"
            "queuedは預かり、今のターンの後に次のターンとして渡す（預かったものは、送った順に全部まとめて渡す）。"
            "queuedの指示を早く届けるには、送った後に`atk agents kill`で今のターンを中断する。"
            "reply_startedは新しいターンを始めた。"
            "reply_handoff_required・reply_failed・reply_ambiguousは応答のnext_actionに従う。\n"
            "前提: 定型の指示の入力の名前は`atk run-script delegation-prompt -- --kind inputs <役割名>`で確かめる。\n"
            "復元・後始末: 届いたか分からないときは、`atk agents show <session_id> --delivery-id <delivery_id>`で確かめ、未配送なら同じ宛先・本文に同じ`--delivery-id`を付けて出し直す。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk agents send-message <session_id> '<本文>'\n"
            "  atk agents send-message <session_id> --instruction 再レビューせよ --param round=2 --param 対象HEAD=<完全OID>"
        ),
    },
    "atk agents kill": {
        "summary": "担当の実行中のターンを中断する",
        "description": (
            "担当の実行中のターンを中断する。\n\n"
            "目的: 続けなくてよい担当か、指示が届かない担当の作業を止める。\n"
            "利用場面: 担当の作業が不要になったとき。"
            "方針を直すだけなら`atk agents send-message`を使う。"
            "その応答のdeliveryが`queued`で、今のターンを切って指示を変える時は、追送を先に全部送り、その後で中断する。"
            "中断までに預かった追送は、次のターンで全部届く。先に中断すると、預かり済みの分だけで次のターンが始まり、後の追送はその終わりまで届かない。\n"
            "対象と出力: 中断を頼んで終了を待ち、状態をJSONで書く。"
            "結果がエラーなら終了コード1を返す。\n"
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
            "対象と出力: 成功すると空のオブジェクトを書く。"
            "結果がエラーなら終了コード1を返す。\n"
            "前提: 実行中の担当は破棄しない。"
            "先に`atk agents kill`で止める。\n"
            "復元・後始末: 未受領の結果も破棄されるため、先に`atk agents wait`で受け取る。"
        ),
        "epilog": "実行例:\n\n  atk agents stop <session_id>",
    },
    "atk agents transfer-ownership": {
        "summary": "前任の会話が起動した担当を引き取る",
        "description": (
            "前任の会話が起動した担当を引き取る。\n\n"
            "目的: 終了した前任が起動した担当の結果と通知を、後任の`atk agents wait`で受け取れるようにする。\n"
            "利用場面: 会話を交代した後、前任の担当が動作中か、結果が未回収で残るとき。"
            "process-loopの交代ではスーパーバイザーが自動で行う。\n"
            "対象と出力: 引き取った担当を書く。"
            "process-loopのオーケストレーターが前任のオーケストレーターを指定すると、退いた全世代の未回収の担当を引き取る。"
            "結果がエラーなら終了コード1を返す。\n"
            "前提: 前任の会話が終了していること。\n"
            "復元・後始末: 担当の作業は止めない。"
            "同じ引数で再実行しても重複しない。"
        ),
        "epilog": "実行例:\n\n  atk agents transfer-ownership --predecessor-session-id <前任のsession_id>",
    },
    "atk agents notify": {
        "summary": "自分を起動した委譲元へ本文を1件送る",
        "description": (
            "自分を起動した委譲元へ本文を1件送る。\n\n"
            "目的: 委譲先が自身のターンを終了せずに委譲元へ本文を1件届ける。"
            "委譲元の判断が要る事項を、委譲先の作業を止めずに早く届ける。\n"
            "利用場面: 想定外事象、エスカレーションまたは続行できない理由を完了報告より前に通知するとき。\n"
            "対象と出力: 環境変数から通知先と送信元を解決し、通知ファイルを1件作成する。\n"
            "前提: `AGENT_TOOLKIT_OWNER_SESSION`を保持する委譲先で実行し、本文を位置引数、`--body`、`--body-file`のいずれかで渡す。\n"
            "復元・後始末: 委譲先を起動した主体が`wait`の結果で受け取ると通知ファイルは削除される。"
            "非0で終了した場合は同じ事象を完了報告へ含める。"
        ),
        "epilog": "実行例:\n\n  atk agents notify 'チェックに使うコマンドが未導入で実行できない'",
    },
    "atk agents review-unavailable": {
        "summary": "対話確認の送信前レビュー担当を起動できない理由を1回分だけ記録する",
        "description": (
            "対話の確認ツール（`AskUserQuestion`・`ask_question`など）の送信前レビュー担当を起動できない理由を、"
            "この会話の次の1回分だけ記録する。\n\n"
            "目的: レビュー担当の起動障害で対話確認が永久に止まる事態を防ぐ。\n"
            "利用場面: `uwi-question-review`担当を起動できず、ユーザー確認を続ける必要があるとき。\n"
            "対象と出力: 現在の会話のセッション状態に起動不能理由を保存し、直後の1回の確認呼び出しで消費する。\n"
            "前提: `--reason`に空でない具体的な理由を指定する。\n"
            "復元・後始末: 次の確認呼び出しで自動的に消費される。"
        ),
        "epilog": "実行例:\n\n  atk agents review-unavailable --reason '利用枠上限のため担当を起動できない'",
    },
    "atk agents list": {
        "summary": "保持中の委譲セッションを識別・活動情報とともに一覧表示する",
        "description": (
            "保持中の委譲セッションを識別・活動情報とともに一覧表示する。\n\n"
            "目的: 委譲セッションの識別子、名前、モデル、状態と親子関係を一覧表示する。\n"
            "利用場面: 識別子を失ったセッションの回復または残作業の調査をするとき。\n"
            "対象と出力: 共有状態ファイルを読む。"
            "人の端末では、表示するセッションを持つルートと、活動記録のPID・作成時刻が生存を示すルートを見出しにしたツリーを表示し、各セッションIDの右側へラベルと`engine:model/effort`、直近の行動または進捗（利用上限の解除待ちとAPI再試行はその状態）、経過時間、コンテキスト使用量と状態を並べる。"
            "コンテキスト使用量は委譲先の直近のモデルのコンテキストのトークン数（累計課金量ではない）で、`53.5k/5%`のように小数1桁の`k`と、上限が分かる場合は整数の使用率で示す。"
            "上限が不明なら使用量だけ、使用量が不明なら使用量を省く。"
            "端末幅が狭い場合はセッションIDを省略せず右側の説明を短くする。"
            "`--watch`は人の端末で約2秒ごとに一覧を描き替え、Ctrl-Cで終了する。"
            "エージェント環境と端末以外への出力では`--watch`を拒否する。"
            "エージェント環境では同じルート配下のセッションを1行のJSONで返す。"
            "識別子、状態、ラベル、作業ディレクトリ、製品、未受領の結果の有無、活動の経過とAPI失敗の診断を返す。"
            "直近の操作が待機表明ならdisplay_statusにwaitingと示す。"
            "応答が同じ行を繰り返している間は`repeated_output`が`repeating`、それを止めて再開した後は`resumed`になる。"
            "`--json`を指定すると、どの環境でもモデルと接続、直近の操作、作成と開始の時刻も含む一覧をJSONで返す。"
            "コンテキスト使用量は人の端末の表示だけに含め、エージェント環境の出力には含めない。"
            "実行条件と委譲プロンプトは`atk agents show`が返す。\n"
            "前提: オプション省略時は未回収結果を持たない終了済みセッションを除く。\n"
            "復元・後始末: 読み取り専用のため不要。"
        ),
        "epilog": "実行例:\n\n  atk agents list\n  atk agents list --include-terminated\n  atk agents list --watch",
    },
    "atk agents show": {
        "summary": "指定した委譲セッションの詳しい状態を表示する",
        "description": (
            "指定した委譲セッションの詳しい状態を表示する。\n\n"
            "目的: 1件の委譲セッションの起動条件と現在状態を診断できる形で表示する。\n"
            "利用場面: 起動の本文、作業場所、モデルまたは停滞状況を調査するとき、または未確定の`send-message`の配送結果を`--delivery-id`で確かめるとき。\n"
            "対象と出力: 共有状態ファイルから指定セッションを読み、単一のJSON文書として標準出力へ書く。"
            "`--delivery-id`を指定した場合は配送結果（`mark`・`next_action`など）を`delivery`へ含める。"
            "`AI_AGENT`・`CODEX_CI`・`CLAUDECODE`・`CURSOR_AGENT`のいずれかが設定されたエージェント環境では空白を含めない1行で書き、それ以外の環境では字下げして書く。"
            "コンテキスト使用量を除き、いずれの環境でも値は同じである。"
            "活動は`seconds_since_activity`、API失敗は種別、HTTP状態、経過時間を返す。"
            "失敗で終わったセッションの理由は、結果の回収と解放の後も`error`で返す。"
            "エージェント環境でない場合だけ、観測済みのコンテキスト使用量と上限を`context_tokens`と`context_window`で返し、不明な値の項目は省く。\n"
            "前提: 対象と同じルートセッションで実行し、完全なセッション識別子を指定する。\n"
            "復元・後始末: 読み取り専用のため不要。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk agents show <session_id>\n"
            "  atk agents show <session_id> --delivery-id <delivery_id>\n\n"
            "実値の取得:\n\n"
            "  atk agents list"
        ),
    },
    "atk agents logs": {
        "summary": "Claude CodeとCodexのセッション記録を表示・markdown出力する",
        "description": (
            "Claude CodeとCodexのセッション記録を表示・markdown出力する。\n\n"
            "目的: 保存済みセッションの発話と操作を読み、markdownへ出力する。\n"
            "利用場面: 1件の経過を調べるか、複数の記録をまとめて保存するとき。\n"
            "対象と出力: Claude Codeの親・サブエージェント、Codex、agents_serverが保存したAntigravity・OpenCodeの出力を扱う。"
            "形式を省略した場合は時刻・種別・本文をtextで表示する。"
            "text表示は`--verbose`を付けない場合に会話の流れを要約し、ツール呼び出し・成功したツール結果・思考を除いて各本文を2000文字で切り詰める。"
            "`--verbose`は全イベントを全文で表示する。"
            "`--responses`はエージェントの応答だけを全文で表示する。"
            "どちらも項目の間に空行を1行置く。"
            "`--format markdown`では会話とツールの詳細を描画する。"
            "担当のID（`a2-`で始まる）を渡すと、交代で替わった会話を古い順に全部出し、境目に`--- 会話が替わった: <前の会話ID> → <次の会話ID> ---`を置く。"
            "会話のIDを渡すとその会話だけを、`--follow`では最新の会話だけを出す。\n"
            "`--all`と`--project-dir`はClaude Codeの親とCodexの記録を一括選択し、`--output-dir`は1件1ファイルへ保存する。\n"
            "前提: ローカルのセッション記録の読取権限を持つ。"
            "Antigravityを直接起動したセッションのDBは対象外。"
            "`--follow`は単一IDのtext表示でだけ使い、Ctrl-Cで終了する。"
            "`--verbose`と`--responses`はtext表示でだけ使う。\n"
            "復元・後始末: 出力ファイルは上書きせず、不要ならユーザーが保存先から削除する。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk agents logs <session_id>\n"
            "  atk agents logs <session_id> --verbose\n"
            "  atk agents logs <session_id> --responses --since 2026-12-19T09:00:00+09:00\n"
            "  atk agents logs <session_id> --verbose --since 2026-12-19T09:00:00+09:00 --until 2026-12-19T09:10:00+09:00\n"
            "  atk agents logs <session_id> --format markdown\n"
            "  atk agents logs --all --format markdown --output-dir <保存先の絶対パス>\n"
            "  atk agents logs --project-dir <プロジェクトの絶対パス> --latest 3 --format markdown\n"
            "  atk agents logs <session_id> --follow\n\n"
            "実値の取得:\n\n"
            "  atk agents list"
        ),
    },
    "atk agents-exit-session": {
        "summary": "現在の対話CLI本体を識別して終了を要求する",
        "description": (
            "現在の対話CLI本体を識別して終了を要求する。\n\n"
            "目的: 現在の対話CLI本体だけへ安全に終了を要求する。\n"
            "利用場面: 完了報告後に現在のセッションを自律終了するとき。\n"
            "対象と出力: プロセス祖先、実行ファイルおよび開始情報が現在の対象と一致するかを再度確認する。"
            "Function hooksを読み込んだClaude Codeでは`exit_requested`を返し、ターンの完了後に`/exit`を実行する。"
            "未読込のClaude Codeと、LinuxのCodex・Antigravity CLI（agy）では、一致した単一PIDへ終了要求を送る。"
            "標準出力へ機械可読な実行記録を返す。\n"
            "前提: 呼び出し元の入力からPIDやセッション識別子を受け取らず、現在の対話CLIを祖先から識別する。\n"
            "復元・後始末: 識別できない環境では停止しない。"
            "対話CLIでの終了操作だけを条件付きで案内する。"
        ),
        "epilog": ("実行例:\n\n  atk agents-exit-session"),
    },
}
