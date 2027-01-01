_ATTACHMENT_REFERENCE_HELP = (
    "\n添付: 本文に`attachment:<ファイル名>`と書くと、本文や質問のファイルと同じディレクトリにあるそのファイルを、一緒に添付として保存する。"
    "見つからなければ保存しない。"
    "コードブロックとリンクの中は参照として扱わず、バッククォートの中はファイルがある時だけ保存する。"
    "Markdownの画像の書き方では画面に表示されないため、保存しない。"
)

WI_HELP: dict[str, dict[str, str]] = {
    "atk wi": {
        "summary": "作業依頼とユーザーへの確認・報告を操作する",
        "description": (
            "WIを登録、検索、編集する。"
            "AWIは作業依頼、UWIはユーザーへの確認や報告。\n\n"
            "保存先は `atk config get private_notes` が返すGitリポジトリ。\n"
            "対象リポジトリは通常カレントディレクトリのGitリモートで決まる。"
            "指定方法は各サブコマンドの--helpを参照。\n"
            "変更するサブコマンドは結果をコミットする。"
            "wi commitはprivate-notes全体の未コミット変更を対象にする。\n"
            "サブコマンドを省略すると一覧を表示する。"
        ),
        "epilog": "実行例:\n\n  atk wi list\n  atk wi show <WIのファイル名>\n  atk wi edit <WIのファイル名>",
    },
    "atk wi add": {
        "summary": "エントリをinboxへ投入する",
        "description": (
            "エントリをinboxへ投入する。\n\n"
            "目的: AWI（作業）かUWI（ユーザーへの質問・報告）をprivate-notesのinboxへ1件以上保存し、コミット・プッシュする。\n"
            "利用場面: 要求・不具合・確認事項を後の担当へ引き継ぐとき。\n"
            "対象と出力: 保存したファイル名を返す。"
            "--dry-runは保存せずに原稿を検証し、冒頭の抜粋と、判断を先送りしている疑いのある行（情報: の行。"
            "成否には影響しない）を示す。\n"
            "原稿: H1に表題、H2の「## 反映内容と反映先」に内容を書く。"
            "先頭のfrontmatterには、kind（要望だけならfeature、不具合を含むならbug）と、急ぐ・軽微な時だけpriority（high・low）を書く。"
            "複数の原稿の間の依存は、先の原稿のkeyを後の原稿のneedsに並べ、本文では{{key:<キー>}}で参照する。\n"
            "前提: 対象リポジトリは--target-repoか、今いる作業ツリーで決まる。\n"
            "復元・後始末: atk wi rmで削除できる（Git履歴に残る）。"
            f"{_ATTACHMENT_REFERENCE_HELP}"
            "添付を参照する原稿は1件ずつ投入する（--batchでも、取り込む項目が1件の時だけ添付を保存する）。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk wi add --from-wi none --body-file=<原稿の絶対パス> --source=<投入元の作業かスキル。なければagent> --dry-run\n"
            "  atk wi add --from-wi <元のWI名かnone> --body-file=<原稿の絶対パス> --source=<投入元の作業かスキル。なければagent> --target-repo=<対象の作業ツリー>\n"
            "  atk wi add --type=uwi --from-wi <元のWI名かnone> --question-type=report --notice=change --body-file=<原稿> --source=<投入元の作業かスキル。なければagent> --target-repo=<対象の作業ツリー>\n"
            "  atk wi add --type=uwi --from-wi <元のWI名かnone> --question-file=<質問のJSONの絶対パス> --source=<投入元の作業かスキル。なければagent>\n\n"
            "質問のJSONの例:\n\n"
            '  {"question": "<問い>", "choices": [{"label": "<案1>", "description": "<選んだ結果>"}, {"label": "<案2>", "description": "<選んだ結果>"}], "body": "<判断に要る背景・理由・確かめる手順。'
            '省略可>"}'
        ),
    },
    "atk wi verify-merge": {
        "summary": "マージ用WIの完全OIDとCIを確認する",
        "description": (
            "取得済みの先端で必要な検証が通ったか確認する。\n\n"
            "目的: 検証したコミットと取り込むコミットを一致させる。"
            "検証していない内容が取り込まれるのを防ぐ。\n"
            "利用場面: マージ用WIの取り込み直前。\n"
            "対象と出力: 指定した先端の完全OIDのプッシュ・手動CIを確認する。"
            "作業ブランチがCI対象外で実行がなければ、取り込み先のプッシュ時のCIが確認できるか、同等検証の記録があるかで判定する。\n"
            "前提: WIにtarget_repoとmerge_branchを記録し、そのブランチの先端を取得していること。\n"
            "復元・後始末: WIとGitは変更しない。"
            "保留されていないマージ用WIでは、CIの失敗・未確認は取り込みを止めない（取り込みの判断は`agent-toolkit:process-wi/references/integration.md`「マージ用AWIの処理」）。\n\n"
            "作業ブランチがプッシュ時のCIの対象外の場合:\n"
            "同じOIDの手動CIもプッシュ起点のCIと同じに判定する。"
            "CI実行がなく、取り込み先のプッシュでCIが動くと確認できたときは、公開工程でCI成功を確認するよう情報行で示す。\n"
            "取り込み先でCIが動くと確認できないときは、対象OIDで行った同等の検証の記録を`merge_local_verification`へ絶対パスで指定する。\n"
            "記録には`target_repo`、`commit`、実際の`argv`、`exit_code`、出力の絶対パス`output`、独立コンテキストレビュー返却の絶対パス`review`を含める。\n"
            "独立コンテキストレビューは実行した検査の同等性を確かめ、未解決0件の対象OIDの返却へ、行頭の空白を除いた次の行を入れる。\n"
            "  同等検証記録SHA-256: <記録ファイルのSHA-256>\n"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk wi verify-merge <WIのファイル名> --head <40桁のSHA>\n\n"
            "実値の取得:\n\n"
            "  atk wi list --state=all --summary-only\n\n"
            "先端のOIDは取り込むブランチを取得してから `git rev-parse <取り込むブランチ>` で確認する。"
        ),
    },
    "atk wi wait": {
        "summary": "UWIへの回答または処理可能な新着AWIを待つ",
        "description": (
            "UWIへの回答または処理可能な新着AWIを待つ。\n\n"
            "目的: 指定したUWIへの回答、または開始時集合にない対象リポジトリの処理可能なAWIを検知する。\n"
            "利用場面: 回答や新着を起床の契機にするとき。"
            "起床後はatk wi list --helpの候補取得例で全候補を取り直す。\n"
            "対象と出力: 両条件を指定した場合はいずれかの成立で終了する。"
            "検知時はtypeとfilenameを含むJSONを標準出力へ書いて0で終了する。"
            "時間切れは3、private-notesの取得が失敗していて回答や新着の有無を確かめられない時は5、入力エラー（回答を求めない報告を--uwiに指定した場合を含む）は2、内部失敗は1。\n"
            "前提: Gitで管理したprivate-notesを使う。"
            "--new-sinceには開始時集合のJSONを指定する。\n"
            "復元・後始末: 待機自体は項目を編集しない。"
            "別ホストの変更は待機中の同期で取り込む。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk wi wait --uwi <WIのファイル名> --timeout 90\n\n"
            "実値の取得:\n\n"
            "  atk wi list --state=all --summary-only"
        ),
    },
    "atk wi list": {
        "summary": "エントリを1件1行で一覧表示する",
        "description": (
            "エントリを1件1行で一覧表示する。\n\n"
            "目的: 対象リポジトリと状態で絞ったWIの、ファイル名・状態・要約・所有者を示す。\n"
            "利用場面: 未処理の項目や処理中の担当を調べるとき。"
            "件数を数えるとき。"
            "着手する候補を選ぶとき。\n"
            "対象と出力: エージェント環境では1行1件のJSON Lines、端末ではテキストで返す。"
            "所有者のowner_status（JSONではowner.status）は、alive（この場所で動いている）・other_host（別の場所が持つ）・unknown（確かめられない）・ended（終わった）で表す。\n"
            "前提: 省略時は今いるリポジトリの未完了（active）だけを、同期してから読む。"
            "--closed-since・--closed-untilを付けると手元の記録だけを読む。\n"
            "復元・後始末: 所有者の終了を確かめた処理中の項目は、照会の時にinboxへ戻る（--skip-pullでは変えない）。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk wi list\n"
            "  atk wi list --summary-only --target-repo=<対象の作業ツリー>\n"
            "  atk wi list --state=processable --merge-branch=yes --jsonl --target-repo=<対象の作業ツリー>\n"
            "  atk wi list --state=processing --target-repo=<対象の作業ツリー> --skip-pull\n"
            "  atk wi list --state=all --target-repo=all --created-since=2026-12-14 --summary-only\n"
            "  atk wi list --state=adopted --count --closed-since=2026-12-14T00:00:00+09:00 --closed-until=2026-12-15T00:00:00+09:00\n"
            "  atk wi list --state=processable --selection-candidates --jsonl --target-repo=<対象の作業ツリー> --target-branch=auto --pull"
        ),
    },
    "atk wi show": {
        "summary": "WIの本文や要約を表示する",
        "description": (
            "指定したWIの本文を表示する。"
            "通常は機械用の項目などを省き、ownerを1行で示す。全項目を読むには--full、全件を読むには--allを指定する。\n\n"
            "出力はtarget_repoごとにまとめ、各項目を `### <ファイル名> [<状態>]` で始める。\n"
            "UWIは回答状況も表示する。"
            "--summary-onlyは本文の代わりにAWIの表題またはUWIの質問の先頭行を、--metaは本文を除いてfrontmatterの項目だけを表示する。\n"
            "添付がある項目は見出しの末尾に` attachments=<件数>`を付け、本文の後に`#### 添付一覧（showが付けた本文外の情報）`と`添付: <名前> (<絶対パス>)`の行を件数だけ表示する。\n"
            "経緯がある場合は末尾に件数を表示する。"
            "全項目と経緯を両方読むときは、--fullと--historyを別々に実行する。\n"
            "`atk wi add --batch`には--fullか--allを指定し、--historyを付けずに取得した出力を渡す。"
            "添付一覧と経緯の件数は取り込まない。\n"
            "添付は自動で移らない。"
            "経緯は移送先で別に保存して元と照合するまで、移送元のWIを削除しない。\n"
            "--section H2を指定すると該当節だけを表示する（繰り返し指定可。"
            "スレッド形式のUWIで`回答`を指定するとユーザーの投稿を時刻付きで並べる）。\n"
            "名前を指定する場合は、年月・状態ディレクトリを付けず、ファイル名を渡す。"
            "--target-repoで対象を絞れる。\n\n"
            "エージェント環境では、異なるファイル名を2件以上指定するか--allで本文を表示すると、短い出力も保存する。\n"
            "単発取得や--summary-onlyは通常の長さの判定に従う。"
            "リビジョンの照会・照合では自動保存しない。\n"
            "全文を保存した場合は回答・ユーザーコメント欄の開始行も表示する。"
            "表示しきれない場合は全件の索引を別ファイルに保存する。\n"
            "このコマンドは項目を変更しない。\n\n"
            "外部更新後の取得:\n"
            "1. ユーザーからキュー項目の外部更新（回答、投入、コメント、編集、状態遷移など）を知らされたら強制同期して取得する。\n"
            "  atk wi show <ファイル名> --pull\n"
            "   項目を特定するための一覧も`atk wi list --pull`で取得する。\n"
            "   同期しても項目がないか更新前のままなら、送信側の保存が終わっていない可能性がある。\n"
            "   次の確認時点を`agent-toolkit:delegate/references/wait.md`「他の主体の作業を待つ場合」で決める。\n"
            "   その時点で、特定済みなら`atk wi show <ファイル名> --pull`を、未特定なら同じ抽出条件の`atk wi list --pull`をやり直す。\n"
            "   同期の成功と更新内容の到達は分けて扱う。\n"
            "   通常の軽い参照、投入前の回答済みUWIとの整合確認、同期済みの候補の定期的な参照は、強制同期の対象から外す。\n"
            "   private-notesへの直接のGit操作は`agent-toolkit:manage-wi/SKILL.md`「対象リポジトリとprivate-notesの区別」に従う。\n"
            "2. 投入済みのWIへ着手する前にも、`agent-toolkit:draft-wi/SKILL.md`「保存前の確認」に従い、回答済みUWIとの整合を確かめる。\n"
            "3. 投入済みの項目は、目的、変更内容、原因分析、固有の補足条件から完成状態を導き、旧形式の節も読んで対象を確定する。\n"
            "   任意の節や引用位置の記録を省いた本文も、書かれた内容から着手できる。\n"
            "4. キューの原文の変化への追加の対策（原文のスナップショット、ハッシュや差分の比較、変化時の処理の遮断やUWI化）は設けず、既存の取得機能を使う。\n"
            "   検収のために取得時の本文を一時的に保存することは、この対策と別に扱い、使ってよい。\n"
        ),
        "epilog": (
            "実行例:\n\n  atk wi show <WIのファイル名> --skip-pull\n\n実値の取得:\n\n  atk wi list --state=all --summary-only"
        ),
    },
    "atk wi grep": {
        "summary": "本文を正規表現か固定文字列で検索して該当行または一致した項目を列挙する",
        "description": (
            "本文を正規表現か固定文字列で検索して該当行または一致した項目を列挙する。\n\n"
            "目的: 対象範囲のキュー項目の本文全体をPythonの正規表現か固定文字列で検索し、該当行、または一致した項目の件数・ファイル名・要約を列挙する。\n"
            "利用場面: 同じ主題の既存項目を探すとき。"
            "特定の識別子を含む項目を洗い出すとき。"
            "ユーザーの過去の発話を集めるとき（`--user-text`）。"
            "キュー全体から候補を探すときは`--summary-only`で候補と表題を先に得て、本文は`atk wi show`で読む。\n"
            "対象と出力: private-notesを読み取り、標準出力へ書く。"
            "出力形式を指定しない場合は該当行ごとの`<ファイル名>:<行番号>:<該当行>`の形式である。"
            "`--state`も`--all`も指定せず該当行が表示上限を超える場合は、一致したWI数と行数を返す。"
            "同じ対象の該当行を全件取得するには、出力が示す`--state`（通常は`--state=active`）を明示する。"
            "`-c`・`--count`は一致した項目ごとに`<ファイル名>:<一致行数>`を書き、値は項目ごとの一致行数で`atk wi list --count`の総件数（整数1つ）とは異なる。"
            "`-l`・`--files-with-matches`は一致した項目のファイル名だけを書く。"
            "`--summary-only`は一致した項目ごとに`atk wi list --summary-only`と同じ`filename`・`summary`（採用・不採用なら`outcome`も）へ一致行数の`match_count`と状態の`state`を加えた1件1行のJSON Linesを書く。"
            "`--summary-only`で複数の語を渡すと、各項目へ当たった語の一覧`patterns`を加えて該当の少ない語の項目から並べ、標準エラーへ`語ごとの該当WI数: `で始まる行（0件の語も含む）を書く。"
            "3つの形式は併用できない。"
            "`--user-text`は、該当行の代わりに、一致した発話ごとの出所（ファイル名・状態・種類、分かる時は投稿の日時とID）、答えた問い、全文を書く。"
            "エージェント環境の長い出力は生成側が全量を保存して保存先と行数を返す。"
            "`--summary-only`では保存時に未終了の件数と表示上限に収まるファイル名・状態・表題も示す（複数の語では当たった語を添え、該当の少ない語では終了済みも示し、省いた件数を語ごとに書く）。"
            "該当が0件のときも終了コード0で、標準エラーへ`該当0件: `で始まる行を書く。"
            "ファイルは変更しない。\n"
            "前提: PATTERNは、省略時と`-E`ではPythonのreモジュールが解釈できる正規表現として、`-F`・`--fixed-strings`では固定文字列として解釈する。"
            "-Eと-Fは併用できない。"
            "識別子、パス、本文の一部などの語を探すときは`-F`を付け、記号を正規表現として使うときだけ`-F`を付けない。"
            "--closed-since・--closed-untilで採否の期間を指定すると、`atk wi list`と同じく、状態の省略時は採用・不採用を対象とし、既定では同期せず手元の記録だけを読む。\n"
            "復元・後始末: 読み取り専用のため不要。\n"
            "複数パターン: -e PATTERN・--regexp PATTERNを反復指定すると、各Python正規表現を独立に評価し、いずれかに一致する行を1回だけ出力・計上する。"
            "-Fと-iは全パターンへ適用する。"
            "位置引数PATTERNと-eは併用できないため、複数語はすべて-eで渡す。"
            "空パターンは各行に一致する。"
            "パターン未指定・-eの値欠落・不正な正規表現は終了コード2となる。"
        ),
        "epilog": (
            "現在の重複確認にはactiveを、過去の存在確認にはallを指定し、`--summary-only`で得た候補の本文を`atk wi show`で比べて一致を確かめる。\n\n"
            "実行例:\n\n"
            '  atk wi grep --summary-only -F "worktree-stash" --state=active\n'
            '  atk wi grep --summary-only -F "worktree-stash" --state=all\n'
            '  atk wi grep --summary-only -F -e "worktree-stash" -e "stash-pop" --state=all\n'
            '  atk wi grep -F "text[1] 文字" --state=all\n'
            '  atk wi grep "worktree-stash|stash-pop" --state=active\n'
            '  atk wi grep --user-text -F "確認ダイアログ" --state=all --target-repo=all\n'
            '  atk wi grep -F -e "worktree-stash" -e "stash-pop" --state=active'
        ),
    },
    "atk wi start-processing": {
        "summary": "AWIまたはUWIをprocessingへ移して処理中にする",
        "description": (
            "AWIまたはUWIをprocessingへ移して処理中にする。\n\n"
            "目的: inboxのAWIまたはUWIをprocessingへ移し、処理中であることをキュー上へ表す。"
            "ほかのprocess-loopやセッションが同じ項目を重ねて処理しないようにする。"
            "エージェントが項目を自分の担当にする唯一の手段で、調査・本文の修正・マージ用への更新・代表へまとめる間もこれで担当になる。\n"
            "利用場面: 選定した対象の処理を開始するとき。"
            "UWIの回答が是正または元項目での作業を求め、その回答を反映する作業を始めるとき。"
            "担当交代の後任や再開したセッションが、処理中の項目の所有を引き継ぐとき。"
            "複数件を1回の実行で指定する。\n"
            "対象と出力: private-notesのinboxからprocessingへファイルを移動し、frontmatterの`owner`へ着手したホスト・所有者の種類（delegate・process_loop・conversation・user）・セッション・対話のセッションのプロセスを書いてコミット・プッシュする。"
            "所有者のホストで所有者が終わったと確かめた項目を、`atk wi list`・`atk status --pull`・process-loop・agents_serverの照会が経緯を添付`history.md`に残してinboxへ戻す（委譲先はagents_serverの登録から消えたとき［保持期限の失効で解放された委譲先のうち、起動元が交代で停止したオーケストレーターを経由して稼働中のスーパーバイザーへ届くものは継続］、対話のセッションは着手時に記録したプロセスの終了を確かめた時）。"
            "プロセスの記録がなく生死の分からないセッションだけは、本文と添付の最終コミットから24時間で同様に戻す。"
            "プロセスの記録がないセッションを除き、長く処理中の項目と判定できない項目は`atk status`の要対応に出る。"
            "着手は保存済みの待ち（冷却期限・根拠・再確認の回数）を変えない。"
            "processingの項目への実行は、所有を持つセッション（着手したセッションか、委譲元が着手のidを控えているセッション）か所有のセッションIDと同じセッションからだけ受け付け、所有を呼出元へ置き換える。"
            "エージェント環境でprocessingの項目を採否・差し戻しできるのは、所有を持つセッションに限る。"
            "エージェント環境ではholdの項目（ユーザーの保留）へ着手できず、`--user-instruction`はユーザーが会話で明示に指示したときだけ付ける。"
            "`--all`は非エージェント環境でholdの項目も候補にする。\n"
            "前提: ファイル名で指定する対象がinboxにあるか、所有を持つprocessingにあること。\n"
            "復元・後始末: `atk wi return-to-inbox`でinboxへ戻す。"
        ),
        "epilog": (
            "実行例:\n\n  atk wi start-processing <WIのファイル名>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only"
        ),
    },
    "atk wi hold": {
        "summary": "ユーザーの指示で項目を保留する",
        "description": (
            "ユーザーの指示で項目を保留する。\n\n"
            "目的: 項目をholdへ移し、ユーザーが解くまで自動処理の対象から外す。"
            "保留はユーザーが置き、ユーザーが解く。\n"
            "利用場面: ユーザーが画面か端末で項目を止めるとき。"
            "エージェント環境では、ユーザーが会話で明示に「保留して」と指示したときだけ`--user-instruction`を付けて実行する。"
            "エージェントは、待つためにも、自分の担当にするためにも保留を使わず、自分の担当にして作業するときは`atk wi start-processing`、先行WIの終了やユーザーの回答を待つときは`atk wi set-dependencies`の依存（回答は事前承認型UWI）、決まった時刻まで待つときは冷却期限（既知の時刻は`--cooldown-until`と`--cooldown-reason`、PyPIかnpmの新しいバージョンは`--wait-release`、ほかの時刻の分からない外部の出来事は`--recheck`）を使う。"
            "手段ごとの効果は`agent-toolkit:manage-wi/references/wi-fields.md`にある。\n"
            "対象と出力: private-notesの該当ディレクトリからholdへファイルを移動してコミット・プッシュする。"
            "終了からの移動では最後の採否の記録（採否・処理日時・対応コミット・メモ）を除き、担当がその前に書いた記録は残す。\n"
            "前提: 対象がinboxまたはprocessingにあること。"
            "adoptedまたはrejectedから移す場合は`--state`を指定する。"
            "エージェント環境（`AI_AGENT`・`CODEX_CI`・`CLAUDECODE`・`CURSOR_AGENT`のいずれかを設定した環境）では`--user-instruction`がなければ移さずに失敗し、代わりの操作を示す。\n"
            "復元・後始末: `atk wi unhold`でinboxへ戻す。"
            "holdは自動処理からの除外だけを意味し、編集、回答、採用、不採用、削除はinboxと同じ条件で行える。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk wi hold <WIのファイル名>\n"
            "  atk wi hold <WIのファイル名> --user-instruction  # ユーザーが会話で保留を指示したときだけ\n\n"
            "実値の取得:\n\n"
            "  atk wi list --state=all --summary-only"
        ),
    },
    "atk wi unhold": {
        "summary": "holdの項目をinboxへ戻す",
        "description": (
            "holdの項目をinboxへ戻す。\n\n"
            "目的: holdの項目をinboxへ戻し、自動処理の対象へ復帰させる。"
            "見直しを終えた項目が保留のまま放置されないようにする。\n"
            "利用場面: ユーザーが保留を解くとき。"
            "エージェント環境では、ユーザーが会話で明示に解除を指示したときだけ`--user-instruction`を付けて実行する（指定がなければ失敗する）。"
            "エージェントはユーザーの保留を解かない。\n"
            "対象と出力: private-notesのholdからinboxへファイルを移動してコミット・プッシュする。\n"
            "前提: 対象がholdにあること。"
            "保留元がprocessingであった場合もinboxへ戻る。\n"
            "復元・後始末: 再び保留する場合は`atk wi hold`を使う。"
        ),
        "epilog": "実行例:\n\n  atk wi unhold <WIのファイル名>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi return-to-inbox": {
        "summary": "processingまたは終了した項目をinboxへ戻す",
        "description": (
            "processingまたは終了した項目をinboxへ戻す。\n\n"
            "目的: processing・adopted・rejectedの項目をinboxへ戻し、未処理の状態へ復帰させる。"
            "処理をやり直す項目を、終了扱いのまま失わずに再び処理へ回す。\n"
            "利用場面: 処理を中断するとき。"
            "決まった時刻まで再処理を避けるとき。"
            "誤って終了した項目を再処理へ戻すとき（修正するなら戻した後に`atk wi start-processing`で着手する）。\n"
            "対象と出力: private-notesの該当ディレクトリからinboxへファイルを移動し、終了からの移動では最後の採否の記録（採否・処理日時・対応コミット・メモ）を除いてコミット・プッシュする。"
            "担当がその前に書いた記録は残す。"
            "冷却期限は次のどれかで付け、期限が来れば通常の候補に戻る。"
            "既知の時刻（利用枠の回復時刻、公開の予定日など）は`--cooldown-until <時差付き時刻>`と根拠の`--cooldown-reason`で付ける（根拠なしは非0で終了する）。"
            "PyPIかnpmの新しいバージョンの公開は`--wait-release <パッケージ>@<確かめ終えたバージョン>`で付け、process-loopが1日1回バージョンを読み、公開から1日以上たった新しいバージョンがある時だけ候補へ戻して本文に残す（期限は点検が延ばし、見送りの回数に数えない）。"
            "ほかの時刻の分からない外部の出来事は`--recheck`で付け、ツールが期限を24時間後に、`cooldown_recheck`を待ち直した回数にする。"
            "`--wait-release`と`--recheck`は、本文に`## 再確認の手順`がなければ非0で終了する。"
            "どれも省くと保存済みの待ちを変えずに戻し、空文字列の`--cooldown-until ''`で期限・根拠・再確認の回数を外す。"
            "processingのAWIへの既知の期限はeditとreturn-to-inboxを合わせて2回まで。"
            "3回目は保存せずに拒否する。"
            "作業で解ける条件は期限で待たせず、担当を割り当てるか`atk wi set-dependencies`で依存を付ける。"
            "処理中のAWIを戻す時は、戻す理由と次にすることを`--next-step`で残す（frontmatterの`next_step`に入る）。"
            "次の一手・待ち・観測の記録のどれもなければ、戻した上で知らせ、割り当てるまで候補の一覧で警告する。"
            "手段ごとの効果は`agent-toolkit:manage-wi/references/wi-fields.md`にある。\n"
            "前提: 対象がprocessingにあること。"
            "adoptedまたはrejectedから戻す場合は対応する`--state`を指定する。\n"
            "復元・後始末: 処理を再開する場合は`atk wi start-processing`を使う。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk wi return-to-inbox <WIのファイル名> --cooldown-until=2026-12-10T09:00+09:00 --cooldown-reason='利用枠の回復時刻が12-10 09:00と画面に出ている'\n"
            "  atk wi return-to-inbox <WIのファイル名> --next-step='案Aは表示が遅く不採用。"
            "次は案Bを試す'\n"
            "  atk wi return-to-inbox <WIのファイル名> --recheck\n"
            "  atk wi return-to-inbox <WIのファイル名> --wait-release=pypi:dill@0.4.1 --wait-release=npm:katex@0.16.22\n\n"
            "実値の取得:\n\n"
            "  atk wi list --state=all --summary-only"
        ),
    },
    "atk wi adopt": {
        "summary": "採用として終了し対応結果を記録する",
        "description": (
            "採用として終了し対応結果を記録する。\n\n"
            "目的: 対応済みの項目をadoptedへ移して終了し、採否の結果と対応コミットの短縮OID・件名を記録する。"
            "ユーザーと後続の担当が、どの変更で要求に応えたかを後から確かめられるようにする。\n"
            "利用場面: 要求への対応を完了し、対象リポジトリへ反映したとき。"
            "引用符・改行・バッククォートを含むメモは`--note-file`でシェルのエスケープを介さず渡す。\n"
            "対象と出力: private-notesのinbox・processing・holdのいずれかからadoptedへファイルを移動する。"
            "同名の項目が複数の状態にある場合はprocessing、inbox、holdの順に優先する。"
            "`--note`または`--note-file`の内容と、`--commit`で指定したコミットの短縮OID・件名を本文末尾の`## 処理結果`節へ追記してコミット・プッシュする。"
            "スレッド形式のUWIでは、`--reply`か`--reply-file`の一言をユーザーへの最後の投稿として残してから閉じる。"
            "終了した各項目の保存先を絶対パスで標準出力へ書く。\n"
            "前提: 対象がinbox、processing、holdのいずれかにあること。"
            "`--note-file`はUTF-8ファイルの絶対パスで指定する。"
            "`--commit`で指定するリビジョンと対象リポジトリはローカル作業ツリーで解決できること。\n"
            "復元・後始末: 終了した項目はキューの一覧に現れない。"
            "取り消す場合は`atk wi return-to-inbox --state=adopted`で再処理へ戻す。"
            "連続操作の中間では`--skip-push`でプッシュを省略し、最後の操作では指定しない。"
        ),
        "epilog": (
            "実行例:\n\n"
            '  atk wi adopt <WIのファイル名> --note="計画で対応済み"\n'
            "  atk wi adopt <WIのファイル名> --commit=abc1234\n\n"
            "実値の取得:\n\n"
            "  atk wi list --state=all --summary-only"
        ),
    },
    "atk wi reject": {
        "summary": "不採用として終了し理由を記録する",
        "description": (
            "不採用として終了し理由を記録する。\n\n"
            "目的: 対応しないと確定した項目をrejectedへ移して終了し、理由を記録する。"
            "ユーザーと後続の担当が、対応しなかった理由を後から確かめられるようにする。\n"
            "利用場面: 要求を採用しないと判断したとき。"
            "引用符・改行・バッククォートを含むメモは`--note-file`でシェルのエスケープを介さず渡す。\n"
            "対象と出力: private-notesのinbox・processing・holdのいずれかからrejectedへファイルを移動する。"
            "同名の項目が複数の状態にある場合はprocessing、inbox、holdの順に優先する。"
            "`--note`または`--note-file`の内容を本文末尾の`## 処理結果`節へ追記してコミット・プッシュする。"
            "スレッド形式のUWIでは、`--reply`か`--reply-file`の一言をユーザーへの最後の投稿として残してから閉じる。"
            "終了した各項目の保存先を絶対パスで標準出力へ書く。\n"
            "前提: 対象がinbox、processing、holdのいずれかにあること。"
            "`--note-file`はUTF-8ファイルの絶対パスで指定する。"
            "`--if-inbox`を指定した場合は、プルの後も全対象がinboxにあるときだけ終了する。\n"
            "復元・後始末: 終了した項目はキューの一覧に現れない。"
            "取り消す場合は`atk wi return-to-inbox --state=rejected`で再処理へ戻す。"
            "連続操作の中間では`--skip-push`でプッシュを省略し、最後の操作では指定しない。"
        ),
        "epilog": (
            "実行例:\n\n"
            '  atk wi reject <WIのファイル名> --note="現行実装で解消済み"\n\n'
            "実値の取得:\n\n"
            "  atk wi list --state=all --summary-only"
        ),
    },
    "atk wi rm": {
        "summary": "指定項目またはフィルターに一致する項目を削除する",
        "description": (
            "指定項目またはフィルターに一致する項目を削除する。\n\n"
            "目的: 指定した項目、または対象リポジトリでフィルターに一致する項目をまとめて削除する。\n"
            "利用場面: 自身の誤りで投入した項目を整理するとき。"
            "統合先で要求を満たし参照されていない元項目か、検収済みの移管元を除去するとき。"
            "引用符・改行・バッククォートを含むメモは`--note-file`でシェルのエスケープを介さず渡す。\n"
            "対象と出力: private-notesから対象ファイルを削除してコミット・プッシュする。"
            "人間環境では全状態、エージェント環境ではinboxとholdに加えて、所有を持つセッション（着手したセッションか委譲元が着手のidを控えているセッション）のprocessingの項目を対象にできる（中止や組み替えで、自分が担当になった項目の片付け。"
            "`--all`はinboxとholdだけ）。"
            "`--all`では`wi list`と同じ`--type`、`--status`、`--answered`および`--source`で候補を限定し、確認を求める場合だけ削除の前に一覧表示する。\n"
            "前提: 個別削除ではFILENAMEを1件以上、一括削除では`--all`と`--target-repo`を指定する。"
            "`--note-file`はUTF-8ファイルの絶対パスで指定する。"
            "人間環境でprocessingの項目を削除するには`--force`を指定する。"
            "指定がなければ削除を拒否する。"
            "エージェント環境では所有を持つprocessingの項目を`--force`なしで削除でき、所有を持たない項目は拒否する。\n"
            "復元・後始末: 削除した内容はprivate-notesのGit履歴に残るため、必要な場合はそのコミットから復元する。"
        ),
        "epilog": "実行例:\n\n  atk wi rm <WIのファイル名>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi edit": {
        "summary": "エントリの本文とメタデータを編集する",
        "description": (
            "エントリの本文とメタデータを編集する。\n\n"
            "目的: 保存済みの項目の本文を置き換えるか追記し、コミット・プッシュする。\n"
            "利用場面: 要求へ情報を足す、誤りを直す、詳細化を保存する、冷却期限や優先度を変えるとき。\n"
            "対象と出力: 未完了（inbox・processing・hold）の項目だけを変え、状態は変えない。"
            "原稿の先頭のfrontmatterに書いたメタデータ（priorityなど）だけを変え、書かないものは保つ。"
            "エージェントが置き換える時は、「## ユーザーコメント」の節を変えずに残す。人が置き換える時は、この節も原稿の内容になる。"
            "エージェントがAWIを置き換える時は、投入か前回の置き換えの後に届いた追記が原稿に無ければ、保存せずにその追記を示す。\n"
            "追記: AWIでは、足す要件を「## 追記: <主題>」、試行の経緯を「## 経緯: <主題>」で始める（経緯は添付に移る）。"
            "UWIのやりとりには追記できない（ユーザーへの返事は`atk wi reply`で投稿する）。\n"
            "前提: 非対話の編集ではFILENAMEと、--body-fileか待ちの指定（--cooldown-until・--recheck・--wait-release）を渡す（どちらも省くと$EDITORで開く）。\n"
            "復元・後始末: 編集前の内容はprivate-notesのGit履歴に残る。"
            f"{_ATTACHMENT_REFERENCE_HELP}"
            "そのWIに保存済みの添付も参照できる。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk wi edit <WIのファイル名> --body-file=<原稿の絶対パス> --dry-run\n"
            "  atk wi edit <WIのファイル名> --body-file=<原稿の絶対パス>\n"
            "  atk wi edit <WIのファイル名> --append --body-file=<追記の絶対パス>\n"
            "  atk wi edit <WIのファイル名> --detail --body-file=<詳細化した原稿の絶対パス>"
        ),
    },
    "atk wi check-after-release": {
        "summary": "公開後にしか確かめられない完成条件を、期日付きの別のAWIに分ける",
        "description": (
            "公開後にしか確かめられない完成条件を、期日付きの別のAWIに分ける。\n\n"
            "目的: 実装を終えたAWIを取り込みの時に採用し、残る確認だけを期日に、選定と計画をやり直さずに行えるようにする。\n"
            "利用場面: 今できる確認を終え、公開後の確認だけが残る時に、採用か`atk lane submit`の前に実行する。\n"
            "対象と出力: 確かめる条件と手段、元のAWIのユーザー発言の引用を写したAWIをinboxに作り、元のAWIに分けた先を記録して、1つのコミットでプッシュする。"
            "元のAWIを採用すると、処理結果に未確認の条件が残ることと分けた先が入る。"
            "`--recheck`で元のAWIの観測の結果を待つ後続は、依存を付けた順序によらず、分けたAWIが終わるまで待つ。"
            "分けたAWIは、元のAWIの対応コミットがブランチ（`--branch`、既定は元のAWIのブランチ）へ公開され、期日も過ぎるまで候補に出ない。\n"
            "前提: 元のAWIがinbox・processing・holdにあること。"
            "前に分けたAWIが終わっていなければ、分け直しは拒否する。\n"
            "復元・後始末: 確かめる内容は`atk wi edit`で直す。"
            "元のAWIの`priority: high`は引き継がないので、確認そのものが急ぐ時だけ同じコマンドで付ける。"
            '不合格を同じAWIで直す時は、本文を直す内容へ変え、frontmatterに`observes: ""`と書いて保存する。'
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk wi check-after-release <WIのファイル名> --body-file=<確かめる条件と手段のファイル> --at=2027-01-06T09:00:00+09:00\n"
            "  atk wi check-after-release <WIのファイル名> --body-file=<確かめる条件と手段のファイル> --at=2027-01-06T09:00:00+09:00 --branch=master"
        ),
    },
    "atk wi set-dependencies": {
        "summary": "AWIの明示依存だけを更新する",
        "description": (
            "AWIの明示依存だけを更新する。\n\n"
            "目的: 既存AWIの明示依存だけを更新する。\n"
            "利用場面: 先に終了すべき項目が判明したとき。"
            "依存を追加・削除・解除するとき。\n"
            "対象と出力: private-notesの対象ファイルのfrontmatterへ依存先のファイル名を記録してコミット・プッシュする。\n"
            "前提: 対象がinbox、processingまたはholdにあること。"
            "依存の更新は保存状態を変えない。"
            "既存依存を保ったまま更新する場合は`--add`・`--remove`を使う（`--depends-on`は一覧全体を置換し、無指定で省略すると依存をすべて解除する）。\n"
            "復元・後始末: 変更前の依存はprivate-notesのGit履歴に残る。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk wi set-dependencies <WIのファイル名> --add=<WIのファイル名>\n"
            "  atk wi set-dependencies <WIのファイル名> --remove=<WIのファイル名>\n"
            "  atk wi set-dependencies <WIのファイル名> --depends-on=<WIのファイル名>\n\n"
            "実値の取得:\n\n"
            "  atk wi list --state=all --summary-only"
        ),
    },
    "atk wi answer": {
        "summary": "UWIへ回答する",
        "description": (
            "UWIへ回答する。\n\n"
            "目的: UWIへ回答を記録し、回答待ちの依存を解除できる状態にする。"
            "ユーザーの判断を待っていた作業が回答を受けて再開できるようにする。\n"
            "利用場面: ユーザーが確認事項へ回答するとき。"
            "エージェントの返事や聞き直しへ続けて書くとき。"
            "閉じたUWIへ返信するとき。\n"
            "対象と出力: スレッド形式のUWIでは、ユーザーの投稿として末尾へ積んでコミット・プッシュする（閉じたUWIへの投稿は常に新しい返信として積み、inboxへ戻す）。"
            "旧形式のUWIでは回答節へ本文を書き込み、閉じた後は返信できない。"
            "引数を省略すると、未回答のUWIを1件ずつ表示して$EDITORで開く。\n"
            "前提: 回答はユーザーだけが書き込む。"
            "エージェント環境から起動した場合は書き込みを拒否する。\n"
            "復元・後始末: 記録した回答はprivate-notesのGit履歴に残る。"
            "開いている（inbox・processing・hold）UWIで最新の投稿が自分の回答か返信の間は、atk serveの画面の回答欄で編集・取り消しできる。"
            "自分で作った質問は、エージェントの投稿がまだない間だけatk serveの「編集」で直せる。"
        ),
        "epilog": (
            "実行例:\n\n"
            '  atk wi answer <WIのファイル名> "承認済みの計画で進める"\n\n'
            "実値の取得:\n\n"
            "  atk wi list --state=all --summary-only"
        ),
    },
    "atk wi reply": {
        "summary": "UWIのスレッドへ返事か聞き直しを投稿する",
        "description": (
            "UWIのスレッドへ返事か聞き直しを投稿する。\n\n"
            "目的: ユーザーの回答・異論・追加の質問に、同じUWIの中で答えて会話を続ける。\n"
            "利用場面: ユーザーの判断・回答を待つとき（質問や異論に答えた上で判断を待つときと、回答を受けて改めて選んでもらうとき）は`--question-file`の選択肢付きの聞き直し。"
            "待たずに伝える説明・経過だけのときは`--body-file`の返事。"
            "ユーザーの投稿は質問だけでも回答として扱うため、返事だけでは依存するAWIが止まらない。"
            "話がついて閉じるときは`atk wi adopt`・`atk wi reject`の`--reply`で最後の一言を残す。\n"
            "対象と出力: private-notesの対象UWIのスレッドの末尾へエージェントの投稿を足してコミット・プッシュする。"
            "聞き直しはUWIを回答待ちへ戻して、依存するAWIを再び止める。"
            "聞き直しより前のユーザーの回答は新しい問いへの承認に使われない。"
            "返事は回答待ちを変えない。"
            "旧形式のUWIへの返事は`## 経過`へ足し、聞き直しは拒否する。\n"
            "前提: 対象がinbox、processing、holdのいずれかにあること。"
            "本文は見出しを使わない会話の文章で書く。\n"
            "復元・後始末: 投稿はprivate-notesのGit履歴に残る。"
            f"{_ATTACHMENT_REFERENCE_HELP}"
            "そのUWIに保存済みの添付も参照できる。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk wi reply <UWIのファイル名> --post=<最後のユーザーの投稿のID> --body-file=<返事の絶対パス>\n"
            "  atk wi reply <UWIのファイル名> --post=<最後のユーザーの投稿のID> --question-file=<聞き直しのJSONの絶対パス>\n\n"
            "IDは`atk wi show <UWIのファイル名>`が本文の後に示す。"
            "ユーザーの投稿がまだなければ--postは要らない。\n\n"
            "実値の取得:\n\n"
            "  atk wi list --type=uwi --summary-only"
        ),
    },
    "atk wi commit": {
        "summary": "外部編集後の未コミット変更を確定してプッシュする",
        "description": (
            "外部編集後の未コミット変更を確定してプッシュする。\n\n"
            "目的: 外部のエディターなどで直接編集したprivate-notesの未コミット変更を確定し、プッシュする。\n"
            "利用場面: `atk`以外の手段でキューのファイルや保存済みのレビューの記録を編集した後。"
            "プッシュ待ちのローカルコミットを送信するとき。\n"
            "対象と出力: private-notesの作業ツリーの変更をコミットしてプッシュする。"
            "差分がない場合も滞留しているコミットをプッシュする。"
            "`atk`が管理しない場所にある未追跡のファイル（`__pycache__`など）はコミットしない。\n"
            "前提: private-notesで`git rebase`などが途中でないこと。"
            "途中なら何も変えずに拒否する。\n"
            "復元・後始末: コミットの後の取り消しはprivate-notesのGit履歴から行う。"
        ),
        "epilog": "実行例:\n\n  atk wi commit",
    },
    "atk wi pull": {
        "summary": "private-notesを明示的に同期する",
        "description": (
            "private-notesを明示的に同期する。\n\n"
            "目的: private-notesをupstreamと明示的に同期する。\n"
            "利用場面: キュー本文を表示せず、後続操作の前に最新状態だけを取得するとき。\n"
            "対象と出力: upstreamの変更を取り込み、未送信のコミットと重なればWIごとに合成して、既存のlegacy予約移行を適用する。"
            "成功時は同期対象の絶対パスを1行だけ表示する。"
            "キュー項目の本文は表示しない。\n"
            "前提: private-notesが有効なGitリポジトリで、upstreamを取得できること。\n"
            "復元・後始末: 取得した履歴は通常のGit履歴として残る。"
            "合成できない重なりでは、片方のバージョンをそのWIの添付に残し、次の操作を示す。"
        ),
        "epilog": "実行例:\n\n  atk wi pull",
    },
    "atk wi reconcile-remote": {
        "summary": "別ホストが所有する処理中の項目を、所有者のホストの照合で確かめさせる",
        "description": (
            "別の場所が所有する処理中の項目を、所有者のホストの照合で確かめさせる。\n\n"
            "目的: 所有者の生死は所有者の場所（ホスト名・OSユーザー・OSの種類の組）だけが判定するため、その場所で`atk`を動かす主体が居ない間も、終わった担当の項目をinboxへ戻して選定の候補にする。\n"
            "利用場面: オーケストレーターが`atk wi list`か`atk status`で、所有者の判定が`other_host`の処理中を見つけたとき。\n"
            "対象と出力: このホストで`other_host`と判定した処理中の項目を所有者の場所ごとにまとめ、設定`remote_hosts`の全ての接続先へ稼働を照会し、相手が名乗ったホスト名・OSユーザー・OSの種類が所有者の場所と一致する接続先（応答しない接続先は`remote_hosts`の値で当てる）へSSHで接続し、そのホストで`atk wi list --count`を実行させる（Windowsは非昇格で実行する）。"
            "そのホストの照合が所有者の終了を確かめた項目を、経緯を添付`history.md`に残してinboxへ戻す。"
            "このホストからは他のホストの所有を書き換えない。"
            "照合したホストを成功行に書く。"
            "対象がなければ終了コード0、対応する接続先がないか照合を実行できないホストがあれば、その項目を戻さずに理由を示して終了コード1で終わる。"
            "稼働の照会に応答しない接続先で照合を実行できた時も、所有者の場所かを確かめられないため、その旨を示して終了コード1で終わる。"
            "この時は接続先が項目を戻していることがあるので、`atk wi list`で確かめる。\n"
            "前提: `remote_hosts`に所有者のホストへの接続先があり、そのホストに`atk`が導入されていること。\n"
            "復元・後始末: 不要。"
            "戻った項目は通常のキュー操作で扱う。"
        ),
        "epilog": "実行例:\n\n  atk wi reconcile-remote",
    },
    "atk wi check-alerts": {
        "summary": "CI失敗を確認し、登録に応じてGitHubのIssue・PRも取り込む",
        "description": (
            "CI失敗を1回確認して新規AWIを投入する。\n\n"
            "目的: 常駐監視と共有するCI収集・重複除外・本文生成・保存を1回実行する。"
            "CIの失敗を見落とさず、重複なくAWIとして処理へ回す。\n"
            "利用場面: process-loopの定期の仕事や、エージェントがprocess-wiの実行途中などにCI失敗を確認するとき。\n"
            "対象と出力: --configured-reposではprocess-loopの対象をまとめて確認し、対象ごとに結果を示す。"
            "一部でも失敗したら終了コードは非0。"
            "単体は--target-repoのローカル作業ツリー、未指定時は現在の作業ツリーを対象とする。"
            "GitHubのワークフローとイベント別の直近完了run、GitLabの最新パイプラインと有効なPipeline Scheduleを確認し、GitLabでは、元と宛先がどちらも保護ブランチのMR（openのものと、直近7日以内にマージしたもの）の最新パイプラインで失敗したallow_failureのジョブも確認し（同じMRの同じジョブは、AWIを終えた後も含めて1回だけ登録する）、未投入の失敗をsource=alert-monitor・alert_keys付きのAWIへ保存する。"
            "GitHubでは、Issue・PRの取り込みを有効にした登録（`atk config repos`の`github_issues`）に限り、続けてIssue・PRも取り込む。"
            "--configured-reposでは最後に、同じホストの`atk serve`が保存した推定費用の結果（`serve/session-costs.json`）から単価表に無いモデルを集め、単価の追加を求める1件のAWIにまとめてdotfiles宛てに保存する（alert_keysは`model-price:<モデル名>`をカンマで区切る。"
            "着手前の同じ用件のAWIがあれば、そこへ足す）。"
            "dotfilesの登録が`edit=allow`でないとき、保存結果が無いか現行の単価表で算出したものでないときは保存せず、成功行に理由を書く。"
            "CIの確認と、取り込みを有効にした登録の取り込みは、呼び出しごとに毎回行う。"
            "ただし共有の公開担当（`atk config repos`の`publisher`）が別の場所のリポジトリは、どちらの指定でもCIの確認と取り込みを行わず、成功行に担当を書く。"
            "--configured-reposの単価表に無いモデルの監視と公開投稿の照合は、公開担当の記録の最初の場所（記録がなければこの場所）だけが行う。"
            "成功行へ投入件数を書き、0件を含め終了コード0で終わる。"
            "CIの全体・一部の取得失敗は理由と投入件数を分けて示し、Issue・PRの取り込みの失敗は取り込みの成功行を出さずに理由を示し、どちらも終了コード1で終わる。"
            "対象・引数の不正は終了コード2、保存失敗は非0で終わる。\n"
            "前提: private-notes、対象のorigin、追跡先またはorigin/HEADとforgeの認証が有効であること。\n"
            "復元・後始末: 実行後に終了する。"
            "保存したAWIは通常のキュー操作で扱う。"
            "process-loop・process-wi・Dependabot監査は起動せず、呼び出す時機は各環境が選ぶ。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk wi check-alerts\n"
            "  atk wi check-alerts --configured-repos\n"
            "  atk wi check-alerts --target-repo <リポジトリの絶対パス> --forge github"
        ),
    },
}
