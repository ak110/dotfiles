from agent_toolkit._review import table_inputs

REVIEWS_HELP: dict[str, dict[str, str]] = {
    "atk review-records": {
        "summary": "レビュー指摘管理表を保存・取得・一覧表示する",
        "description": (
            "レビュー指摘管理表を保存・取得・一覧表示する。\n\n"
            "目的: 実行レビューの指摘と対応を、後から別のホストでも読み、続きから使えるようにする。\n"
            "利用場面: 表を保存するとき、保存済みの表を更新するとき、作業先に残る表を確かめるとき。\n"
            "対象と出力: WI単独の表とCI対応の表を扱う。"
            "以前のバージョンで作った処理対象WI一覧も、付属の表と一緒に同じ操作で保存・取得できる。"
            "サブコマンドを指定しない場合は`list`と同じく、作業先に残る記録を表示する。\n"
            "前提: 旧名の `atk wi-processing-lists` と `atk plans` でも同じ操作を実行できる。\n"
            "復元・後始末: 保存結果はprivate-notesのGit履歴から復元できる。"
        ),
        "epilog": "実行例:\n\n  atk review-records list",
    },
    "atk review-records checkout": {
        "summary": "保存済みのレビュー指摘管理表を作業先へ取得する",
        "description": (
            "保存済みのレビュー指摘管理表を作業先へ取得する。\n\n"
            "目的: 保存済みの記録を編集できるようにする。\n"
            "利用場面: レビューの続きを別のホストで始めるとき、保存済みの表へ指摘や対応を足すとき。\n"
            "対象と出力: 取得元と同じ名前の作業ディレクトリに複写し、取得したパスを表示する。"
            "以前のバージョンで作った処理対象WI一覧も取得できる。\n"
            "前提: 新旧に同じ相対パスがある場合は絶対パスで指定する。"
            "同名の作業ファイルは上書きしない。\n"
            "復元・後始末: 更新後は `atk review-records commit` で取得元へ保存する。"
        ),
        "epilog": "実行例:\n\n  atk review-records checkout <保存済みの表の絶対パス>",
    },
    "atk review-records commit": {
        "summary": "レビュー指摘管理表をprivate-notesへ保存する",
        "description": (
            "レビュー指摘管理表をprivate-notesへ保存する。\n\n"
            "目的: 作業中の記録を後から参照できるようにする。\n"
            "利用場面: CI対応の表か、`atk lane submit`を使わずに渡す実装の表を保存するとき、保存済みの表を直した後に戻すとき。"
            "レーンのWI単独の表は`atk lane submit`が保存するため、保存できなかったと警告された時だけ使う。\n"
            "対象と出力: WI単独の表は作業先直下の絶対パスで指定し、作成年月のディレクトリへ移動する。"
            "CI対応の表は保存先のciに置く。"
            "取得した記録は取得元に保存する。"
            "以前のバージョンで作った処理対象WI一覧は、付属の表と一緒に保存する。"
            "対象を限定してコミット・プッシュする。\n"
            "前提: ローカルだけに保存する場合は --skip-push を指定する。\n"
            "復元・後始末: 保存に失敗した場合は作業ファイルを保持する。"
        ),
        "epilog": "実行例:\n\n  atk review-records commit <表の絶対パス>",
    },
    "atk review-records list": {
        "summary": "作業先に残るレビュー指摘管理表を表示する",
        "description": (
            "作業先に残るレビュー指摘管理表を表示する。\n\n"
            "目的: まだ保存していない記録を把握する。\n"
            "利用場面: 保存し忘れた表や、以前のバージョンで作った処理対象WI一覧が残っていないかを確かめるとき。\n"
            "対象と出力: 絶対パス・最終更新時刻の順でTSVを出力する。"
            "該当する記録がなければ空になる。\n"
            "前提: 旧作業先と新作業先の両方が対象。\n"
            "復元・後始末: 記録の本文は変更しない。"
        ),
        "epilog": "実行例:\n\n  atk review-records list",
    },
    "atk review-table": {
        "summary": "レビュー指摘管理表（7列TSV）を操作する",
        "description": (
            "レビュー指摘管理表（7列TSV）を操作する。\n\n"
            "目的: 実行レビューの指摘、指摘レベル、対応内容を7列のTSVへ排他的に記録し、指摘ごとの採否と対応を後から確かめられるようにする。"
            "保存済みの旧形式のレビュー指摘管理表も読み取る。\n"
            "利用場面: レビュー担当が指摘を追加するとき。"
            "レビューイーが応答を記録するとき。"
            "保存済みの旧レビュー結果を参照するとき。\n"
            "対象と出力: 現行のレビュー指摘管理表を読み書きし、保存済みの旧形式のレビュー指摘管理表は読み取り専用で扱う。"
            "private-notesの新旧の保存先にある表は直接更新できない。"
            "更新する場合は、`atk review-records checkout <保存元の絶対パス>`で取得し、出力された表を更新してから`atk review-records commit <取得先の絶対パス>`で保存する。"
            "サブコマンドを指定しない場合はサブコマンド一覧を標準出力へ書き、何も変更しない。\n"
            "前提: WIの表の新規作成には--new-wiを使い、既存の表は絶対パスで指定する。"
            "同時更新は本コマンドが排他制御する。\n"
            "復元・後始末: 記録した行の取り消しは、表を保管するリポジトリのGit履歴から行う。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk review-table show <表のパス>\n\n"
            "列は`round`、`track`、`location`、`issue`、`level`、`response`、`no-response-reason`の順とする。"
            "対応要否は専用の列を持たず、`response`と`no-response-reason`のどちらが埋まっているかで表す。"
            "`level`は空か、`要件`、`仕様`、`詳細`、`実装`のいずれかとする。"
            "新しく記録する行では`track`に`exec-review`を指定する。"
            "`plan-review`、`implementation-review`、`plan-conformance`および`independent`は保存済みの表の読み取り互換として扱い、`implementation-review`は読み込み時に`exec-review`へ正規化する。"
            "保存済みの8列形式は`response-needed`を読み込みの対象から外す。"
            "保存済みの7列形式のうち5列目が`yes`・`no`の値域を持つ行は旧形式とみなし、`level`を空として`response-needed`を読み込みの対象から外す。"
        ),
    },
    "atk review-table init": {
        "summary": "空のレビュー指摘管理表を作成する",
        "description": (
            "空のレビュー指摘管理表を作成する。\n\n"
            "目的: 行を持たない空の実行レビュー指摘管理表を作成し、作成したパスを標準出力へ書く。"
            "レビューの指摘と対応を同じ表へ記録し始められるようにする。\n"
            "利用場面: 指摘が0件でも表を残すとき。指摘があればaddで直接作れる。\n"
            "対象と出力: 指定したパスへTSVファイルを作成する。"
            "同じパスに表が既にある場合は、何も変更せずに失敗する。\n"
            f"前提: pathは作業先（既定は`~/.claude/plans`）直下の`{table_inputs.WI_REVIEW_TABLE_NAME_FORMAT}`か`{table_inputs.CI_REVIEW_TABLE_NAME_FORMAT}`で指定する。"
            "WIも計画もCI記録もない差分（WI記録: 記録なし）は、同じ作業先に`diff-<初回の対象HEADの完全OID>.exec-review.tsv`を作り、再レビューにも同じ表を使う。"
            "この表は作業先に残す。"
            "以前のバージョンで作った処理対象WI一覧がある場合は、一覧と同じディレクトリの`<stem>.exec-review.tsv`で指定する。\n"
            "復元・後始末: 誤って作成した表は、そのファイルを削除して取り除く。"
        ),
        "epilog": "実行例:\n\n  atk review-table init --new-wi <開始時のHEADの完全OID> <先頭WIのファイル名>\n  atk review-table init <レビュー指摘管理表の絶対パス>",
    },
    "atk review-table list": {
        "summary": "作業先にあるレビュー指摘管理表のパスを表示する",
        "description": (
            "作業先にあるレビュー指摘管理表のパスを表示する。\n\n"
            "目的: 表を作る前と、続きを書く前に、表のパスを知る。\n"
            "利用場面: ほかの担当が作った表を開くとき。新しい表の置き場所を確かめるとき。\n"
            "対象と出力: 更新の新しい順に、絶対パス・最終更新時刻のTSVを出力する。"
            "該当する表がなければ、新しい表を置くディレクトリの絶対パスを1行で示し、終了0とする。\n"
            "前提: `atk review-table init`が前提に示す作業先だけが対象で、private-notesへ保存した表は出ない。\n"
            "復元・後始末: 読み取り専用のため不要。"
        ),
        "epilog": "実行例:\n\n  atk review-table list\n  atk review-table list <WIのファイル名>",
    },
    "atk review-table add": {
        "summary": "レビュー担当の指摘を追加する",
        "description": (
            "レビュー担当の指摘を追加する。\n\n"
            "目的: レビュー担当の指摘を1件または複数件追加する。"
            "指摘ごとに採否と対応を記録でき、未対応の指摘が残らないようにする。\n"
            "利用場面: レビューで実在の指摘を確定したとき。\n"
            "対象と出力: 全入力を検証した後、指定した表を1回ロックして一括で追記し、1回保存する。"
            "各セルはJSON文字列として保存し、同じロック内で表の全行を読み戻す。"
            "指摘箇所と指摘内容を送信元本文と比較し、既存行も含む全行の一致を確かめる。"
            "成功行には追加した件数・表のパス・表の行数を書き、保存本文は書かない。"
            "不一致では非0で終了し、差異の特定に必要な内容を標準エラーへ書く。\n"
            "前提: WIの表を新しく作る時は--new-wi、続きや評価用の表には絶対パスを指定する。"
            "`--round`と`--track`は全件共通。"
            "`--round`は現在のラウンド（同じtrackの指摘の行と有効な判定の最大のラウンド）以上とする。"
            "単数形は`--location-file`・`--issue-file`を使い、`--level`の省略時は空で保存する。"
            "1件以上をまとめる時は`--items-file`へUTF-8の非空JSON配列を渡す。"
            "各要素は文字列location・issueが必須で、levelを指定するときは要件・仕様・詳細・実装から選ぶ。"
            "次は--round=2で受け付ける例（ラウンド1では区分の行を省ける）。\n"
            '  [{"location":"対象の位置","issue":"指摘本文と、直した後に確かめる手順\\n区分: 新しい変更","level":"仕様"}]\n'
            "単数形の3オプションと配列入力は併用できない。"
            "新しい指摘には、問題と、直した後に確かめる手順を書く。"
            "2回目からは`区分:`も書く。"
            "前回から残存する指摘はaddで重ねず、`atk review-table recheck`で登録する。"
            "区分の意味は`agent-toolkit:exec-review/references/reviewer.md`「指摘の登録と再レビュー」を参照する。"
            "不正な入力は表を変更せず終了する。\n"
            "復元・後始末: 追加した行の応答は`atk review-table respond`で更新する。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk review-table add --new-wi <開始時のHEADの完全OID> <先頭WIのファイル名> --round=1 --track=exec-review --items-file=<指摘のJSON>\n"
            "  atk review-table add <レビュー指摘管理表の絶対パス> --round=1 --track=exec-review --level=詳細 --location-file=<箇所を書いたファイル> --issue-file=<指摘原稿の絶対パス>"
        ),
    },
    "atk review-table respond": {
        "summary": "レビューイーの応答を更新する",
        "description": (
            "レビューイーの応答を更新する。\n\n"
            "目的: `show`が出力した`row-id`で応答対象を一意に指定し、レビューイーの対応内容または対応不要理由を記録する。"
            "レビュー担当と委譲元が、各指摘への対応を確かめてから取り込みへ進めるようにする。\n"
            "利用場面: 指摘への採否を確定し、`show`で確認した短い`row-id`を使って対応内容か対応不要理由を記録するとき。\n"
            "対象と出力: 指定した表をロックして該当する行を更新する。"
            "保存済みの表から読み直した対応内容と対応不要理由のうち更新した方が、送信した本文（引き継いだ`再確認:`の行を含む）と一致するかを確かめる。"
            "有効な判定（`show --format=summary`が数える`atk review-table recheck`の判定）がある行は応答を変更できず、記録済みと同じ本文の場合だけ表を変更せず終了0とし、それ以外は表を変更せず非0で終了する。"
            "有効な判定でない`再確認:`の行は、記録する本文の末尾へ引き継ぐ。"
            "不一致では非0で終了し、差異の特定に必要な内容を標準エラーへ書く。"
            "特定できる行がない場合と複数ある場合は失敗する。\n"
            "前提: 応答対象は`show`が出力した`row-id`で指定する。"
            "従来の`round`、`track`、`location`、`issue`による部分複合キー指定も互換の指定方法として利用できる。"
            "修正前に採否を記録するには`--row-id`と`--decision`を指定し、理由は`--decision-file`へ自由に書く。"
            "採否の記録がなくても応答できる。"
            "記録済みなら採否と応答を一致させる。"
            "採用は`--response-file`、不採用・移管は`--no-response-reason-file`を使い、移管では移管先のWIのファイル名を理由に書く。"
            "判定前に記録済みの採否と応答を訂正するときは、`--decision`と訂正後の応答を同時に指定する。"
            "応答の書き方は問わない。"
            "書く内容は`agent-toolkit:exec-review/references/fix.md`「採否と応答の記録」を参照する。\n"
            "復元・後始末: 判定前の応答は上書きできる。"
            "判定後の修正は次の再レビューで前回のレビューHEADとの差分を確かめる。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk review-table respond <レビュー指摘管理表の絶対パス> --row-id=<N> --decision=移管 --decision-file=<理由の絶対パス>\n"
            "  atk review-table respond <レビュー指摘管理表の絶対パス> --row-id=<N> --response-file=<応答原稿の絶対パス>\n"
            "  判定前の訂正: atk review-table respond <表の絶対パス> --row-id=<N> --decision=採用 --response-file=<応答原稿の絶対パス>\n\n"
            "実値の取得:\n\n"
            "  atk review-table show <レビュー指摘管理表の絶対パス>"
        ),
    },
    "atk review-table show": {
        "summary": "レビュー指摘管理表を表示する",
        "description": (
            "レビュー指摘管理表を表示する。\n\n"
            "目的: レビュー指摘管理表を保存順に表示するか、ラウンド番号と件数を確認する。"
            "`--format`は`tsv`、`jsonl`、`summary`を受理する。\n"
            "利用場面: 指摘と対応の状況を確認し、レビュー返却の未解決件数を表から得るとき。\n"
            "対象と出力: 指定した表を読み取り、標準出力へ書く。"
            "tsvは`row-id`を先頭に付けた8フィールドの表示形式で保存済み7列を表示し、jsonlはrow-idと各列を持つJSON Lines。"
            "保存済みの類似見直しの記録に節がある行は、jsonlでは`similar-review`（記録ファイルの絶対パスと節）を加え、tsvでは同じ所在を標準エラーへ書く。"
            "summaryはcurrent_round（同じtrackの指摘の行と有効な判定の最大のラウンド。"
            "記録がなければ0）とnext_round（その次のラウンド番号）を持つ1件のJSON。"
            "--round指定時はround・track・total_count・unanswered_count・answered_countも返す。"
            "未応答にはresponseとno-response-reasonがともに空の行を数える。"
            "過去ラウンドの応答は含めない。"
            "指定ラウンドと同じtrackの過去ラウンドにも指摘がある場合、previous_findingsの各要素へroundとrow_idsを返す。"
            "history_commandは全ラウンドの指摘と応答を読む公開操作、repetition_guidanceは反復原因の判定先を示す。"
            "過去の件数と同じ完成条件であることだけでは同じ指摘と判定せず、違反規定と発生条件を比較する。"
            "同じtrackの過去ラウンドに指摘がある場合、直前の指摘ラウンドをrecheck_round、その中で有効な`atk review-table recheck`の判定がないレビュー担当の指摘行をrecheck_pending_row_ids・recheck_pending_count、判定別の件数をrecheck_countsで返す。"
            "有効な判定は、recheck_roundより後で指定ラウンド以前に記録したものに限り、対応不十分・未対応は判定と同じラウンドへrecheckがその指摘から登録した行を指すものに限る。"
            "1行に複数の有効な判定があれば、最も新しいラウンドの保存順で最後の判定を使う。"
            "エージェント環境の長い出力は全量を保存し、保存先と行数を返す。"
            "表は変更しない。\n"
            "前提: --trackと--roundで行を限定できる。"
            "summaryで--roundを指定するときは1以上とし、track省略時はexec-review。"
            "--row-id Nで保存順の既存識別子により1行を選び、--field decision、--field responseまたは--field no-response-reasonで対象の本文を取得できる。"
            "改行・日本語・引用符を保持し、保存JSONの加工を要しない。"
            "対象行がない場合、--roundで指定したsummaryの各件数は0、tsvとjsonlは空の出力で終了0となる。\n"
            "復元・後始末: 読み取り専用のため不要。"
        ),
        "epilog": "実行例:\n\n  atk review-table show <レビュー指摘管理表の絶対パス>",
    },
    "atk review-table recheck": {
        "summary": "前回の指摘への応答をレビュー担当が確かめた判定を記録する",
        "description": (
            "前回の指摘への応答をレビュー担当が確かめた判定を記録する。\n\n"
            "目的: 再レビューで、前のラウンドの指摘1件ごとに、レビューイーの修正または対応不要理由を確かめた判定（完了・対応不十分・未対応）を表へ残す。"
            "前回の指摘が直らないまま再レビューを通るのを防ぐ。\n"
            "利用場面: 再レビューを始めたレビュー担当が、直前の指摘ラウンドの各行を確かめたとき。\n"
            "対象と出力: 指定した表をロックし、指定行の応答のある列（対応内容か対応不要理由）の末尾へ`再確認: ラウンド<round> <判定>`の1行を追記して保存し、読み戻して確かめる。"
            "対応不十分・未対応では、`--issue-file`の本文の先頭へ`区分: 前回から残存`と`元の指摘: 行<指定行のrow-id>`の行を加えた指摘行を、指定行と同じtrack・指摘箇所・levelで現在のラウンドへ登録し、判定の行の末尾へ` 行<登録した行のrow-id>`を書く。"
            "現在のラウンドより前の行、担当の記録ではない行、応答済みの行だけを受け付け、それ以外は表を変更せず非0で終了する。\n"
            "前提: `--row-id`は`show`が出力した識別子、`--round`は現在の再レビューのラウンド番号（2以上で、現在のラウンド以上）とする。"
            "現在のラウンドは、同じtrackの指摘の行と有効な判定（summaryが数える判定）の最大のラウンドである。"
            "対応不十分・未対応では`--issue-file`に残る問題と検収方法を書く。"
            "区分と元の行番号はCLIが付ける。"
            "完了では`--issue-file`を省く。"
            "未記録の行は`show --format=summary`のrecheck_pending_row_idsで確かめる。\n"
            "復元・後始末: 誤った判定は、同じ行へ同じラウンドで正しい判定を再実行して直す。"
            "判定の行は追記され、集計は後の行を使う。"
            "そのラウンドで登録した行が未応答なら、対応不十分・未対応では同じ行を書き換え、完了ではレビュー担当の撤回として対応不要理由を書く。"
            "登録した行が応答済みなら、記録し直しは表を変更せず非0で終了する。"
            "前のラウンドの判定は記録し直せない。"
            "別のラウンドの判定と応答の他の行は残る。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk review-table recheck <レビュー指摘管理表の絶対パス> --row-id=<N> --round=<round> --verdict=完了\n"
            "  atk review-table recheck <レビュー指摘管理表の絶対パス> --row-id=<N> --round=<round> --verdict=対応不十分 --issue-file=<未解決の指摘原稿の絶対パス>\n\n"
            "実値の取得:\n\n"
            "  atk review-table show <レビュー指摘管理表の絶対パス>"
        ),
    },
    "atk review-table validate": {
        "summary": "レビュー指摘管理表を検証する",
        "description": (
            "レビュー指摘管理表を検証する。\n\n"
            "目的: レビュー指摘管理表の列数、複合キー、応答の充足を検証する。"
            "応答の漏れや表の破損を残したまま修正や取り込みへ進むのを防ぐ。\n"
            "利用場面: レビューの収束を判定する前に、表の構造と未応答の行を確認するとき。\n"
            "対象と出力: 指定した表を読み取り、違反がある場合はその内容を標準エラーへ書いて非0の終了コードを返す。"
            "ファイルは変更しない。\n"
            "前提: `--allow-unanswered`を指定すると、未応答の行を許容して構造だけを検証する。\n"
            "復元・後始末: 読み取り専用のため不要。"
        ),
        "epilog": "実行例:\n\n  atk review-table validate <レビュー指摘管理表の絶対パス>",
    },
    "atk review-audit": {
        "summary": "自動レビューの未処置対象を取得し判定済みの識別子を記録する",
        "description": (
            "自動レビューの未処置対象を取得し判定済みの識別子を記録する。\n\n"
            "目的: Copilot由来レビューとDependabotアラートの未処置対象を取得し、判定を確定したレビュー本文とアラートの識別子を対象リポジトリごとに記録する。\n"
            "利用場面: 監査前に対象を調べるとき、分類の確定後に識別子を記録するとき。\n"
            "対象と出力: GitHub APIと状態ディレクトリの`review-audit.json`を読み、markだけが記録を更新する。"
            "対象リポジトリの作業ツリーは変更しない。"
            "サブコマンドを指定しない場合は一覧を表示する。\n"
            "前提: リポジトリを`<owner>/<repo>`形式で指定する。\n"
            "復元・後始末: 記録が失われた場合は次回の監査が同じ分類を再導出する。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk review-audit pending --repo=ak110/dotfiles\n"
            "  atk review-audit mark --repo=ak110/dotfiles 123456789"
        ),
    },
    "atk review-audit list": {
        "summary": "判定済みの識別子を列挙する",
        "description": (
            "判定済みの識別子を列挙する。\n\n"
            "目的: 指定したリポジトリについて記録済みの識別子を列挙する。"
            "任意の--revisionへ40桁16進SHAを指定すると、小文字へ正規化した同じ確認SHAで有効なDependabot記録と従来のCopilot記録を返す。"
            "レビュー識別子を昇順で並べ、続けて`dependabot:<番号>`を番号の昇順で並べる。\n"
            "利用場面: 自動コードレビュー監査が、取得したレビュー本文から判定済みのものを除くとき。\n"
            "対象と出力: 状態ディレクトリの`review-audit.json`を読み取り、標準出力へ識別子を1件1行で書く。"
            "エージェント環境の長い出力は生成側が全量を保存して保存先と行数を返す。"
            "記録がない場合は何も書かず終了コード0で終わる。"
            "ファイルは変更しない。\n"
            "前提: `--repo`へ`<owner>/<repo>`形式のリポジトリを指定する。\n"
            "復元・後始末: 読み取り専用のため不要。"
        ),
        "epilog": (
            "実行例:\n\n  atk review-audit list --repo=ak110/dotfiles --revision aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        ),
    },
    "atk review-audit pending": {
        "summary": "未処置のCopilotレビュー・未解決スレッドがあるPRと未判定のDependabotアラートを取得する",
        "description": (
            "未処置のCopilotレビュー・未解決スレッドがあるPRと未判定のDependabotアラートを取得する。\n\n"
            "目的: GitHub APIから未判定のCopilot由来レビューと未解決のCopilot由来レビュースレッドと、openで未判定のDependabotアラートを取得し、監査の起動要否を判定する。\n"
            "利用場面: process-wiの監査担当を起動する前、merge-prで対象PRを判定する前、またはatk wi process-loopの待機中確認。\n"
            "対象と出力: 未処置対象が0件の場合も含め、標準出力へreviews、threads、dependabot、各件数（counts.reviews・counts.threads・counts.dependabot）を持つJSONを1行で出力する。"
            "エージェント環境では量によらず生成元でJSONを保存し、保存先と件数・Dependabotの取得状態を表示する。"
            "監査担当にはその保存先を直接渡せる。"
            "dependabotはstatus（available・disabled・unauthorized）とalertsを持ち、openのアラートが1件以上ある取得成功時は、default_branchとrevisionに対象ブランチ名と固定SHAを返し、各アラートは番号、manifest_path、パッケージ、エコシステム、修正済みのバージョン（ない場合はnull）、判定区分categoryを持つ。"
            "categoryはマニフェストがGitHub APIの`default_branch`で指定されたブランチに実在しなければinaccurate（誤検知）、実在すればmanifest_presentとする。"
            "修正済みのバージョンがなくマニフェストが実在するアラートは、未完了のAWIのfrontmatterの`alert_keys`に`github-dependabot:<番号>`がある間は出さない。"
            "Dependabotアラート機能が無効なリポジトリはstatus=disabled、権限不足の403はstatus=unauthorizedと応答本文のmessageを出力し、いずれも件数0で終了コード0とする。"
            "その他の取得失敗、応答の不正とpagination未終了は非0で終了する。"
            "記録と対象リポジトリは変更しない。\n"
            "前提: `--repo`へ`<owner>/<repo>`形式のリポジトリを指定し、gh認証が有効であること。\n"
            "復元・後始末: 読み取り専用のため不要。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk review-audit pending --repo=ak110/dotfiles\n\n"
            "Dependabotの却下（誤検知・是正済みと判定したアラート）:\n\n"
            "  gh api --method PATCH 'repos/<owner>/<repo>/dependabot/alerts/<番号>' -f state=dismissed -f dismissed_reason=inaccurate -F dismissed_comment=@<コメントのファイル>\n\n"
            "応答のnumberが番号と一致しstateがdismissedであることを確かめてから、`atk review-audit mark --repo=<owner>/<repo> --revision <dependabot.revision> dependabot:<番号>`で記録する。"
            "反映待ちと、修正済みのバージョンがある要修正は、openのまま同じ形でmarkする。"
        ),
    },
    "atk review-audit mark": {
        "summary": "判定済みの識別子を記録する",
        "description": (
            "判定済みの識別子を記録する。\n\n"
            "目的: 分類を確定したレビューとDependabotアラートの識別子を記録し、次回以降の判定対象から除く。\n"
            "利用場面: 自動コードレビュー監査が、是正済みまたは根拠付き対応不要と分類したレビュー本文と、判定したDependabotアラートを記録するとき。\n"
            "対象と出力: 状態ディレクトリの`review-audit.json`を排他更新し、今回指定した識別子だけを重複なく、`atk review-audit list`と同じ順で標準出力へ書く。"
            "任意の--revisionへ確認した40桁16進SHAを指定すると、小文字へ正規化してDependabot判定をその確認SHAに記録する。"
            "同じ確認SHAでpendingから除外し、GitHub APIのdefault_branchが指すブランチの更新後は再判定する。"
            "revisionのない形式も受理するが確認SHAのないDependabot記録はpending除外に使わず、確認SHA付きの記録を壊さない。"
            "Copilotの日時記録は維持する。"
            "Dependabotアラートは`dependabot:<番号>`で記録し、レビューの識別子と区別する。\n"
            "前提: `--repo`へ`<owner>/<repo>`形式のリポジトリを、位置引数へレビューの正の整数の識別子または`dependabot:<番号>`を1件以上指定する。\n"
            "復元・後始末: 記録の削除手段は設けない。"
            "`review-audit.json`を削除すると全記録が失われ、次回の監査が全件を再判定する。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk review-audit mark --repo=ak110/dotfiles --revision aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa 123456789 dependabot:48"
        ),
    },
}
