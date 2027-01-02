PROCESS_LOOP_HELP: dict[str, dict[str, str]] = {
    "atk wi glatasks": {
        "summary": "GLATasksの対象リストの未完了タスク照会と状態更新を行う",
        "description": (
            "目的: 設定されたGLATasksの対象リストから未完了のタスク（activeとrunning）を取得し、取り込みの開始・完了時に状態を更新する。\n"
            "利用場面: process-loopの定期の仕事（6時間ごと）か手動の確認で、GLATasksのタスクを取り込み、方針をUWIで確かめるとき。"
        ),
        "epilog": (
            "実行例:\n\n  atk wi glatasks check --json\n  atk wi glatasks update --list-id 1 --task-id 10 --status running"
        ),
    },
    "atk wi glatasks check": {
        "summary": "設定されたGLATasksの対象リストから未完了のタスク（activeとrunning）を取得する",
        "description": (
            "目的: glatasks_urlとglatasks_list_nameで指定したリストからstatusがactive（未着手）とrunning（処理中）のタスクを取得する。\n"
            "対象と出力: 未設定または取得成功は終了コード0、未連携・トークン失効は終了コード2、その他の接続・設定エラーは終了コード1。"
        ),
        "epilog": "実行例:\n\n  atk wi glatasks check\n  atk wi glatasks check --json",
    },
    "atk wi glatasks update": {
        "summary": "GLATasksのタスクの状態（running・completed・active等）を更新する",
        "description": (
            "目的: GLATasks上の指定タスクの状態を更新し、必要なら本文末尾へUWIファイル名などの1行を追記する。\n"
            "対象と出力: GLATasksのタスクを書き換える。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk wi glatasks update --list-id 1 --task-id 10 --status running\n"
            "  atk wi glatasks update --list-id 1 --task-id 10 --status completed --append-note 'UWI: <ファイル名>'"
        ),
    },
    "atk wi process-loop": {
        "summary": "process-loopのスーパーバイザーを起動し、稼働を照会し、オーケストレーターへ伝える",
        "description": (
            "process-loopのスーパーバイザーを起動し、稼働を照会し、オーケストレーターへ伝える。\n\n"
            "目的: LLMのオーケストレーターのセッションをスーパーバイザーが起動・起こし・交代・停止し、WI処理を常駐して進める。\n"
            "利用場面: スーパーバイザーを起動するとき（run）、稼働を確かめるとき（status）、次のリリースに入るAWIや処理量・滞留・レーン・負荷の集計を読むとき（snapshot）、/interveneからオーケストレーターへ伝えるとき（tell）、オーケストレーターが交代を求めるとき（handoff）、オーケストレーターが判断を記録するとき（judgment）、担当のDBから過去の改善の調査の返却を照会するとき（surveys）、点検報告をprocess-loop画面の概要に表示するとき（judgment report）、オーケストレーターが効率の点検の実施を記録するとき（periodic-done）、自ホストのdotfilesの更新候補を確認するとき（dotfiles-candidate）、止めるとき（stop）。\n"
            "対象と出力: 各サブコマンドを参照する。\n"
            "前提: 同じOSアカウントの状態ディレクトリ`process-loop/supervisor/`を使う。\n"
            "復元・後始末: 各サブコマンドを参照する。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk wi process-loop run\n"
            "  atk wi process-loop status\n"
            "  atk wi process-loop logs\n"
            "  atk wi process-loop snapshot"
        ),
    },
    "atk wi process-loop run": {
        "summary": "process-loopのスーパーバイザーを前景で起動する",
        "description": (
            "process-loopのスーパーバイザーを前景で起動する。\n\n"
            "目的: オーケストレーターのセッションを起動し、担当のターン終了などの契機で起こし、交代と停止を制御する。\n"
            "利用場面: WI処理を常駐して進めるとき。\n"
            "対象と出力: 状態ディレクトリの`process-loop/supervisor/`に`run.lock`、稼働の記録`runner.json`、配送の読み位置とオーケストレーターのセッションIDの記録`state.json`（歴代のオーケストレーターの一覧を含む）を書く。"
            "オーケストレーターをagents_serverの委譲先として起動し、担当とオーケストレーターのターン終了・`tell`の伝言・リリースの便の締切・定期の仕事の結果を、オーケストレーターのターンの区切りで1通にまとめて送る。"
            "定期の仕事のうち、自ホストのdotfilesの更新、CI失敗とIssue・PRの確認、公開待ちと放置されたレーンの点検、キューの再判定、点検報告（前回からの変化の確認）は30分、CopilotとDependabotの報告の確認は1時間、ログ点検は3時間、GLATasksの取り込みは6時間、WIが待つPyPI・npmの新しいバージョンの確認は24時間、追従一覧の確認は7日ごとにスーパーバイザーがコマンドで進め、判断か処置が要る時だけ出力を渡す。"
            "依存の一括更新は、対象を個人のスキル`operate-ak110-projects`の表に登録した環境だけで、着手できるAWIのあるプロジェクトを1日1回まで更新し、CIに合格したら取り込む（30分ごとに判定し、更新の途中なら終了待ちが最長で約2時間延びる）。"
            "dotfilesの公開担当が別の場所にあり、`develop`を追跡するホストでは、dotfilesの更新は、前回の成功した更新の開始から3時間空ける。"
            "効率の点検は24時間ごとに期日を渡す。"
            "オーケストレーターが止まったとき、`handoff`で交代を求めたとき、配布物が更新されたとき、コンテキスト使用量が上限を超えたときは後任を起動する。"
            "スーパーバイザーと、スーパーバイザーが起動する担当は、update-dotfilesが作るローカル導入用マーケットプレイス（`.local-plugin-marketplace/.claude-plugin/marketplace.json`）のagent-toolkitの`source`が指す公開中の配布物で動く。"
            "作業ツリーから起動したときは公開中の配布物で起動し直し、`source`が別の配布物へ変わったときだけ自分を起動し直す（作業ツリーの変化では起動し直さない）。"
            "ローカル導入用マーケットプレイスがないか`source`を読めない時と`--launched-code`を指定したときは、起動したコードのまま動き、その配布物の世代が変わったら自分を起動し直す。"
            "`stop`かシグナル（SIGTERM・SIGINT）で終了コード0で終わる。"
            "オーケストレーターの停止・起動失敗が1時間に3回に達すると、スーパーバイザーは終了せず、30分休んでから再試行する。"
            "休止だけでは通知せず、`status`が理由と再開予定を示す。"
            "起動失敗など、スーパーバイザーが追跡する失敗が同じ理由で30分続く場合は、Web Pushで一度知らせる。\n"
            "Linuxでは設定`process_loop_service`を`true`にすると（`atk config set process_loop_service true`か`atk serve`の設定画面）、systemdのユーザーサービス`atk-process-loop.service`として常駐し、異常終了とPCの再起動の後も自動で起動する。\n"
            "前提: 同じOSアカウントで1つだけ動く。"
            "2つ目の起動は稼働中のPIDを示して終了コード0で戻る。\n"
            "復元・後始末: 終了時に`run.lock`を放す。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk wi process-loop run\n"
            "  agent-toolkit/scripts/atk wi process-loop run --launched-code  # 作業ツリーのコードのまま試走する"
        ),
    },
    "atk wi process-loop status": {
        "summary": "process-loopのスーパーバイザーの稼働と採用件数を表示する",
        "description": (
            "process-loopのスーパーバイザーの稼働と採用件数を表示する。\n\n"
            "このホストと、設定`remote_hosts`の各場所のスーパーバイザーの稼働（稼働中・停止・応答なし）、今のオーケストレーター、直近3時間と30分の採用件数（参考値）、放置されたWI（進められるのに担当がいない時間の合計が6時間以上の通常のAWI）、利用枠のために始められないWI、リポジトリごとのWIの区分とレーンの使用数を示す。"
            "何も変えない。\n"
            "使う形: このホストだけなら`--local`、機械で読むなら`--json`（`--at`で時刻を指定）。"
            "場所の名前はそのまま`tell --to`に渡せる。\n"
            "注意: 応答なしは停止の根拠にならない。"
            "採用件数は、同期せずに手元の履歴から数える。"
        ),
        "epilog": (
            "実行例:\n\n  atk wi process-loop status\n  atk wi process-loop status --local\n  atk wi process-loop status --json"
        ),
    },
    "atk wi process-loop logs": {
        "summary": "このホストのprocess-loopのサービス状態と直近ログを表示する",
        "description": (
            "このホストのprocess-loopのサービス状態と直近ログを表示する。\n\n"
            "目的: process-loopが停止したり起動を繰り返したりするとき、現在の状態と直前の失敗を確かめる。\n"
            "利用場面: Linuxでprocess-loopをサービスとして動かしているときの障害調査。\n"
            "対象と出力: 現在のユーザーのatk-process-loop.serviceの状態とジャーナルの末尾80行をページャーなしで示す。"
            "長いログ行も省略しない。"
            "どちらかの取得に失敗しても読めた方を表示する。"
            "照会の失敗や未対応の環境では理由と案内を出して終了コード1で戻る。"
            "サービスや設定は変更しない。\n"
            "前提: systemdを使えるLinux。"
            "前景起動のログは起動元の端末で読む。\n"
            "復元・後始末: 読み取り専用のため不要。"
        ),
        "epilog": "実行例:\n\n  atk wi process-loop logs",
    },
    "atk wi process-loop snapshot": {
        "summary": "process-loopの処理量・滞留・次のリリースに入るAWI・レーン・負荷を集計する",
        "description": (
            "process-loopの処理量・滞留・次のリリースに入るAWI・レーン・負荷を集計する。\n\n"
            "目的: 監査役・/intervene・オーケストレーターが、オーケストレーターのセッションを読む前に客観的な成果と停滞の事実を把握する。\n"
            "利用場面: 監査・継続監視の開始時、定期の仕事で処理量と滞留を確かめるとき、WIがいつ終わるかを聞かれたとき。\n"
            "対象と出力: このホストでのスーパーバイザーの稼働とホスト名・最終起こし経過時間・未達積残（配送保留を除く）・担当へ渡るのを待つ伝言と項目、直近30分と3時間の採用件数（1件の仕事と数える件数とその要望・不具合・種別なしの内訳、束ねた代表と公開後の確認を含めた件数）・新規件数・交代回数、放置されたWI（進められるのに担当がいない時間の合計が6時間以上の通常のAWI）と枠待ちの件数、直近48時間に採用したWIの登録から採用までの時間（半分と9割が収まる時間。5件以上採用したリポジトリごと。公開後の確認と束ねた代表は除く）、次のリリースに入る採用済みAWI（origin/developだけに対応コミットがあるもの）のファイル名と表題、キューのマージ用・hold・cooldown・未回答UWI件数、リポジトリとブランチごとのWIの区分（未割当・再開・一括着手可・先行の処理待ち・レーンに割り当て済み・他のセッションが処理中・公開担当の取り込み待ち）の件数とレーン数（「使用中N/上限M（担当が動作中・担当停止・回収待ち）」。"
            "使用中は`atk lane create`が空き番号を探す時に使用中とする割当、上限は作成と同じ値）、このスーパーバイザーの稼働中レーンと直近3時間に取り込んだレーンごとの経過時間・直近報告・段階（起動・取り込み・受け渡し・停止）の時刻と隣り合う段階の所要・取り込み時の検証とその失敗・実行レビューの回数（記録にない値は「未記録」）、検証枠の混雑とCPU負荷を出力する。"
            "`--json`で機械可読なJSONを返す。"
            "ファイルは変更しない。\n"
            "前提: スーパーバイザーと同じ状態ディレクトリとprivate-notesを読む。\n"
            "復元・後始末: 読み取り専用のため不要。"
        ),
        "epilog": "実行例:\n\n  atk wi process-loop snapshot\n  atk wi process-loop snapshot --json",
    },
    "atk wi process-loop candidates": {
        "summary": "process-loopの次の割り当てと、割り当ての順に並べた候補を出す",
        "description": (
            "process-loopの次の割り当てと、割り当ての順に並べた候補を出す。\n\n"
            "目的: オーケストレーターが順番を選び直さず、着手できるWIを古いものから割り当てる。\n"
            "利用場面: オーケストレーターがキューを再判定するとき、レーンへ割り当てるとき。\n"
            "対象と出力: process-loopの対象として登録したリポジトリとブランチごとに、WIの区分（未割当・再開・一括着手可・先行の処理待ち・レーンに割り当て済み・他のセッションが処理中・公開担当の取り込み待ち）の件数を`atk status`などと同じ形で示す。"
            "続けて次を出す。\n"
            "「次の割り当て」は、列の先頭のWIと同じリポジトリ・ブランチのWIを列の順に12件まで集めたもので、実行できる`atk lane create`のコマンドを添える。"
            "8件に満たなければ追加を受けられるレーンへ足し、レーンの上限で始められない対象は列の次の対象へ進む。"
            "終了待ちの間は示さない。\n"
            "「すぐ処置するもの」は、列を待たない回答済みUWI、マージ用AWI、担当がいない処理中のWIである。\n"
            "「割り当ての列」は、全対象の始められる通常のAWIを`priority`の`high`・`normal`・`low`の順、同じ優先度では古い順に並べたもので、依存でつながる未着手のWIは、最も高い優先度と最も古い登録に合わせた1組にして先行から並べる。"
            "先行がこの場所のレーンで処理中なら「lane-02へ足す」とレーンを示し、別の場所や複数のレーンで処理中なら列に入れず「先行の処理待ち」の件数と先行だけを示す。\n"
            "`judgment selection`の判断を`別の場所に任せる`で始めたWIは、次のキューの再判定まで列から外して別に示す。\n"
            "候補の1行には、ファイル名、登録からの日数、対象、区別、表題、印、前回の判断と時刻を載せる。"
            "印は、判断の記録がない〔新〕、判断の後に本文か区別が変わった〔変〕、どちらも変わっていない〔済〕の3つで、区別を変えないfrontmatterの変更は数えない。"
            "オーケストレーターのセッションで最初の表と、他のセッションからの表では、区別のない〔済〕のうち先頭から10件を超える分の表題を省き、同じ判断のWIを1行にまとめる。"
            "同じオーケストレーターの2回目からの表では、〔新〕〔変〕、区別が前の表から変わったもの、先頭から10件の〔済〕だけを出し、変わらない候補は件数を示す。"
            "`--all`は全件を表題付きで出す。"
            "対象の一部でも取得できなければ失敗する。"
            "オーケストレーターのセッションから実行すると、表に出した時点の本文のダイジェストを状態ディレクトリの`selection.json`へ控え、候補でなくなったWIの判断を消す。\n"
            "前提: スーパーバイザーと同じ状態ディレクトリとprivate-notesを読む。"
            "`--pull`で取得してから表示する。\n"
            "復元・後始末: 不要。"
        ),
        "epilog": "実行例:\n\n  atk wi process-loop candidates --pull\n  atk wi process-loop candidates --all",
    },
    "atk wi process-loop tell": {
        "summary": "オーケストレーターへ、エージェントの注記・依頼を伝える",
        "description": (
            "オーケストレーターへ、送り手の注記・依頼を伝える。\n\n"
            "目的: 監査役・オーケストレーター・会話中のエージェントが、事実の連絡と自分の依頼を届ける。"
            "ユーザーの指示は、`atk wi add`でAWIに登録する（数分でオーケストレーターが読む）。\n"
            "使う形: 事実の連絡と依頼を`--note`に書く（ユーザーに尋ねずに送ってよい）。"
            "届ける場所を選ぶなら`--to <ユーザー>@<ホスト>`。どのホストから送ってもよい。\n"
            "届いたかの確認: `--status <ID>`（`--wait <秒数>`で待つ）。"
            "終了コードは、配達の印あり0、上限まで未配達3、取り下げ4、確認不能5。\n"
            "取り消し: `--release <ID>`。エージェントは理由を`--note`に書く。\n"
            "注意: 次のターンの区切りで届く。スーパーバイザーが止まっていれば、次に起動した時に届く。"
            "委譲先のセッションから送れるのは、今のオーケストレーターだけで、"
            "`--to`で指した別の場所への伝言と、理由付きの`--release`に限る（ほかは終了コード2）。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk wi process-loop tell --note '処理中のWIの本文へ訂正を追記した'\n"
            "  atk wi process-loop tell --note 'このPCの空き容量を確かめて' --to user@example-host\n"
            "  atk wi process-loop tell --release msg-1765000000000000000-circe-1234 --note '宛先が誤っていた'\n"
            "  atk wi process-loop tell --status msg-1765000000000000000-circe-1234 --wait 600"
        ),
    },
    "atk wi process-loop handoff": {
        "summary": "オーケストレーターが後任への交代を求める",
        "description": (
            "オーケストレーターが後任への交代を求める。\n\n"
            "目的: オーケストレーターが作業の区切りで引き継ぎを渡し、後任へ交代する。\n"
            "利用場面: オーケストレーターがコンテキスト使用量の目安を超えたと知らされ、作業の区切りに達したとき。\n"
            "対象と出力: 引き継ぎをスーパーバイザーの記録`handoffs/`へコピーし、交代の求めを書く。"
            "スーパーバイザーはオーケストレーターのターンの終了で後任を起動し、後任への最初の伝言に引き継ぎの所在を添える。"
            "成功の表示は受付で、モデルのターンの後もバックグラウンドの処理が残る間は交代が始まらない。"
            "求めてから10分たっても残れば、スーパーバイザーは同じセッションへ未成立と知らせて伝言の配送を再開する。"
            "未成立の求めは`atk wi process-loop status`にも出る。"
            "オーケストレーターのセッション以外からの実行は終了コード2で拒否する。\n"
            "前提: オーケストレーターのセッションから使う。\n"
            "復元・後始末: 不要。"
        ),
        "epilog": "実行例:\n\n  atk wi process-loop handoff --file <引き継ぎの絶対パス>",
    },
    "atk wi process-loop judgment": {
        "summary": "画面の概要に点検報告を残す、または段取りと選定の判断を記録・取消する",
        "description": (
            "オーケストレーターの判断を記録し、process-loop画面でユーザーが読めるようにする。\n\n"
            "目的: 点検報告（report）、その場所だけの段取り（lane-reason）、割り当てなかったWIごとの判断（selection）を残す。\n"
            "利用場面: 点検を終えたとき、段取りを決めたとき、候補を割り当てなかったとき。"
            "1件のWIに結び付く判断はそのWIへ追記する。\n"
            "対象と出力: reportは直近20件を残す。"
            "lane-reasonは、--partで名付けた部分ごとに書き直せ、ほかの部分は変わらない。"
            "--partを省くと全体を置き換える。後任の起動の依頼には全部の部分が載る。"
            "selectionは、WI名をキー、判断を値とするJSONで複数件を一度に書く（表に出すのは60文字まで。"
            "最後に出したcandidatesの表にないWIがあれば何も書かない）。"
            "判断を「別の場所に任せる」で始めたWIは、次のキューの再判定まで割り当ての列から外れる（1件1回。"
            "highなど任せられないものは断る）。\n"
            "前提: 現在のオーケストレーターのセッションから実行する。\n"
            "復元・後始末: lane-reasonは--clear、selectionは値を空にして消す。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk wi process-loop judgment report --file <本文の絶対パス>\n"
            "  atk wi process-loop judgment lane-reason --part 割り当て --text '<段取り（外す条件: <条件>）>'\n"
            "  atk wi process-loop judgment selection --file <JSONの絶対パス>"
        ),
    },
    "atk wi process-loop surveys": {
        "summary": "担当のDBに残る改善の調査の返却を一覧・照会する",
        "description": (
            "担当のDBに30日残る改善の調査の返却を、主題ごとの短い一覧または詳細で表示する。\n\n"
            "目的: オーケストレーターが次の調査の題材を選ぶ時と、調査の担当が前回の範囲・基点・読み残しを確かめる時に、"
            "別のファイルやlane_reasonへ書き写さずに返却の原文を引く。\n"
            "利用場面: 余り枠の次の調査の題材を選ぶとき（引数なしの一覧）、調査の担当が同じ題材・リポジトリの前回の返却を読むとき（--show <語>）。\n"
            "対象と出力: 役割improvement-surveyで起動した調査と、2026-12-26以降の役割未指定の調査（0件の回を含む）を対象とする。"
            "引数なしでは主題・リポジトリごとに、最新の返却、続けて0件だった回数、次に調べてよい時刻（0件の後は2時間空ける）の短い一覧、--show <語>では一致する返却の全文を新しい順に出す。"
            "ファイルは変更しない。\n"
            "前提: このホストの担当のDB（agents-runner/state.db）を読む。\n"
            "復元・後始末: 読み取り専用のため不要。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk wi process-loop surveys\n"
            "  atk wi process-loop surveys --show webui\n"
            "  atk wi process-loop surveys --query dotfiles --limit 20"
        ),
    },
    "atk wi process-loop periodic-done": {
        "summary": "オーケストレーターが済ませた効率の点検を記録する",
        "description": (
            "現在のオーケストレーターが、スーパーバイザーから期日として渡された効率の点検（`efficiency`）を済ませたことを記録する。\n\n"
            "目的: スーパーバイザーが前回の実施から次の期日を数えられるようにする。\n"
            "利用場面: オーケストレーターが効率の点検を済ませたとき。"
            "ほかの定期の仕事はスーパーバイザーが進めて記録する。\n"
            "対象と出力: process-loopの状態ディレクトリの`periodic.json`へ今の時刻を書く。\n"
            "前提: 現在のオーケストレーターのセッションから実行する。"
            "他のセッションからは失敗し、記録を変えない。\n"
            "復元・後始末: 不要。"
            "記録しなければスーパーバイザーは次の起こしで再び渡す。"
        ),
        "epilog": "実行例:\n\n  atk wi process-loop periodic-done efficiency",
    },
    "atk wi process-loop dotfiles-candidate": {
        "summary": "自ホストのdotfilesの検収済み公開候補を選定する",
        "description": (
            "自ホストのdotfilesの追跡ブランチから検収済みの公開候補（完全OID）を選び、現行の配布物と照合する。\n\n"
            "目的: 定期の自ホスト更新とスーパーバイザーの自動更新で、developの初回CI成功祖先とmasterの追跡先端を同じ基準で選定する。\n"
            "利用場面: オーケストレーターが定期の`dotfiles-update`で更新候補を調べるとき、または手動で更新候補を確かめるとき。\n"
            "対象と出力: 追跡先を`git fetch`し、developはプッシュイベントのCI初回試行が完了・成功した追跡refの最新の祖先、masterは追跡refの先端を選ぶ。"
            "`atk serve versions`で現行配布物と照合し、状態（update・up_to_date・no_candidate・error）、ブランチ、候補OID、理由を標準出力へ書く（`--json`でJSON出力）。"
            "リポジトリの作業ツリーと配布物は変更しない。\n"
            "前提: 対象の作業ツリーにupstreamが設定され、developブランチでは`gh`でGitHub Actionsを照会できること。\n"
            "復元・後始末: 読み取り専用（フェッチのみ）のため不要。"
        ),
        "epilog": "実行例:\n\n  atk wi process-loop dotfiles-candidate\n  atk wi process-loop dotfiles-candidate --json",
    },
    "atk wi process-loop glatasks": {
        "summary": "定期の回を待たずに、GLATasksのタスクの取り込みを始める",
        "description": (
            "定期の回を待たずに、GLATasksのタスクの取り込みを始める。\n\n"
            "目的: リストに入れたタスクを、6時間ごとの定期の回より早く取り込ませる。\n"
            "利用場面: 急ぐタスクを入れた時と、atk serveのprocess-loop画面で「GLATasks連携」を押した時。\n"
            "対象と出力: 公開担当の場所（全体で1か所）で実行する。"
            "未完了のタスクの件数を調べて示し、未着手があれば、動いているprocess-loopへ渡す。"
            "オーケストレーターはターンの区切りで受け取り、担当へ渡す。"
            "未完了がないか、取り込み中だけなら、オーケストレーターを起こさずに終わる。"
            "どちらも実施として記録し、次の定期の回はここから6時間後になる。"
            "前の結果が届く前と、照会の途中では重ねて始めず、その旨を示して終了コード0で終わる。"
            "未設定、公開担当でない場所、process-loopの停止中・終了待ち、未連携・認証切れでは、理由と次の操作を示して終了コード2で終わる。"
            "GLATasksからタスクを取得できない時は1で終わる。"
            "始められなかった時は実施を記録しない。\n"
            "前提: glatasks_urlとglatasks_list_nameを設定し、公開担当の場所のatk serveでGLATasksと連携してある。\n"
            "復元・後始末: 渡した取り込みをやめるには、`atk wi add`でその指示をAWIに登録する。"
        ),
        "epilog": "実行例:\n\n  atk wi process-loop glatasks",
    },
    "atk wi process-loop stop": {
        "summary": "process-loopのスーパーバイザーとオーケストレーターを止める",
        "description": (
            "process-loopのスーパーバイザーとオーケストレーターを止める。\n\n"
            "目的: オーケストレーターを区切りで止め、スーパーバイザーも終える。"
            "担当とWIの所有（`processing`のまま）は残り、次のrunで続く。\n"
            "利用場面: WI処理の常駐を止めるとき。\n"
            "対象と出力: 引数なしでは停止の求めを書く。"
            "スーパーバイザーはオーケストレーターのターンの区切りか、担当の終了などを待って結果を保留した時に止まる。"
            "止まるまでの間は、常駐の側からの新しい`atk lane create`を断り、既存のレーンの続きは通す。"
            "このホストのスーパーバイザーが止まっていれば何もせず終了コード0で終わる（別のホストのスーパーバイザーは止めない。"
            "止めるには、そのホストで`stop`を実行する）。"
            "サービスとして常駐させている場合、サービスは有効のまま残り、PCの再起動後に再び起動する。"
            "`--drain`は、このホストを終了待ちにする。"
            "新しいWIとレーンを受け付けず、着手済みの仕事が取り込みか受け渡しまで終わり、担当とプッシュの途中のものがなくなったら止まる。"
            "サービスは無効にし、設定`process_loop_service`も`false`にするため、PCの再起動後も起動しない。"
            "動いていなければ記録を書かず終了コード2で終わる。"
            "残りの担当の数と待っている理由は`status`・`snapshot`と`atk serve`のprocess-loop画面が示す。"
            "`--resume`は終了待ちを解除して通常の動作に戻す（止まり始めた後は終了コード1）。"
            "`--drain`と`--resume`は、常駐のオーケストレーターとその担当からは受け付けない。"
            "終了待ちの間に引数なしで実行すると、仕上げを待たずに止まる。\n"
            "前提: スーパーバイザーと同じ状態ディレクトリを使う。\n"
            "復元・後始末: 次の`atk wi process-loop run`で再開する。"
            "サービスは`systemctl --user start atk-process-loop.service`か、設定`process_loop_service`の`true`の再保存で再開する。"
        ),
        "epilog": (
            "実行例:\n\n  atk wi process-loop stop\n  atk wi process-loop stop --drain\n  atk wi process-loop stop --resume"
        ),
    },
}
