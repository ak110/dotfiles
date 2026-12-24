# ruff: noqa: E501

from agent_toolkit._common import skill_modes
from agent_toolkit._review import table_inputs
from agent_toolkit._review.review_table_format import (
    DISPOSITION_VALUES,
    NO_RESPONSE_REASON_LABELS,
    RESPONSE_LABELS,
)


def _labels(labels: tuple[str, ...]) -> str:
    return "・".join(f"`{label}`" for label in labels)


REVIEWED_HEAD_RULE = (
    "実行レビューの後の差が、統合先の取り込み（自動のmergeか、統合先の変更への追随だけの競合の解消）か、"
    "commitメッセージだけの訂正（treeが同じ）か、レビュー担当が`再レビュー: 不要`とした指摘の直しだけなら、レビューを取り直さず、検証した現在HEADを渡す。"
)

WORKFLOW_HELP: dict[str, dict[str, str]] = {
    "atk lane handoff": {
        "summary": "レーンを一時ブランチで公開担当へ渡す。",
        "description": (
            "レーンの成果を公開担当へ渡す。\n\n目的: 統合先を変えずに1本の一時ブランチで全件を渡す。"
            "\n利用場面: 公開を担当しない場所で実行レビューが収束したとき。"
            "\n対象と出力: originへpushしてCIの完了を最長30分待ち、成功したら結果とmerge_branchを記録して全件を1回のcommitでinboxへ戻す。"
            "ブランチ名、完全OIDと各WI名をJSONで返す。"
            "\n前提: 未完分の変更をレビュー前に外し、未完のWIは--unfinishedで指定する。未完分は結果と枝を付けずに戻す。"
            "調査だけのWIと不採用のWIは、先にatk wi adoptかatk wi rejectで終える（渡すWIに数えない）。"
            "\n復元・後始末: 途中で切れたら同じ引数で再実行する（pushを繰り返さず続きを待つ）。成功後は担当が作業を終え、委譲元がatk lane deleteで回収する。"
        ),
        "epilog": "実行例:\n\n  atk lane handoff --record <登録> --reviewed-head <完全OID> --result <結果のファイル>",
    },
    "atk lane queue": {
        "summary": "渡された変更を、入れる順に並べて返す",
        "description": (
            "渡された変更を、入れる順に並べて返す。\n\n目的: 列の担当が、次に入れる変更を決める。"
            "\n利用場面: マージキューを使う設定のリポジトリで、候補を作る前と、入れるのを断られた後。"
            "\n対象と出力: 統合先の先端（base）と、入れられる変更（entries。取り消し、high、古い順）、"
            "担当へ戻す変更（unfit）、割り当て中・保留・待ちのある変更（waiting）をJSONで返す。"
            "entriesのlandedは、統合先に入ったがWIの採用が残る変更を示し、landで終える。"
            "\n前提: originから取得できる。何も変えない。"
            "\n取り消しの渡し方: 公開済みの変更を取り消すcommitを専用のAWIで渡す時は、"
            "atk lane handoffの--resultのファイルに`取り消すcommit: <完全OID>`を行頭から1行で書く。"
            "列の先頭に並び、revertがtrueになる。レビュー済みの先端（`先端: <完全OID>`の行）はhandoffが書く。"
        ),
        "epilog": "実行例:\n\n  atk lane queue --target-branch develop",
    },
    "atk lane land": {
        "summary": "検証に合格した候補だけを、統合先へ入れてWIを採用にする",
        "description": (
            "検証に合格した候補だけを、統合先へ入れてWIを採用にする。"
            "\n\n目的: 確かめていない変更が統合先へ入ることを防ぐ。"
            "\n利用場面: 作業ツリーのHEADに、最新の統合先へ列の枝をmergeした候補がある時。"
            "\n対象と出力: 枝とWIの状態、mergeが自動の結果と同じか、含まれるWIを確かめ、"
            "[tool.agent-toolkit.merge-queue]の検証コマンドを候補に対して実行する。"
            "合格すればoriginの統合先へpushし、入れたWIを採用にする。結果をJSONで返す。"
            "\n前提: 公開担当の場所で、未commitの変更がない作業ツリーから実行する。条件を外す指定はない。"
            "\n復元・後始末: 途中で止まったら同じ引数で再実行する。pushまで済んでいれば、採用だけを続ける。"
        ),
        "epilog": "実行例:\n\n  atk lane land --target-branch develop --base <base> --branch <枝1> --branch <枝2>",
    },
    "atk lane unqueue": {
        "summary": "入れられない変更を列から外し、理由を付けて担当へ戻す",
        "description": (
            "入れられない変更を列から外し、理由を付けて担当へ戻す。"
            "\n\n目的: 壊れた変更だけを外し、残りを進める。"
            "\n利用場面: 競合した枝、1本で検証に落ちた枝、列のunfitの枝。"
            "\n対象と出力: 枝のWI全件からmerge_branchを外し、枝の名前と理由を本文に書いて優先度をhighにする。"
            "戻した回数（returns）をJSONで返す。"
            "\n前提: 公開担当の場所で実行する。枝は消さないので、次のレーンが続きから直せる。"
        ),
        "epilog": "実行例:\n\n  atk lane unqueue --target-branch develop --branch <枝> --reason-file <理由のファイル>",
    },
    "atk lane integrate": {
        "summary": "レビュー済みレーンを統合し最終化する",
        "epilog": (
            "実行例:\n"
            "\n"
            "  atk lane integrate --record <所有登録の絶対パス> --check-only\n"
            "  atk lane integrate --record <所有登録の絶対パス> --reviewed-head <レビュー済みHEAD>\n"
            "  atk lane integrate --record <所有登録の絶対パス> --reviewed-head <レビュー済みHEAD> --reject '<WI1>=<理由>' --continue <WI2>\n"
        ),
        "description": (
            "レビュー済みレーンを統合し最終化する。\n"
            "\n"
            "目的: レーンの変更を統合先へ取り込み、WIの採否・割当の記録の更新まで行う（止まっても再開できる）。"
            "\n"
            "利用場面: レーンのレビューと検証が終わったとき。--check-onlyは、レビューを頼む前と統合の直前に使う。"
            "公開担当の制限で統合できない場合はatk lane handoffで渡す。"
            "\n"
            "対象と出力: 割当のWIごとの扱いを、commitのWI:の行とWIの状態から決める。--check-onlyで一覧を見て、違うWIだけをオプションで指定する。"
            "工程・HEAD・実行記録をJSONで返す。\n"
            "前提: レーンの作業ツリーに未commitの変更と未追跡ファイルがなく、レビューしたHEADが今のHEADと一致する。"
            "\n"
            "復元・後始末: 統合先が先に進んだ時と競合を解消した後は、現在のHEADと--restart-reviewで再開する。"
            "Git統合の後に止まった時は、--restart-reviewを外して同じ入力で再開する。"
            "競合ではmerge commitを作ってから再開する。"
        ),
    },
    "atk run-script": {
        "summary": "登録済みの補助スクリプトを実行する",
        "description": (
            "登録済みの補助スクリプトを実行し、その終了コードを返す。\n"
            "登録名はSCRIPTの説明を参照。引数は--の後に置く。各スクリプトの引数は `atk run-script SCRIPT -- --help` で確認する。\n"
            "\n"
            "エージェント環境での出力保存は `atk --help` を参照。\n"
            "session-review-evidenceの--user-eventsは短い出力も保存し、発話の位置と冒頭を表示する。\n"
            "--grepと--tool-callsは、長い出力を保存したときだけ一致一覧を表示する（--summary-onlyと--fixed-stringを除く）。\n"
            "一覧に載らない発話や一致は保存先から読む。"
        ),
        "epilog": "実行例:\n\n  atk run-script wi-processing-list-create -- --help",
    },
    "atk run-skill": {
        "summary": "定期実行から任意のスキルを自律モードで1回実行する",
        "description": "定期実行から任意のスキルを自律モードで1回実行する。\n\n目的: cron、systemd timer、Windowsのタスクスケジューラーなど端末を持たない定期実行から、指定した対象リポジトリで指定したスキルを自律モードの最上位セッションとして1回実行する。\n利用場面: ログの点検など、ユーザーが定期的に任せたいスキルをcronの1行から起動するとき。\n対象と出力: `orchestrate_model`の候補列から可用な候補を選び（Claudeは利用可能なオーケストレーター接続への切替を先に試し、代替がない場合の利用上限の待機はengine別設定に従う）、Claudeは`claude -p`、Codexは`codex exec`で対象リポジトリの作業ツリーのrootから起動する。--work-dirで実行cwdを指定した場合は--target-repoに報告先repo URLも受理する。review-session batch（--args batch agent-toolkit:review-session）はアカウント共通排他・非活動対象の固定・対象別準備・報告同期後の範囲確定を済ませ、対象0件ではモデルを起動しない。報告先は対象最多のrepo、全対象不明なら実行pluginの配布元とする。セッションは結果を報告用UWIへ保存し、判断が要る対応は事前承認型UWIへ回す。これらのUWIは`source`が`run-skill`、`scope`がスキル名とモードの組（通常起動はスキル名）となり、回答すると同じ対象リポジトリと同じスキルの次回の実行が取り込む。実行ごとに`atk config get state_dir`が示す状態ディレクトリの`run-skill/`へログを1件作成し、採用した候補、Claudeのセッション識別子、セッションの標準出力と標準エラーおよび終了状態を保存する。標準エラーが端末の場合はログ作成直後に絶対パス、取得直後に子の識別子、実行中にassistantの発言とtool呼出の要約を標準エラーへ表示し、同じログに保存する。標準出力だけのリダイレクトでも表示し、端末のない起動では追加表示しない。思考と生JSON全体は端末に表示しない。セッションが正常終了したら標準出力へログの絶対パスを含む成功行を1行書く。\n再開: `atk run-skill --resume <RUN_ID>`で、ログの「実行識別子」を指定する。元のセッション・実行ID・報告先・batchの準備範囲・残時間を引き継ぎ、同じログへ追記する。再開時はスキル・対象・cwd・引数・timeoutを変更しない。完了済み実行は再起動しない。\n終了コード: 0は正常終了。1は同じ対象リポジトリと同じスキル・モードの実行が進行中のため起動しなかった場合、振り返りの起動を保留した場合、セッションを起動できなかった場合。124は`--timeout`を超えたためセッションと子孫を終了させた場合。それ以外の値はセッションの異常終了の終了コード（シグナルによる終了は128＋シグナル番号）と、全候補の可用性判定の失敗で最後の候補が返した終了コード。2は引数と、`orchestrate_model`の設定の書式の誤り。\n前提: 定期実行の環境変数`PATH`に`atk`・`claude`・`codex`の実行ファイルの場所を含めること。\n復元・後始末: 未完了の実行入力とログは保持する。完了済みの再開記録とログは、最終更新から30日経過後の実行開始時に回収する。ロックは実行の終了時に解放する。",
        "epilog": "実行例:\n\n  atk run-skill --target-repo <リポジトリの絶対パス> my-skill\n  atk run-skill --args '対象: web' --timeout 7200 "
        + skill_modes.PROCESS_WI
        + "\n\ncronへ登録する例（標準出力を破棄し、標準エラーをcronのメール通知へ渡す）:\n\n  PATH=<atkが見つかるPATH>\n  0 3 */3 * * atk run-skill --target-repo <リポジトリの絶対パス> my-skill >/dev/null",
    },
    "atk wi add": {
        "summary": "エントリをinboxへ投入する",
        "description": (
            "エントリをinboxへ投入する。\n"
            "\n"
            "目的: AWI（作業）かUWI（ユーザーへの質問・報告）をprivate-notesのinboxへ1件以上保存し、commit・pushする。"
            "\n"
            "利用場面: 要求・不具合・確認事項を後の担当へ引き継ぐとき。\n"
            "対象と出力: 保存したファイル名を返す。--dry-runは保存せずに原稿を検証し、冒頭の抜粋と、判断を先送りしている疑いのある行（情報: の行。"
            "成否には影響しない）を示す。\n"
            "原稿: H1に表題、H2の「## 反映内容と反映先」に内容を書く。"
            "先頭のfrontmatterには、kind（要望だけならfeature、不具合を含むならbug）と、急ぐ・軽微な時だけpriority（high・low）を書く。"
            "複数の原稿の間の依存は、先の原稿のkeyを後の原稿のneedsに並べ、本文では{{key:<キー>}}で参照する。"
            "\n"
            "前提: 対象リポジトリは--target-repoか、今いる作業ツリーで決まる。"
            "\n"
            "復元・後始末: atk wi rmで削除できる（Git履歴に残る）。"
        ),
        "epilog": (
            "実行例:\n"
            "\n"
            "  atk wi add --body-file=<原稿の絶対パス> --source=<スキル名> --dry-run\n"
            "  atk wi add --body-file=<原稿の絶対パス> --source=<スキル名> --target-repo=<対象の作業ツリー>\n"
            "  atk wi add --type=uwi --question-file=<質問のJSONの絶対パス> --source=<スキル名>\n"
            "  atk wi add --type=uwi --question-type=post-approval --body-file=<「# 報告: 」で始まる原稿の絶対パス> --source=<スキル名>\n"
            "\n"
            "質問のJSONの例:\n"
            "\n"
            '  {"question": "<問い>", "choices": [{"label": "<案1>", "description": "<選んだ結果>"}, {"label": "<案2>", "description": "<選んだ結果>"}], "reason": "[出所: なし] <尋ねる理由>", "verification": "不要（<理由>）", "body": "<背景。'
            '省略可>"}'
        ),
    },
    "atk wi verify-merge": {
        "summary": "マージ用WIの完全OIDとCIを確認する",
        "description": (
            "取得済みの先端で必要な検証が通ったか確認する。\n\n"
            "目的: 検証したコミットと取り込むコミットを一致させる。検証していない内容が統合されるのを防ぐ。\n"
            "利用場面: マージ用WIの取り込み直前。\n"
            "対象と出力: 指定した先端の完全OIDのpush・手動CIを確認する。作業ブランチがCI対象外で実行がなければ、取り込み先のpush CIが確認できるか、同等検証の記録があるかで判定する。\n"
            "前提: WIにtarget_repoとmerge_branchを記録し、そのブランチの先端を取得していること。\n"
            "復元・後始末: WIとGitは変更しない。保留されていないマージ用WIでは、CIの失敗・未確認は取り込みを止めない（取り込みの判断は`agent-toolkit:process-wi/references/integration.md`「マージ用AWIの処理」）。"
        ),
        "epilog": "実行例:\n\n  atk wi verify-merge <WIのファイル名> --head <40桁のSHA>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only\n\n先端のOIDは取り込むブランチを取得してから `git rev-parse <取り込むブランチ>` で確認する。",
    },
    "atk wi wait": {
        "summary": "UWIへの回答または処理可能な新着AWIを待つ",
        "description": "UWIへの回答または処理可能な新着AWIを待つ。\n\n目的: 指定したUWIへの回答、または開始時集合にない対象リポジトリの処理可能なAWIを検知する。\n利用場面: 回答や新着を起床の契機にするとき。起床後はatk wi list --helpの候補取得例で全候補を取り直す。\n対象と出力: 両条件を指定した場合はいずれかの成立で終了する。検知時はtypeとfilenameを含むJSONを標準出力へ書いて0で終了する。時間切れは3、private-notesの取得が失敗していて回答や新着の有無を確かめられない時は5、入力エラー（回答を求めない報告を--uwiに指定した場合を含む）は2、内部失敗は1。\n前提: Gitで管理したprivate-notesを使う。--new-sinceには開始時集合のJSONを指定する。\n復元・後始末: 待機自体は項目を編集しない。別ホストの変更は待機中の同期で取り込む。",
        "epilog": "実行例:\n\n  atk wi wait --uwi <WIのファイル名> --timeout 90\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi list": {
        "summary": "エントリを1件1行で一覧表示する",
        "description": (
            "エントリを1件1行で一覧表示する。\n"
            "\n"
            "目的: 対象リポジトリと状態で絞ったWIの、ファイル名・状態・要約・所有者を示す。"
            "\n"
            "利用場面: 未処理の項目や処理中の担当を調べるとき。件数を数えるとき。"
            "着手する候補を選ぶとき。\n"
            "対象と出力: エージェント環境では1行1件のJSON Lines、端末ではテキストで返す。"
            "所有者のowner_status（JSONではowner.status）は、alive（この場所で動いている）・other_host（別の場所が持つ）・unknown（確かめられない）・ended（終わった）で表す。"
            "\n"
            "前提: 省略時は今いるリポジトリの未完了（active）だけを、同期してから読む。"
            "--closed-since・--closed-untilを付けると手元の記録だけを読む。"
            "\n"
            "復元・後始末: 所有者の終了を確かめた処理中の項目は、照会の時にinboxへ戻る（--skip-pullでは変えない）。"
        ),
        "epilog": (
            "実行例:\n"
            "\n"
            "  atk wi list\n"
            "  atk wi list --state=processing --target-repo=<対象の作業ツリー> --skip-pull\n"
            "  atk wi list --state=all --target-repo=all --created-since=2026-12-14 --summary-only\n"
            "  atk wi list --state=adopted --count --closed-since=2026-12-14T00:00:00+09:00 --closed-until=2026-12-15T00:00:00+09:00\n"
            "  atk wi list --state=processable --selection-candidates --jsonl --target-repo=<対象の作業ツリー> --target-branch=auto --pull"
        ),
    },
    "atk wi show": {
        "summary": "WIの本文や要約を表示する",
        "description": (
            "指定したWIの本文を表示する。全件を表示するには--allを指定する。\n"
            "\n"
            "出力はtarget_repoごとにまとめ、各項目を `### <ファイル名> [<状態>]` で始める。\n"
            "UWIは回答状況も表示する。--summary-onlyは本文の代わりにAWIの表題またはUWIの質問の先頭行を表示する。\n"
            "添付がある項目は見出しの末尾に` attachments=<件数>`を付け、本文の後に"
            "`#### 添付一覧（showが付けた本文外の情報）`と`添付: <名前> (<private-notesのルートからの相対パス>)`の行を件数だけ表示する。\n"
            "経緯がある場合は末尾に件数を表示する。経緯も読むには--historyを指定する。\n"
            "`atk wi add --batch`には--historyを付けずに渡す。添付一覧と経緯の件数は取り込まない。\n"
            "添付は自動で移らない。経緯は移送先で別に保存して元と照合するまで、移送元のWIを削除しない。\n"
            "--section H2を指定すると該当節だけを表示する（繰り返し指定可。スレッド形式のUWIで`回答`を指定するとユーザーの投稿を時刻付きで並べる）。\n"
            "名前を指定する場合は、年月・状態ディレクトリを付けず、ファイル名を渡す。--target-repoで対象を絞れる。\n"
            "\n"
            "エージェント環境では、異なるファイル名を2件以上指定するか--allで本文を表示すると、短い出力も保存する。\n"
            "単発取得や--summary-onlyは通常の長さの判定に従う。リビジョンの照会・照合では自動保存しない。\n"
            "全文を保存した場合は回答・ユーザーコメント欄の開始行も表示する。表示しきれない場合は全件の索引を別ファイルに保存する。\n"
            "このコマンドは項目を変更しない。"
        ),
        "epilog": "実行例:\n\n  atk wi show <WIのファイル名> --skip-pull\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi grep": {
        "summary": "本文を正規表現か固定文字列で検索して該当行または一致した項目を列挙する",
        "description": "本文を正規表現か固定文字列で検索して該当行または一致した項目を列挙する。\n\n目的: 対象範囲のキュー項目の本文全体をPythonの正規表現か固定文字列で検索し、該当行、または一致した項目の件数・ファイル名・要約を列挙する。\n利用場面: 同じ主題の既存項目を探すとき。特定の識別子を含む項目を洗い出すとき。キュー全体から候補を探すときは`--summary-only`で候補と表題を先に得て、本文は`atk wi show`で読む。\n対象と出力: private-notesを読み取り、標準出力へ書く。出力形式を指定しない場合は該当行ごとの`<ファイル名>:<行番号>:<該当行>`の形式である。状態を省略し該当行が表示上限を超える場合は、一致したWI数と行数を返す。同じ対象の該当行を全件取得するには`--state=active`を明示する。`-c`・`--count`は一致した項目ごとに`<ファイル名>:<一致行数>`を書き、値は項目ごとの一致行数で`atk wi list --count`の総件数（整数1つ）とは異なる。`-l`・`--files-with-matches`は一致した項目のファイル名だけを書く。`--summary-only`は一致した項目ごとに`atk wi list --summary-only`と同じ`filename`・`summary`（採用・不採用なら`outcome`も）へ一致行数の`match_count`と状態の`state`を加えた1件1行のJSON Linesを書く。3つの形式は併用できない。エージェント環境の長い出力は生成側が全量を保存して保存先と行数を返す。`--summary-only`では保存時に未終了の件数と表示上限に収まるファイル名・状態・表題も示す。該当が0件のときは標準エラーへ`該当0件: `で始まる行を書き、終了コード1を返す。ファイルは変更しない。\n前提: PATTERNは、省略時と`-E`ではPythonのreモジュールが解釈できる正規表現として、`-F`・`--fixed-strings`では固定文字列として解釈する。-Eと-Fは併用できない。識別子、パス、本文の一部などの語を探すときは`-F`を付け、記号を正規表現として使うときだけ`-F`を付けない。--closed-since・--closed-untilで採否の期間を指定すると、`atk wi list`と同じく、状態の省略時は採用・不採用を対象とし、既定では同期せず手元の記録だけを読む。\n復元・後始末: 読み取り専用のため不要。",
        "epilog": '現在の重複確認にはactiveを、過去の存在確認にはallを指定し、`--summary-only`で得た候補の本文を`atk wi show`で比べて一致を確かめる。\n\n実行例:\n\n  atk wi grep --summary-only -F "worktree-stash" --state=active\n  atk wi grep --summary-only -F "worktree-stash" --state=all\n  atk wi grep -F "text[1] 文字" --state=all\n  atk wi grep "worktree-stash|stash-pop" --state=active',
    },
    "atk wi start-processing": {
        "summary": "AWIまたはUWIをprocessingへ移して処理中にする",
        "description": "AWIまたはUWIをprocessingへ移して処理中にする。\n\n目的: inboxのAWIまたはUWIをprocessingへ移し、処理中であることをキュー上へ表す。他の巡回やセッションが同じ項目を重ねて処理しないようにする。エージェントが項目を自分の担当にする（押さえる）唯一の手段で、調査・本文の修正・マージ用への更新・代表へまとめる間もこれで担当になる。\n利用場面: 選定した対象の処理を開始するとき。UWIの回答が是正または元項目での作業を求め、その回答を反映する作業を始めるとき。担当交代の後任や再開したセッションが、処理中の項目の所有を引き継ぐとき。複数件を1回の実行で指定する。\n対象と出力: private-notesのinboxからprocessingへファイルを移動し、frontmatterの`owner`へ着手したホスト・所有者の種類（delegate・process_loop・conversation・user）・セッション・対話のセッションのプロセスを書いてcommit・pushする。所有者のホストで所有者が終わったと確かめた項目を、`atk wi list`・`atk status --pull`・巡回・agents_serverの照会が経緯を添付`history.md`に残してinboxへ戻す（委譲先はagents_serverの登録から消えたとき［保持期限の失効で解放された委譲先のうち、起動元が交代で停止したオーケストレーターを経由して稼働中のスーパーバイザーへ届くものは継続］、対話のセッションは着手時に記録したプロセスの終了を確かめた時）。プロセスの記録がなく生死の分からないセッションだけは、本文と添付の最終commitから24時間で同様に戻す。プロセスの記録がないセッションを除き、長く処理中の項目と判定できない項目は`atk status`の要対応に出る。着手は保存済みの待ち（冷却期限・根拠・再確認の回数）を変えない。processingの項目への実行は、所有を持つセッション（着手したセッションか、委譲元が着手のidを控えているセッション）か所有のセッションIDと同じセッションからだけ受け付け、所有を呼出元へ置き換える。エージェント環境でprocessingの項目を採否・差し戻しできるのは、所有を持つセッションに限る。エージェント環境ではholdの項目（ユーザーの保留）へ着手できず、`--user-instruction`はユーザーが会話で明示に指示したときだけ付ける。`--all`は非エージェント環境でholdの項目も候補にする。\n前提: ファイル名で指定する対象がinboxにあるか、所有を持つprocessingにあること。\n復元・後始末: `atk wi return-to-inbox`でinboxへ戻す。",
        "epilog": "実行例:\n\n  atk wi start-processing <WIのファイル名>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi hold": {
        "summary": "ユーザーの指示で項目を保留する",
        "description": "ユーザーの指示で項目を保留する。\n\n目的: 項目をholdへ移し、ユーザーが解くまで自動処理の対象から外す。保留はユーザーが置き、ユーザーが解く。\n利用場面: ユーザーが画面か端末で項目を止めるとき。エージェント環境では、ユーザーが会話で明示に「保留して」と指示したときだけ`--user-instruction`を付けて実行する。エージェントは、待つためにも、自分の担当にする（押さえる）ためにも保留を使わず、自分の担当にして作業するときは`atk wi start-processing`、先行WIの終了やユーザーの回答を待つときは`atk wi set-dependencies`の依存（回答は事前承認型UWI）、決まった時刻まで待つときは冷却期限（既知の時刻は`--cooldown-until`と`--cooldown-reason`、時刻の分からない外部の出来事は`--recheck`）を使う。手段ごとの効果は`agent-toolkit:manage-wi/references/wi-fields.md`にある。\n対象と出力: private-notesの該当ディレクトリからholdへファイルを移動してcommit・pushする。終了からの移動では最後の採否の記録（採否・処理日時・対応commit・メモ）を除き、担当がその前に書いた記録は残す。\n前提: 対象がinboxまたはprocessingにあること。adoptedまたはrejectedから移す場合は`--state`を指定する。エージェント環境（`AI_AGENT`・`CODEX_CI`・`CLAUDECODE`・`CURSOR_AGENT`のいずれかを設定した環境）では`--user-instruction`がなければ移さずに失敗し、代わりの操作を示す。\n復元・後始末: `atk wi unhold`でinboxへ戻す。holdは自動処理からの除外だけを意味し、編集、回答、採用、不採用、削除はinboxと同じ条件で行える。",
        "epilog": "実行例:\n\n  atk wi hold <WIのファイル名>\n  atk wi hold <WIのファイル名> --user-instruction  # ユーザーが会話で保留を指示したときだけ\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi unhold": {
        "summary": "holdの項目をinboxへ戻す",
        "description": "holdの項目をinboxへ戻す。\n\n目的: holdの項目をinboxへ戻し、自動処理の対象へ復帰させる。見直しを終えた項目が保留のまま放置されないようにする。\n利用場面: ユーザーが保留を解くとき。エージェント環境では、ユーザーが会話で明示に解除を指示したときだけ`--user-instruction`を付けて実行する（指定がなければ失敗する）。エージェントはユーザーの保留を解かない。\n対象と出力: private-notesのholdからinboxへファイルを移動してcommit・pushする。\n前提: 対象がholdにあること。保留元がprocessingであった場合もinboxへ戻る。\n復元・後始末: 再び保留する場合は`atk wi hold`を使う。",
        "epilog": "実行例:\n\n  atk wi unhold <WIのファイル名>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi return-to-inbox": {
        "summary": "processingまたは終了した項目をinboxへ戻す",
        "description": "processingまたは終了した項目をinboxへ戻す。\n\n目的: processing・adopted・rejectedの項目をinboxへ戻し、未処理の状態へ復帰させる。処理をやり直す項目を、終了扱いのまま失わずに再び処理へ回す。\n利用場面: 処理を中断するとき。決まった時刻まで再処理を避けるとき。誤って終了した項目を再処理へ戻すとき（修正するなら戻した後に`atk wi start-processing`で着手する）。\n対象と出力: private-notesの該当ディレクトリからinboxへファイルを移動し、終了からの移動では最後の採否の記録（採否・処理日時・対応commit・メモ）を除いてcommit・pushする。担当がその前に書いた記録は残す。冷却期限は次のどちらかで付け、期限が来れば通常の候補に戻る。既知の時刻（利用枠の回復時刻、公開の予定日など）は`--cooldown-until <時差付き時刻>`と根拠の`--cooldown-reason`で付ける（根拠なしは非0で終了する）。時刻の分からない外部の出来事（上流の版の公開など）は`--recheck`で付け、ツールが期限を24時間後に、`cooldown_recheck`を待ち直した回数にする（本文に`## 再確認の手順`がなければ非0で終了する）。どちらも省くと保存済みの待ちを変えずに戻し、空文字列の`--cooldown-until ''`で期限・根拠・再確認の回数を外す。processingのAWIへの既知の期限はeditとreturn-to-inboxを合わせて2回まで。3回目は保存せずに拒否する。作業で解ける条件は期限で待たせず、担当を割り当てるか`atk wi set-dependencies`で依存を付ける。処理中のAWIを戻す時は、戻す理由と次にすることを`--next-step`で残す（frontmatterの`next_step`に入る）。次の一手・待ち・観測の記録のどれもなければ、戻した上で知らせ、割り当てるまで候補の一覧で警告する。手段ごとの効果は`agent-toolkit:manage-wi/references/wi-fields.md`にある。\n前提: 対象がprocessingにあること。adoptedまたはrejectedから戻す場合は対応する`--state`を指定する。\n復元・後始末: 処理を再開する場合は`atk wi start-processing`を使う。",
        "epilog": "実行例:\n\n  atk wi return-to-inbox <WIのファイル名> --cooldown-until=2026-12-10T09:00+09:00 --cooldown-reason='利用枠の回復時刻が12-10 09:00と画面に出ている'\n  atk wi return-to-inbox <WIのファイル名> --next-step='案Aは表示が遅く不採用。次は案Bを試す'\n  atk wi return-to-inbox <WIのファイル名> --recheck\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi adopt": {
        "summary": "採用として終了し対応結果を記録する",
        "description": "採用として終了し対応結果を記録する。\n\n目的: 対応済みの項目をadoptedへ移して終了し、採否の結果と対応commitの短縮OID・件名を記録する。ユーザーと後続の担当が、どの変更で要求に応えたかを後から確かめられるようにする。\n利用場面: 要求への対応を完了し、対象リポジトリへ反映したとき。引用符・改行・バッククォートを含むメモは`--note-file`でシェルのエスケープを介さず渡す。\n対象と出力: private-notesのinbox・processing・holdのいずれかからadoptedへファイルを移動する。同名の項目が複数の状態にある場合はprocessing、inbox、holdの順に優先する。`--note`または`--note-file`の内容と、`--commit`で指定したcommitの短縮OID・件名を本文末尾の`## 処理結果`節へ追記してcommit・pushする。スレッド形式のUWIでは、`--reply`か`--reply-file`の一言をユーザーへの最後の投稿として残してから閉じる。終了した各項目の保存先を絶対パスで標準出力へ書く。\n前提: 対象がinbox、processing、holdのいずれかにあること。`--note-file`はUTF-8ファイルの絶対パスで指定する。`--commit`で指定するrevisionと対象リポジトリはローカル作業ツリーで解決できること。\n復元・後始末: 終了した項目はキューの一覧に現れない。取り消す場合は`atk wi return-to-inbox --state=adopted`で再処理へ戻す。連続操作の中間では`--skip-push`でpushを省略し、最後の操作では指定しない。",
        "epilog": '実行例:\n\n  atk wi adopt <WIのファイル名> --note="計画で対応済み"\n  atk wi adopt <WIのファイル名> --commit=abc1234\n\n実値の取得:\n\n  atk wi list --state=all --summary-only',
    },
    "atk wi reject": {
        "summary": "不採用として終了し理由を記録する",
        "description": "不採用として終了し理由を記録する。\n\n目的: 対応しないと確定した項目をrejectedへ移して終了し、理由を記録する。ユーザーと後続の担当が、対応しなかった理由を後から確かめられるようにする。\n利用場面: 要求を採用しないと判断したとき。引用符・改行・バッククォートを含むメモは`--note-file`でシェルのエスケープを介さず渡す。\n対象と出力: private-notesのinbox・processing・holdのいずれかからrejectedへファイルを移動する。同名の項目が複数の状態にある場合はprocessing、inbox、holdの順に優先する。`--note`または`--note-file`の内容を本文末尾の`## 処理結果`節へ追記してcommit・pushする。スレッド形式のUWIでは、`--reply`か`--reply-file`の一言をユーザーへの最後の投稿として残してから閉じる。終了した各項目の保存先を絶対パスで標準出力へ書く。\n前提: 対象がinbox、processing、holdのいずれかにあること。`--note-file`はUTF-8ファイルの絶対パスで指定する。`--if-inbox`を指定した場合は、pullの後も全対象がinboxにあるときだけ終了する。\n復元・後始末: 終了した項目はキューの一覧に現れない。取り消す場合は`atk wi return-to-inbox --state=rejected`で再処理へ戻す。連続操作の中間では`--skip-push`でpushを省略し、最後の操作では指定しない。",
        "epilog": '実行例:\n\n  atk wi reject <WIのファイル名> --note="現行実装で解消済み"\n\n実値の取得:\n\n  atk wi list --state=all --summary-only',
    },
    "atk wi rm": {
        "summary": "指定項目またはフィルターに一致する項目を削除する",
        "description": "指定項目またはフィルターに一致する項目を削除する。\n\n目的: 指定した項目、または対象リポジトリでフィルターに一致する項目をまとめて削除する。\n利用場面: 自身の誤りで投入した項目を整理するとき。統合先で要求を満たし参照されていない元項目か、検収済みの移管元を除去するとき。引用符・改行・バッククォートを含むメモは`--note-file`でシェルのエスケープを介さず渡す。\n対象と出力: private-notesから対象ファイルを削除してcommit・pushする。人間環境では全状態、エージェント環境ではinboxとholdに加えて、所有を持つセッション（着手したセッションか委譲元が着手のidを控えているセッション）のprocessingの項目を対象にできる（中止や組み替えで、自分が担当になった（押さえた）項目の片付け。`--all`はinboxとholdだけ）。`--all`では`wi list`と同じ`--type`、`--status`、`--answered`および`--source`で候補を限定し、確認を求める場合だけ削除の前に一覧表示する。\n前提: 個別削除ではFILENAMEを1件以上、一括削除では`--all`と`--target-repo`を指定する。`--note-file`はUTF-8ファイルの絶対パスで指定する。人間環境でprocessingの項目を削除するには`--force`を指定する。指定がなければ削除を拒否する。エージェント環境では所有を持つprocessingの項目を`--force`なしで削除でき、所有を持たない項目は拒否する。\n復元・後始末: 削除した内容はprivate-notesのGit履歴に残るため、必要な場合はそのcommitから復元する。",
        "epilog": "実行例:\n\n  atk wi rm <WIのファイル名>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi edit": {
        "summary": "エントリの本文とメタデータを編集する",
        "description": (
            "エントリの本文とメタデータを編集する。\n"
            "\n"
            "目的: 保存済みの項目の本文を置き換えるか追記し、commit・pushする。"
            "\n"
            "利用場面: 要求へ情報を足す、誤りを直す、詳細化を保存する、冷却期限や優先度を変えるとき。"
            "\n"
            "対象と出力: 未完了（inbox・processing・hold）の項目だけを変え、状態は変えない。"
            "原稿の先頭のfrontmatterに書いたメタデータ（priorityなど）だけを変え、書かないものは保つ。"
            "「## ユーザーコメント」の節は変えずに残す。\n"
            "追記: AWIでは、足す要件を「## 追記: <主題>」、試行の経緯を「## 経緯: <主題>」で始める（経緯は添付に移る）。"
            "UWIへの追記は、エージェントの返事の投稿になる。\n"
            "前提: 非対話の編集ではFILENAMEと--body-fileを指定する（省くと$EDITORで開く）。"
            "\n"
            "復元・後始末: 編集前の内容はprivate-notesのGit履歴に残る。"
        ),
        "epilog": (
            "実行例:\n"
            "\n"
            "  atk wi edit <WIのファイル名> --body-file=<原稿の絶対パス> --dry-run\n"
            "  atk wi edit <WIのファイル名> --body-file=<原稿の絶対パス>\n"
            "  atk wi edit <WIのファイル名> --append --body-file=<追記の絶対パス>\n"
            "  atk wi edit <WIのファイル名> --detail --body-file=<詳細化した原稿の絶対パス>"
        ),
    },
    "atk wi check-after-release": {
        "summary": "公開後にしか確かめられない完成条件を、期日付きの別のAWIに分ける",
        "description": '公開後にしか確かめられない完成条件を、期日付きの別のAWIに分ける。\n\n目的: 実装を終えたAWIを統合の時に採用し、残る確認だけを期日に、選定と計画をやり直さずに行えるようにする。\n利用場面: 今できる確認を終え、公開後の確認だけが残る時に、採用か`atk lane handoff`の前に実行する。\n対象と出力: 確かめる条件と手段、元のAWIのユーザー発言の引用を写したAWIをinboxに作り、元のAWIに分けた先を記録して、1つのcommitでpushする。元のAWIを採用すると、処理結果に未確認の条件が残ることと分けた先が入る。`--recheck`で元のAWIの観測の結果を待つ後続は、依存を付けた順序によらず、分けたAWIが終わるまで待つ。分けたAWIは、元のAWIの対応commitが系統（`--branch`、既定は元のAWIの系統）へ公開され、期日も過ぎるまで候補に出ない。\n前提: 元のAWIがinbox・processing・holdにあること。前に分けたAWIが終わっていなければ、分け直しは拒否する。\n復元・後始末: 確かめる内容は`atk wi edit`で直す。不合格を同じAWIで直す時は、本文を直す内容へ変え、frontmatterに`observes: ""`と書いて保存する。',
        "epilog": "実行例:\n\n  atk wi check-after-release <WIのファイル名> --body-file=<確かめる条件と手段のファイル> --at=2027-01-06T09:00:00+09:00\n  atk wi check-after-release <WIのファイル名> --body-file=<確かめる条件と手段のファイル> --at=2027-01-06T09:00:00+09:00 --branch=master",
    },
    "atk wi record-observation": {
        "summary": "旧い形で観測を待つAWIの再開記録を保存する",
        "description": "旧い形で観測を待つAWIの再開記録を保存する。\n\n目的: 2026年12月23日までの形で、公開後の確認だけを残して`processing`で待つAWIを、後の担当が観測から再開できるようにする。新しく確認を残す時は、`atk wi check-after-release`で別のAWIに分ける。\n利用場面: 既に再開記録（frontmatterの`observation`）を持つAWIで、観測先への反映を確かめたとき。観測の時刻や期限が変わったとき。観測で未達が分かり、再実装へ戻すとき。\n対象と出力: 値をAWIのfrontmatterの`observation`へ保存し、本文の`## 反映後の観測の再開記録`を値から作った表示に置き換えてcommit・pushする。前の表示は添付（history.md）に残る。再開の判定と画面の表示は値だけを読み、本文の書き方に左右されない。\n前提: 対象はinbox・processing・holdのAWIであること。初回は`--commit`・`--remaining-file`・`--earliest`・`--deadline`・`--plan`を指定する。2回目からは変わった値だけを指定し、ほかは前の値を保つ。`--commit`を変えると前の反映と待機の記録を外す。`--resume=reimplement`では`--remaining-file`へ観測commit・未達条件・操作・実結果・証拠の所在を書く。\n復元・後始末: 前の値はprivate-notesのGit履歴に残る。",
        "epilog": "実行例:\n\n  atk wi record-observation <WIのファイル名> --commit=<完全OID> --remaining-file=<残る条件のファイルの絶対パス> --earliest=unknown --deadline=2026-12-30T12:00+09:00 --plan=計画なし\n  atk wi record-observation <WIのファイル名> --reflected-head=<公開済みの完全OID> --reflected-at=2026-12-23T09:00+09:00 --reflected-result='公開の記録の所在と版' --no-wait\n  atk wi record-observation <WIのファイル名> --resume=reimplement --remaining-file=<未達の内容のファイルの絶対パス>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi set-dependencies": {
        "summary": "AWIの明示依存だけを更新する",
        "description": "AWIの明示依存だけを更新する。\n\n目的: 既存AWIの明示依存だけを更新する。\n利用場面: 先に終了すべき項目が判明したとき。依存を追加・削除・解除するとき。\n対象と出力: private-notesの対象ファイルのfrontmatterへ依存先のファイル名を記録してcommit・pushする。\n前提: 対象がinbox、processingまたはholdにあること。依存の更新は保存状態を変えない。既存依存を保ったまま更新する場合は`--add`・`--remove`を使う（`--depends-on`は一覧全体を置換し、無指定で省略すると依存をすべて解除する）。\n復元・後始末: 変更前の依存はprivate-notesのGit履歴に残る。",
        "epilog": "実行例:\n\n  atk wi set-dependencies <WIのファイル名> --add=<WIのファイル名>\n  atk wi set-dependencies <WIのファイル名> --remove=<WIのファイル名>\n  atk wi set-dependencies <WIのファイル名> --depends-on=<WIのファイル名>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi answer": {
        "summary": "UWIへ回答する",
        "description": "UWIへ回答する。\n\n目的: UWIへ回答を記録し、回答待ちの依存を解除できる状態にする。ユーザーの判断を待っていた作業が回答を受けて再開できるようにする。\n利用場面: ユーザーが確認事項へ回答するとき。エージェントの返事や聞き直しへ続けて書くとき。閉じたUWIへ返信するとき。\n対象と出力: スレッド形式のUWIでは、ユーザーの投稿として末尾へ積んでcommit・pushする（閉じたUWIへの投稿は常に新しい返信として積み、inboxへ戻す）。旧形式のUWIでは回答節へ本文を書き込み、閉じた後は返信できない。引数を省略すると、未回答のUWIを1件ずつ表示して$EDITORで開く。\n前提: 回答はユーザーだけが書き込む。エージェント環境から起動した場合は書き込みを拒否する。\n復元・後始末: 記録した回答はprivate-notesのGit履歴に残る。開いている（inbox・processing・hold）UWIで最新の投稿が自分の回答か返信の間は、atk serveの画面の回答欄で編集・取り消しできる。自分で作った質問は、エージェントの投稿がまだない間だけatk serveの「編集」で直せる。",
        "epilog": '実行例:\n\n  atk wi answer <WIのファイル名> "承認済みの計画で進める"\n\n実値の取得:\n\n  atk wi list --state=all --summary-only',
    },
    "atk wi reply": {
        "summary": "UWIのスレッドへ返事か聞き直しを投稿する",
        "description": "UWIのスレッドへ返事か聞き直しを投稿する。\n\n目的: ユーザーの回答・異論・追加の質問に、同じUWIの中で答えて会話を続ける。\n利用場面: ユーザーの判断・回答を待つとき（質問や異論に答えた上で判断を待つときと、回答を受けて改めて選んでもらうとき）は`--question-file`の選択肢付きの聞き直し。待たずに伝える説明・経過だけのときは`--body-file`の返事。ユーザーの投稿は質問だけでも回答に数えるため、返事だけでは依存するAWIが止まらない。話がついて閉じるときは`atk wi adopt`・`atk wi reject`の`--reply`で最後の一言を残す。\n対象と出力: private-notesの対象UWIのスレッドの末尾へエージェントの投稿を足してcommit・pushする。聞き直しの入力は`question`・`choices`（2つ以上）・`reason`・`verification`・`body`だけで、`frontmatter`・`question_type`は拒否する。聞き直しはUWIを回答待ちへ戻して、依存するAWIを再び止める。聞き直しより前のユーザーの回答は新しい問いへの承認に使われない。返事は回答待ちを変えない。旧形式のUWIへの返事は`## 経過`へ足し、聞き直しは拒否する。\n前提: 対象がinbox、processing、holdのいずれかにあること。本文は見出しを使わない会話の文章で書く。\n復元・後始末: 投稿はprivate-notesのGit履歴に残る。",
        "epilog": "実行例:\n\n  atk wi reply <UWIのファイル名> --post=<最後のユーザーの投稿のID> --body-file=<返事の絶対パス>\n  atk wi reply <UWIのファイル名> --post=<最後のユーザーの投稿のID> --question-file=<聞き直しのJSONの絶対パス>\n\nIDは`atk wi show <UWIのファイル名>`が本文の後に示す。ユーザーの投稿がまだなければ--postは要らない。\n\n実値の取得:\n\n  atk wi list --type=uwi --summary-only",
    },
    "atk wi commit": {
        "summary": "外部編集後の未コミット変更を確定してpushする",
        "description": "外部編集後の未コミット変更を確定してpushする。\n\n目的: 外部のエディターなどで直接編集したprivate-notesの未コミット変更を確定し、pushする。\n利用場面: `atk`以外の手段でキューのファイルや保存済みの処理対象WI一覧を編集した後。push待ちのローカルcommitを送信するとき。競合で止まった同期を、ファイルを直した後に続けるとき。\n対象と出力: private-notesの作業ツリーの変更をcommitしてpushする。差分がない場合も滞留しているcommitをpushする。競合で止まった同期があれば、直した内容で続きを終えてから行う。\n前提: 競合したファイルに競合の印（`<<<<<<<`から`>>>>>>>`まで）が残っていないこと。残っていれば何も変えずに拒否する。\n復元・後始末: commitの後の取り消しはprivate-notesのGit履歴から行う。",
        "epilog": "実行例:\n\n  atk wi commit",
    },
    "atk wi pull": {
        "summary": "private-notesを明示的に同期する",
        "description": "private-notesを明示的に同期する。\n\n目的: private-notesをupstreamと明示的に同期する。\n利用場面: キュー本文を表示せず、後続操作の前に最新状態だけを取得するとき。\n対象と出力: private-notesへfast-forward同期と既存のlegacy予約移行を適用し、成功時は同期対象の絶対パスを1行だけ表示する。キュー項目の本文は表示しない。\n前提: private-notesが有効なGitリポジトリで、upstreamとfast-forward同期できること。\n復元・後始末: fast-forwardで取得した履歴は通常のGit履歴として残る。失敗時は既存のGit回復手順に従う。",
        "epilog": "実行例:\n\n  atk wi pull",
    },
    "atk wi reconcile-remote": {
        "summary": "別ホストが所有する処理中の項目を、所有者のホストの照合で確かめさせる",
        "description": "別の場所が所有する処理中の項目を、所有者のホストの照合で確かめさせる。\n\n目的: 所有者の生死は所有者の場所（ホスト名・OSユーザー・OSの種類の組）だけが判定するため、その場所で`atk`を動かす主体が居ない間も、終わった担当の項目をinboxへ戻して選定の候補にする。\n利用場面: オーケストレーターが`atk wi list`か`atk status`で、所有者の判定が`other_host`の処理中を見つけたとき。\n対象と出力: このホストで`other_host`と判定した処理中の項目を所有者の場所ごとにまとめ、設定`remote_hosts`の全ての接続先へ稼働を照会し、相手が名乗ったホスト名・OSユーザー・OSの種類が所有者の場所と一致する接続先（応答しない接続先は`remote_hosts`の値で当てる）へSSHで接続し、そのホストで`atk wi list --count`を実行させる（Windowsは非昇格で実行する）。そのホストの照合が所有者の終了を確かめた項目を、経緯を添付`history.md`に残してinboxへ戻す。このホストからは他のホストの所有を書き換えない。照合したホストを成功行に書く。対象がなければ終了コード0、対応する接続先がないか照合を実行できないホストがあれば、その項目を戻さずに理由を示して終了コード1で終わる。稼働の照会に応答しない接続先で照合を実行できた時も、所有者の場所かを確かめられないため、その旨を示して終了コード1で終わる。この時は接続先が項目を戻していることがあるので、`atk wi list`で確かめる。\n前提: `remote_hosts`に所有者のホストへの接続先があり、そのホストに`atk`が導入されていること。\n復元・後始末: 不要。戻った項目は通常のキュー操作で扱う。",
        "epilog": "実行例:\n\n  atk wi reconcile-remote",
    },
    "atk wi check-alerts": {
        "summary": "CI失敗を確認し、登録に応じてGitHubのIssue・PRも取り込む",
        "description": "CI失敗を1回確認して新規AWIを投入する。\n\n目的: 常駐監視と共有するCI収集・重複除外・本文生成・保存を1回実行する。CIの失敗を見落とさず、重複なくAWIとして処理へ回す。\n利用場面: process-loopの定期の仕事や、エージェントがprocess-wiの実行途中などにCI失敗を確認するとき。\n対象と出力: --configured-reposでは巡回対象をまとめて確認し、対象ごとに結果を示す。一部でも失敗したら終了コードは非0。単体は--target-repoのローカル作業ツリー、未指定時は現在の作業ツリーを対象とする。GitHubのワークフローとイベント別の直近完了run、GitLabの最新pipelineと有効なPipeline Scheduleを確認し、GitLabでは、元と宛先がどちらも保護ブランチのMR（openのものと、直近7日以内にmergeしたもの）の最新pipelineで失敗したallow_failureのジョブも確認し（同じMRの同じジョブは、AWIを終えた後も含めて1回だけ登録する）、未投入の失敗をsource=alert-monitor・alert_keys付きのAWIへ保存する。GitHubでは、Issue・PRの取り込みを有効にした登録（`atk config repos`の`github_issues`）に限り、続けてIssue・PRも取り込む。--configured-reposでは最後に、同じホストの`atk serve`が保存した推定費用の結果（`serve/session-costs.json`）から単価表に無いモデルを集め、単価の追加を求める1件のAWIにまとめてdotfiles宛てに保存する（alert_keysは`model-price:<モデル名>`をカンマで区切る。着手前の同じ用件のAWIがあれば、そこへ足す）。dotfilesの登録が`edit=allow`でないとき、保存結果が無いか現行の単価表で算出したものでないときは保存せず、成功行に理由を書く。CIの確認と、取り込みを有効にした登録の取り込みは、呼び出しごとに毎回行う。ただし共有の公開担当（`atk config repos`の`publisher`）が別の場所のリポジトリは、どちらの指定でもCIの確認と取り込みを行わず、成功行に担当を書く。--configured-reposの単価表に無いモデルの監視と公開投稿の照合は、公開担当の記録の最初の場所（記録がなければこの場所）だけが行う。成功行へ投入件数を書き、0件を含め終了コード0で終わる。CIの全体・一部の取得失敗は理由と投入件数を分けて示し、Issue・PRの取り込みの失敗は取り込みの成功行を出さずに理由を示し、どちらも終了コード1で終わる。対象・引数の不正は終了コード2、保存失敗は非0で終わる。\n前提: private-notes、対象のorigin、追跡先またはorigin/HEADとforgeの認証が有効であること。\n復元・後始末: 実行後に終了する。保存したAWIは通常のキュー操作で扱う。process-loop・process-wi・Dependabot監査は起動せず、呼び出す時機は各環境が選ぶ。",
        "epilog": "実行例:\n\n  atk wi check-alerts\n  atk wi check-alerts --configured-repos\n  atk wi check-alerts --target-repo <リポジトリの絶対パス> --forge github",
    },
    "atk wi process-loop": {
        "summary": "process-loopのスーパーバイザーを起動し、稼働を照会し、オーケストレーターへ伝える",
        "description": "process-loopのスーパーバイザーを起動し、稼働を照会し、オーケストレーターへ伝える。\n\n目的: LLMのオーケストレーターのセッションをスーパーバイザーが起動・起こし・交代・停止し、WI処理を常駐して進める。\n利用場面: スーパーバイザーを起動するとき（run）、稼働を確かめるとき（status）、次のリリースに入るAWIや処理量・滞留・レーン・負荷の集計を読むとき（snapshot）、/interveneからオーケストレーターへ伝えるとき（tell）、オーケストレーターが交代を求めるとき（handoff）、オーケストレーターが判断を記録するとき（judgment）、点検報告をprocess-loop画面の概要に表示するとき（judgment report）、オーケストレーターが効率の点検の実施を記録するとき（periodic-done）、自ホストのdotfilesの更新候補を確認するとき（dotfiles-candidate）、止めるとき（stop）。\n対象と出力: 各サブコマンドを参照する。\n前提: 同じOSアカウントの状態ディレクトリ`process-loop/supervisor/`を使う。\n復元・後始末: 各サブコマンドを参照する。",
        "epilog": "実行例:\n\n  atk wi process-loop run\n  atk wi process-loop status\n  atk wi process-loop logs\n"
        "  atk wi process-loop snapshot",
    },
    "atk wi process-loop run": {
        "summary": "process-loopのスーパーバイザーを前景で起動する",
        "description": "process-loopのスーパーバイザーを前景で起動する。\n\n目的: オーケストレーターのセッションを起動し、担当のturn終了などの契機で起こし、交代と停止を制御する。\n利用場面: WI処理を常駐して進めるとき。\n対象と出力: 状態ディレクトリの`process-loop/supervisor/`に`run.lock`、稼働の記録`runner.json`、配送の読み位置とオーケストレーターのセッションIDの記録`state.json`（歴代のオーケストレーターの一覧を含む）を書く。オーケストレーターをagents_serverの委譲先として起動し、担当とオーケストレーターのturn終了・`tell`の伝言・リリースの便の締切・定期の仕事の結果を、オーケストレーターのturnの区切りで1通にまとめて送る。定期の仕事のうち、自ホストのdotfilesの更新、CI失敗とIssue・PRの確認、公開待ちと放置されたレーンの点検、キューの再判定、画面への点検報告（前回からの変化の確認）は30分、ログ点検は3時間、GLATasksの取り込みは6時間、追従一覧の確認は24時間ごとにスーパーバイザーがコマンドで進め、判断か処置が要る時だけ出力を渡す。効率の点検は24時間ごとに期日を渡す。オーケストレーターが止まったとき、`handoff`で交代を求めたとき、配布物が更新されたとき、コンテキスト使用量が上限を超えたときは後任を起動する。スーパーバイザーと、スーパーバイザーが起動するagents_serverは、update-dotfilesが作るローカル導入用marketplace（`.local-plugin-marketplace/.claude-plugin/marketplace.json`）のagent-toolkitの`source`が指す公開中の配布物で動く。作業ツリーから起動したときは公開中の配布物で起動し直し、`source`が別の配布物へ変わったときだけ自分を起動し直す（作業ツリーの変化では起動し直さない）。ローカル導入用marketplaceがないか`source`を読めない時と`--launched-code`を指定したときは、起動したコードのまま動き、その配布物の世代が変わったら自分を起動し直す。`stop`かシグナル（SIGTERM・SIGINT）で終了コード0で終わる。オーケストレーターの停止・起動失敗が1時間に3回に達すると、スーパーバイザーは終了せず、30分休んでから再試行する。休止だけでは通知せず、`status`が理由と再開予定を示す。起動失敗など、スーパーバイザーが追跡する失敗が同じ理由で30分続く場合は、Web Pushで一度知らせる。\nLinuxでは設定`process_loop_service`を`true`にすると（`atk config set process_loop_service true`か`atk serve`の設定画面）、systemdのユーザーサービス`atk-process-loop.service`として常駐し、異常終了とPCの再起動の後も自動で起動する。\n前提: 同じOSアカウントで1つだけ動く。2つ目の起動は稼働中のPIDを示して終了コード0で戻る。\n復元・後始末: 終了時に`run.lock`を放す。",
        "epilog": "実行例:\n\n  atk wi process-loop run\n  agent-toolkit/scripts/atk wi process-loop run --launched-code  # 作業ツリーのコードのまま試走する",
    },
    "atk wi process-loop status": {
        "summary": "process-loopのスーパーバイザーの稼働と採用件数を表示する",
        "description": "process-loopのスーパーバイザーの稼働と採用件数を表示する。\n\nこのホストと、設定`remote_hosts`の各場所のスーパーバイザーの稼働（稼働中・停止・応答なし）、今のオーケストレーター、直近3時間と30分の採用件数（参考値）、放置されたWI（進められるのに担当がいない時間の合計が6時間以上の通常のAWI）、利用枠のために始められないWI、リポジトリごとのWIの区分とレーンの使用数を示す。何も変えない。\n使う形: このホストだけなら`--local`、機械で読むなら`--json`（`--at`で時刻を指定）。場所の名前はそのまま`tell --to`に渡せる。\n注意: 応答なしは停止の根拠にならない。採用件数は、同期せずに手元の履歴から数える。",
        "epilog": "実行例:\n\n  atk wi process-loop status\n  atk wi process-loop status --local\n  atk wi process-loop status --json",
    },
    "atk wi process-loop logs": {
        "summary": "このホストのprocess-loopのサービス状態と直近ログを表示する",
        "description": "このホストのprocess-loopのサービス状態と直近ログを表示する。\n\n"
        "目的: process-loopが停止したり起動を繰り返したりするとき、現在の状態と直前の失敗を確かめる。\n"
        "利用場面: Linuxでprocess-loopをサービスとして動かしているときの障害調査。\n"
        "対象と出力: 現在のユーザーのatk-process-loop.serviceの状態とjournalの末尾80行をページャーなしで示す。"
        "長いログ行も省略しない。どちらかの取得に失敗しても読めた方を表示する。"
        "照会の失敗や未対応の環境では理由と案内を出して終了コード1で戻る。"
        "サービスや設定は変更しない。\n"
        "前提: systemdを使えるLinux。前景起動のログは起動元の端末で読む。\n"
        "復元・後始末: 読み取り専用のため不要。",
        "epilog": "実行例:\n\n  atk wi process-loop logs",
    },
    "atk wi process-loop snapshot": {
        "summary": "process-loopの処理量・滞留・次のリリースに入るAWI・レーン・負荷を集計する",
        "description": "process-loopの処理量・滞留・次のリリースに入るAWI・レーン・負荷を集計する。\n\n目的: 監査役・/intervene・オーケストレーターが、オーケストレーターのセッションを読む前に客観的な成果と停滞の事実を把握する。\n利用場面: 監査・継続監視の開始時、または定期の仕事で処理量と滞留を確かめるとき。\n対象と出力: このホストでのスーパーバイザーの稼働とホスト名・最終起こし経過時間・未達積残（配送保留を除く）・担当へ渡るのを待つ伝言と項目、直近30分と3時間の採用件数（全件およびマージ用AWIを除く件数と、その要望・不具合・種別なしの内訳）・新規件数・交代回数、放置されたWI（進められるのに担当がいない時間の合計が6時間以上の通常のAWI）と枠待ちの件数、次のリリースに入る採用済みAWI（origin/developだけに対応commitがあるもの）のファイル名と表題、キューのマージ用・hold・cooldown・未回答UWI件数、リポジトリと系統ごとのWIの区分（未割当・再開・一括着手可・先行の処理待ち・レーンに割り当て済み・他のセッションが処理中・公開担当の取り込み待ち）の件数とレーン数（「使用中N/上限M（担当が動作中・担当停止・回収待ち）」。使用中は`atk lane create`が空き番号を探す時に使用中とする割当、上限は作成と同じ値）、このスーパーバイザーの稼働中レーンと直近3時間に統合したレーンごとの経過時間・直近報告・段階（起動・plan_ready・integration_ready・integrated）の時刻と隣り合う段階の所要・統合準備から統合（未統合なら現在）までの待ち・統合準備・統合時検証とその失敗・実行レビューの回数（記録にない値は「未記録」）、検証枠の混雑とCPU負荷を出力する。`--json`で機械可読なJSONを返す。ファイルは変更しない。\n前提: スーパーバイザーと同じ状態ディレクトリとprivate-notesを読む。\n復元・後始末: 読み取り専用のため不要。",
        "epilog": "実行例:\n\n  atk wi process-loop snapshot\n  atk wi process-loop snapshot --json",
    },
    "atk wi process-loop candidates": {
        "summary": "process-loopの次の割り当てと、割り当ての順に並べた候補を出す",
        "description": "process-loopの次の割り当てと、割り当ての順に並べた候補を出す。\n\n目的: オーケストレーターが順番を選び直さず、着手できるWIを古いものから割り当てる。\n利用場面: オーケストレーターがキューを再判定するとき、レーンへ割り当てるとき。\n対象と出力: 巡回の対象として登録したリポジトリと系統ごとに、WIの区分（未割当・再開・一括着手可・先行の処理待ち・レーンに割り当て済み・他のセッションが処理中・公開担当の取り込み待ち）の件数を`atk status`などと同じ形で示す。続けて次を出す。\n「次の割り当て」は、列の先頭のWIと同じリポジトリ・系統のWIを列の順に12件まで集めたもので、実行できる`atk lane create`のコマンドを添える。8件に満たなければ追加を受けられるレーンへ足し、レーンの上限で始められない対象は列の次の対象へ進む。終了待ちの間は示さない。\n「すぐ処置するもの」は、列を待たない回答済みUWI、マージ用AWI、担当がいない処理中のWIである。\n「割り当ての列」は、全対象の始められる通常のAWIを`priority`の`high`・`normal`・`low`の順、同じ優先度では古い順に並べたもので、依存でつながる未着手のWIは、最も高い優先度と最も古い登録に合わせた1組にして先行から並べる。先行がこの場所のレーンで処理中なら「lane-02へ足す」とレーンを示し、別の場所や複数のレーンで処理中なら列に入れず「先行の処理待ち」の件数と先行だけを示す。\n`judgment selection`の判断を`別の場所に任せる`で始めたWIは、次のキューの再判定まで列から外して別に示す。\n候補の1行には、ファイル名、登録からの日数、対象、区別、表題、印、前回の判断と時刻を載せる。印は、判断の記録がない〔新〕、判断の後に本文か区別が変わった〔変〕、どちらも変わっていない〔済〕の3つで、区別を変えないfrontmatterの変更は数えない。オーケストレーターのセッションで最初の表と、他のセッションからの表では、区別のない〔済〕のうち先頭から10件を超える分の表題を省き、同じ判断のWIを1行にまとめる。同じオーケストレーターの2回目からの表では、〔新〕〔変〕、区別が前の表から変わったもの、先頭から10件の〔済〕だけを出し、変わらない候補は件数を示す。`--all`は全件を表題付きで出す。対象の一部でも取得できなければ失敗する。オーケストレーターのセッションから実行すると、表に出した時点の本文のダイジェストを状態ディレクトリの`selection.json`へ控え、候補でなくなったWIの判断を消す。\n前提: スーパーバイザーと同じ状態ディレクトリとprivate-notesを読む。`--pull`で取得してから表示する。\n復元・後始末: 不要。",
        "epilog": "実行例:\n\n  atk wi process-loop candidates --pull\n  atk wi process-loop candidates --all",
    },
    "atk wi process-loop tell": {
        "summary": "オーケストレーターへユーザーの指示か事実の連絡を伝える",
        "description": "オーケストレーターへユーザーの指示か、送り手の注記・依頼を伝える。\n\n伝言を保存してpushし、次のturnの区切りでオーケストレーターへ届ける。どのホストから送ってもよい。\n使う形: ユーザーの単発の指示は本文に逐語で渡す。送り手の事実の連絡と依頼は`--note`に書く（ユーザーに尋ねずに送ってよい）。交代の後も続ける指示は、外す条件と一緒に`--keep --until <条件>`で渡し、本文に「要約」と明記する。届ける場所を選ぶなら`--to <ユーザー>@<ホスト>`。\n届いたかの確認: `--status <ID>`（`--wait <秒数>`で待つ）。終了コードは、配達の印あり0、上限まで未配達3、取り下げ4、確認不能5。\n取り消し: `--release <ID>`で伝言を取り消し、`--replace <ID>`で書き換える。エージェントは取り消しの理由を`--note`に書く。\n注意: スーパーバイザーが止まっていれば、次に起動した時に届く。委譲先のセッションからは、今のオーケストレーターの理由付きの`--release`のほかは送れない（終了コード2）。",
        "epilog": "実行例:\n\n  atk wi process-loop tell 'lane-01を打ち切る'\n"
        "  atk wi process-loop tell '要約: 2026年12月10日の保護解除までdotfilesのWIだけを選ぶ' --keep --until 2026年12月10日の保護解除 --said-at 2026-12-07T11:19\n"
        "  atk wi process-loop tell 'このPCの空き容量を確かめる' --to user@example-host\n"
        "  atk wi process-loop tell --note '処理中のWIの本文へ訂正を追記した'\n"
        "  atk wi process-loop tell --release msg-1765000000000000000-circe-1234\n"
        "  atk wi process-loop tell --status msg-1765000000000000000-circe-1234\n"
        "  atk wi process-loop tell --status msg-1765000000000000000-circe-1234 --wait 600",
    },
    "atk wi process-loop handoff": {
        "summary": "オーケストレーターが後任への交代を求める",
        "description": "オーケストレーターが後任への交代を求める。\n\n目的: オーケストレーターが作業の区切りで引き継ぎを渡し、後任へ交代する。\n利用場面: オーケストレーターがコンテキスト使用量の目安を超えたと知らされ、作業の区切りに達したとき。\n対象と出力: 引き継ぎをスーパーバイザーの記録`handoffs/`へコピーし、交代の求めを書く。スーパーバイザーはオーケストレーターのturnの終了で後任を起動し、後任への最初の伝言に引き継ぎの所在を添える。成功の表示は受付で、モデルのturnの後もバックグラウンドの処理が残る間は交代が始まらない。求めてから10分たっても残れば、スーパーバイザーは同じセッションへ未成立と知らせて伝言の配送を再開する。未成立の求めは`atk wi process-loop status`にも出る。オーケストレーターのセッション以外からの実行は終了コード2で拒否する。\n前提: オーケストレーターのセッションから使う。\n復元・後始末: 不要。",
        "epilog": "実行例:\n\n  atk wi process-loop handoff --file <引き継ぎの絶対パス>",
    },
    "atk wi process-loop judgment": {
        "summary": "画面の概要に点検報告を残す、または段取りと選定の判断を記録・取消する",
        "description": (
            "オーケストレーターの判断を記録し、process-loop画面でユーザーが読めるようにする。"
            "\n"
            "\n"
            "目的: 点検報告（report）、その場所だけの段取り（lane-reason）、割り当てなかったWIごとの判断（selection）を残す。"
            "\n"
            "利用場面: 点検を終えたとき、段取りを決めたとき、候補を割り当てなかったとき。"
            "1件のWIに結び付く判断はそのWIへ追記する。\n"
            "対象と出力: reportは直近20件を残す。lane-reasonは1件だけを持ち、後任へ引き継ぐ。"
            "selectionは、WI名をキー、60文字以内の判断を値とするJSONで複数件を一度に書く（最後に出したcandidatesの表にないWIがあれば何も書かない）。"
            "判断を「別の場所に任せる」で始めたWIは、次のキューの再判定まで割り当ての列から外れる（1件1回。highなど任せられないものは断る）。"
            "\n"
            "前提: 現在のオーケストレーターのセッションから実行する。\n"
            "復元・後始末: lane-reasonは--clear、selectionは値を空にして消す。"
        ),
        "epilog": (
            "実行例:\n"
            "\n"
            "  atk wi process-loop judgment report --file <本文の絶対パス>\n"
            "  atk wi process-loop judgment lane-reason --text '<段取り（外す条件: <条件>）>'\n"
            "  atk wi process-loop judgment selection --file <JSONの絶対パス>"
        ),
    },
    "atk wi process-loop periodic-done": {
        "summary": "オーケストレーターが済ませた効率の点検を記録する",
        "description": "現在のオーケストレーターが、スーパーバイザーから期日として渡された効率の点検（`efficiency`）を済ませたことを記録する。\n\n目的: スーパーバイザーが前回の実施から次の期日を数えられるようにする。\n利用場面: オーケストレーターが効率の点検を済ませたとき。ほかの定期の仕事はスーパーバイザーが進めて記録する。\n対象と出力: process-loopの状態ディレクトリの`periodic.json`へ今の時刻を書く。\n前提: 現在のオーケストレーターのセッションから実行する。他のセッションからは失敗し、記録を変えない。\n復元・後始末: 不要。記録しなければスーパーバイザーは次の起こしで再び渡す。",
        "epilog": "実行例:\n\n  atk wi process-loop periodic-done efficiency",
    },
    "atk wi process-loop dotfiles-candidate": {
        "summary": "自ホストのdotfilesの検収済み公開候補を選定する",
        "description": "自ホストのdotfilesの追跡系統から検収済みの公開候補（完全OID）を選び、現行の配布物と照合する。\n\n目的: 定期の自ホスト更新とスーパーバイザーの自動更新で、developの初回CI成功祖先とmasterの追跡先端を同じ基準で選定する。\n利用場面: オーケストレーターが定期の`dotfiles-update`で更新候補を調べるとき、または手動で更新候補を確かめるとき。\n対象と出力: 追跡先を`git fetch`し、developはpushイベントのCI初回試行が完了・成功した追跡refの最新の祖先、masterは追跡refの先端を選ぶ。`atk serve versions`で現行配布物と照合し、状態（update・up_to_date・no_candidate・error）、系統、候補OID、理由を標準出力へ書く（`--json`でJSON出力）。リポジトリの作業ツリーと配布物は変更しない。\n前提: 対象の作業ツリーにupstreamが設定され、develop系統では`gh`でGitHub Actionsを照会できること。\n復元・後始末: 読み取り専用（fetchのみ）のため不要。",
        "epilog": "実行例:\n\n  atk wi process-loop dotfiles-candidate\n  atk wi process-loop dotfiles-candidate --json",
    },
    "atk wi process-loop glatasks": {
        "summary": "定期の回を待たずに、GLATasksのタスクの取り込みを始める",
        "description": "定期の回を待たずに、GLATasksのタスクの取り込みを始める。\n\n"
        "目的: リストに入れたタスクを、6時間ごとの定期の回より早く取り込ませる。\n"
        "利用場面: 急ぐタスクを入れた時と、atk serveのprocess-loop画面で「GLATasks連携」を押した時。\n"
        "対象と出力: 公開担当の場所（全体で1か所）で実行する。未完了のタスクの件数を調べて示し、未着手があれば、動いているprocess-loopへ渡す。"
        "オーケストレーターはturnの区切りで受け取り、担当へ渡す。未完了がないか、取り込み中だけなら、オーケストレーターを起こさずに終わる。"
        "どちらも実施として記録し、次の定期の回はここから6時間後になる。"
        "前の結果が届く前と、照会の途中では重ねて始めず、その旨を示して終了コード0で終わる。"
        "未設定、公開担当でない場所、process-loopの停止中・終了待ち、未連携・認証切れでは、理由と次の操作を示して終了コード2で終わる。"
        "GLATasksからタスクを取得できない時は1で終わる。始められなかった時は実施を記録しない。\n"
        "前提: glatasks_urlとglatasks_list_nameを設定し、公開担当の場所のatk serveでGLATasksと連携してある。\n"
        "復元・後始末: 渡した取り込みをやめるには、`tell`でオーケストレーターに伝える。",
        "epilog": "実行例:\n\n  atk wi process-loop glatasks",
    },
    "atk wi process-loop stop": {
        "summary": "process-loopのスーパーバイザーとオーケストレーターを止める",
        "description": "process-loopのスーパーバイザーとオーケストレーターを止める。\n\n目的: オーケストレーターを区切りで止め、スーパーバイザーも終える。担当とWIの所有（`processing`のまま）は残り、次のrunで続く。\n利用場面: WI処理の常駐を止めるとき。\n対象と出力: 引数なしでは停止の求めを書く。スーパーバイザーはオーケストレーターのturnの区切りか、担当の終了などを待って結果を保留した時に止まる。止まるまでの間は、常駐の側からの新しい`atk lane create`を断り、既存のレーンの続きは通す。このホストのスーパーバイザーが止まっていれば何もせず終了コード0で終わる（別のホストのスーパーバイザーは止めない。止めるには`tell`でオーケストレーターに頼むか、そのホストで`stop`を実行する）。サービスとして常駐させている場合、サービスは有効のまま残り、PCの再起動後に再び起動する。`--drain`は、このホストを終了待ちにする。新しいWIとレーンを受け付けず、着手済みの仕事が統合か受け渡しまで終わり、担当とpushの途中のものがなくなったら止まる。サービスは無効にし、設定`process_loop_service`も`false`にするため、PCの再起動後も起動しない。動いていなければ記録を書かず終了コード2で終わる。残りの担当の数と待っている理由は`status`・`snapshot`と`atk serve`のprocess-loop画面が示す。`--resume`は終了待ちを解除して通常の巡回に戻す（止まり始めた後は終了コード1）。`--drain`と`--resume`は、常駐のオーケストレーターとその担当からは受け付けない。終了待ちの間に引数なしで実行すると、仕上げを待たずに止まる。\n前提: スーパーバイザーと同じ状態ディレクトリを使う。\n復元・後始末: 次の`atk wi process-loop run`で再開する。サービスは`systemctl --user start atk-process-loop.service`か、設定`process_loop_service`の`true`の再保存で再開する。",
        "epilog": "実行例:\n\n  atk wi process-loop stop\n  atk wi process-loop stop --drain\n  atk wi process-loop stop --resume",
    },
    "atk wi-processing-lists": {
        "summary": "処理対象WI一覧を取得・保存・一覧表示する",
        "description": (
            "処理対象WI一覧を取得・保存・一覧表示する。"
            "\n\n目的: 関連するWIと付属記録を同じ単位で扱う。"
            "\n利用場面: 保存済みの一覧を更新するか、作業中の一覧を確認するとき。"
            "\n対象と出力: 引数なしでは新旧の作業先にある一覧を表示する。"
            "\n前提: 旧名の `atk plans` でも同じ操作を実行できる。"
            "\n復元・後始末: 保存結果はprivate-notesのGit履歴から復元できる。"
        ),
        "epilog": "実行例:\n\n  atk wi-processing-lists list",
    },
    "atk wi-processing-lists checkout": {
        "summary": "保存済みの一覧またはWI単独・CI対応のレビュー指摘管理表を作業先へ取得する",
        "description": (
            "保存済みの一覧と付属記録を作業先へ取得する。"
            "\n\n目的: 保存済みの記録を編集できるようにする。"
            "\n利用場面: 保存済みの一覧やCI対応の表を更新するとき、WI単独の表を参照するとき。"
            "\n対象と出力: 取得元と同じ名前の作業ディレクトリに複写し、取得したパスを表示する。"
            "\n前提: 新旧に同じ相対パスがある場合は絶対パスで指定する。同名の作業ファイルは上書きしない。"
            "\n復元・後始末: 更新後は `atk wi-processing-lists commit` で取得元へ保存する。"
        ),
        "epilog": "実行例:\n\n  atk wi-processing-lists checkout <保存済み一覧の相対パス>",
    },
    "atk wi-processing-lists commit": {
        "summary": "一覧と付属記録またはWI単独・CI対応のレビュー指摘管理表をprivate-notesへ保存する",
        "description": (
            "一覧と付属記録またはWI単独・CI対応のレビュー指摘管理表をprivate-notesへ保存する。"
            "\n\n目的: 作業中の記録を後から参照できるようにする。"
            "\n利用場面: 実行レビューの収束後やCI対応の記録を保存するとき。"
            "\n対象と出力: 新規の一覧は作業先と同じ名前の保存先、取得した一覧は取得元に保存する。"
            "WI単独の表は作業先直下の絶対パスで指定し、作成年月のディレクトリへ移動する。"
            "CI対応の表は保存先のciに置く。対象を限定してcommit・pushする。"
            "\n前提: ローカルだけに保存する場合は --skip-push を指定する。"
            "\n復元・後始末: 保存に失敗した場合は作業ファイルを保持する。"
        ),
        "epilog": "実行例:\n\n  atk wi-processing-lists commit <一覧のファイル名>",
    },
    "atk wi-processing-lists list": {
        "summary": "新旧の作業先に残る処理対象WI一覧を表示する",
        "description": (
            "新旧の作業先に残る処理対象WI一覧を表示する。"
            "\n\n目的: まだ保存していない一覧を把握する。"
            "\n利用場面: 作業中の一覧と所有セッションを確かめるとき。"
            "\n対象と出力: 絶対パス・所有セッション・最終更新時刻の順でTSVを出力する。"
            "所有記録がなければ所有セッションは「なし」、該当する一覧がなければ空になる。"
            "\n前提: 旧作業先と新作業先の両方が対象。"
            "\n復元・後始末: 一覧の本文は変更しない。"
        ),
        "epilog": "実行例:\n\n  atk wi-processing-lists list",
    },
    "atk lane create": {
        "summary": "レーン専用資源を準備して割当を登録する",
        "description": (
            "レーン専用資源を準備して割当を登録する。\n"
            "\n"
            "目的: レーン専用の作業ツリーとbranchを作り、割り当てるWIを着手（processing）にして登録する。"
            "\n"
            "利用場面: レーン担当を起動する前と、止まったレーンを同じ資源で再開するとき。"
            "\n"
            "対象と出力: 作業ツリー・branch・表示番号・所有登録（record_path）をJSONで返す。"
            "同じ割当識別子の登録があれば再利用する。待ちがあって着手しなかったWIはnot_started_wis、別の担当が処理中で外したWIはdropped_wisに示す。"
            "\n"
            "前提: レーン数は上限（候補10件につき1本、最大は4か論理CPU数の半分の大きい方）までで、空きがなければ終了2で使用中の割当を示す。"
            "基点にscripts/lane-commands.jsonがあれば--commands-fileが要る（拒否の文が完成形を示す）。"
            "\n"
            "復元・後始末: 失敗しても資源と登録は残るので、同じコマンドで続ける。"
            "使い終えたらatk lane deleteで回収する。"
        ),
        "epilog": (
            "実行例:\n"
            "\n"
            "  atk lane create --integration-worktree <統合先の作業ツリー> --lane lane-<先頭のWIのID> --wi <WI1> --wi <WI2>\n"
            "  atk lane create --repo <リポジトリの絶対パス> --base-branch <統合先branch> --lane lane-01 --wi <WI1> --wi <WI2>"
        ),
    },
    "atk lane merge-release": {
        "summary": "公開済みのリリースを統合先のbranchへ戻す",
        "description": (
            "公開済みのリリースのcommitを、統合先の排他の中で統合先のbranchへmergeする。"
            "\n\n目的: リリースbranchで行った採番を、統合を止めずに開発branchへ戻す。"
            "\n利用場面: リリースのPRをマージした後。"
            "\n対象と出力: 統合先worktreeとリリースのcommitの完全OIDを受け取り、merge後のHEADを返す。取り込み済みならalready_mergedを返す。"
            "--upstream-headを渡すと、統合先が上流へfast-forwardできない場合は終了2で止まる。"
            "委譲元が含めてよいと認めた未pushの統合を載せたHEADは、そのOIDを--accepted-headに渡すと、上流がその祖先のときだけ受理する。"
            "\n前提: リリースのcommitを取得済みで、統合先がcleanで中断状態がないこと。"
            "\n復元・後始末: 競合したらmergeを中止して終了2とし、指定された上流へのfast-forwardだけを保持する。CLIはpushしない。dotfilesでは呼び出し側が同じ公開工程で検収済みのOIDをpushする。"
        ),
        "epilog": "実行例:\n\n  atk lane merge-release --target-worktree <絶対パス> --release-head <完全OID>",
    },
    "atk lane delete": {
        "summary": "使い終えたレーン資源を割当ごとに判定して回収する",
        "description": "使い終えたレーン資源を割当ごとに判定して回収する。\n\n使い終えたレーンの作業ツリー・branch・登録を片付ける。利用中の資源、処理中のWIがある割当、統合先から辿れない成果は残し、理由を`retained`に示す。\n使う形: `--list --summary`で確かめ（削除しない）、`--lane <割当>`で1件を回収する。同じ名前が複数あれば`--repo`か`--record`で1件に限る。未回収があると終了1、入力不正は2。\n失うもの: 通常の回収は、成果が統合先にあると確かめた後、作業ツリーに残る変更・生成物・中断したGit操作も消す。`--discard`は不要と確定した割当の指定で、未統合の成果も捨て、未処置のWIをinboxへ戻す。戻せないので、先に成果が要らないことを確かめる。\n残るもの: 稼働中の担当、主・統合先の作業ツリー、upstreamのあるbranchはどの指定でも消さない。途中で失敗しても同じ操作で続けられる。",
        "epilog": "実行例:\n\n  atk lane delete --lane lane-01\n  atk lane delete --lane lane-01 --repo <統合先worktreeの絶対パス> --discard\n  atk lane delete --list\n  atk lane delete --list --summary --repo <統合先worktreeの絶対パス>\n  atk lane delete --lane lane-01 --handoff-observation <反映後の観測だけが残るWI>",
    },
    "atk lane recover": {
        "summary": "部分統合済みのレーンを中断して番号を空ける",
        "description": "部分統合済みのレーンを中断して番号を空ける。\n\n目的: 一部のWIを統合・最終化済みで未処置のWIが残る割当について、成果（branch）と所有登録・統合の記録を残したまま作業ツリーだけを外し、上限内の番号を空ける。\n利用場面: レーン数が満枠でCI修正や新しいレーンを先に作る必要があるとき。\n対象と出力: --laneで1割当を指定し（同じ割当識別子が複数のリポジトリ・統合先にあるときは--repo <統合先worktree>で限定する）、元branchとHEADを登録の`recovery`へ記録してから作業ツリーを解放し、recoveredとretainedの理由をJSONで返す。中断した登録は固定作成先を占有しない。`atk lane delete`は、保持の理由（未処置のWIなど）がある間は中断した登録を残し、全WIを処置して成果が統合先に入れば再開を待たずに旧登録と旧branchだけを回収する。保持した登録がある場合は終了1、入力不正は2。\n前提: 割当のWIを同一ホストの別のセッションが所有していないこと、Git共通ディレクトリの一致、担当と外部プロセスの終了、未commit・未追跡の変更がないこと。中断前に、そのレーンで書き込む担当を止め、計画・再開位置とbranchのHEADを記録しておく。\n復元・後始末: 未処置WIが残るレーンの再開は`atk lane create --integration-worktree <同じ統合先> --lane <同じ割当識別子> --wi <割当の全件>`で、上限内の空き番号へ作業ツリーを作り直す（branchのHEADが中断時から変わっていれば拒否する）。途中で失敗した登録は到達点を保持し、同じlane recoverで続ける。",
        "epilog": "実行例:\n\n  atk lane recover --lane lane-01",
    },
    "atk lane report": {
        "summary": "レーン担当が相の区切りの報告を検証して保存する",
        "description": "レーン担当が相の区切りの報告を検証して保存する。\n\n目的: process-loop（`atk wi process-loop run`）のオーケストレーターがレーンを検収する根拠を、担当のセッションの終わり方に依らないファイルで受け取る。\n利用場面: オーケストレーターが起動したレーン担当が、計画の準備（plan_ready）、統合準備（integration_ready）、統合の完了（integrated）、続行できない時（blocked）の区切りに達したとき。返却やturnの終了より先に保存する。\n対象と出力: --fileのJSONを報告の形（`--schema`）で検証し、Gitの事実（`head`がレーンのbranchの先端であること、integratedでは`integrated_head`を統合先branchが含み、所有登録の統合が`atk lane integrate`で完了していること）と、相ごとの必須欄（integration_readyのreviewとverification、integratedのintegrated_head、blockedのblocker）を確かめてから、所有登録と同じディレクトリの`reports/`へ1件のファイルとして保存する。保存したパスをJSONで返す。`lane_id`・`head`、plan_readyの`wis`、integratedの`integrated_head`と`outcome`は、省くと所有登録とGitから補う（書いた値は変えずに確かめる）。形と事実の誤りは項目ごとの理由を示して終了1で、何も保存しない。所有登録と報告のファイルを読めないときは終了2。\n前提: --recordは`atk lane create`が返した所有登録の絶対パス（`--schema`では省ける）。\n復元・後始末: 保存した報告はオーケストレーターが読む。報告は所有登録とともに`atk lane delete`の回収に従う。",
        "epilog": "実行例:\n\n  atk lane report --schema\n  atk lane report --record <所有登録の絶対パス> --file <報告のJSONの絶対パス>",
    },
    "atk review-table": {
        "summary": "レビュー指摘管理表（7列TSV）を操作する",
        "description": "レビュー指摘管理表（7列TSV）を操作する。\n\n目的: 実行レビューの指摘、指摘レベル、対応内容を7列のTSVへ排他的に記録し、指摘ごとの採否と対応を後から確かめられるようにする。保存済みの旧形式のレビュー指摘管理表も読み取る。\n利用場面: レビュー担当が指摘を追加するとき。レビューイーが応答を記録するとき。保存済みの旧レビュー結果を参照するとき。\n対象と出力: 現行のレビュー指摘管理表を読み書きし、保存済みの旧形式のレビュー指摘管理表は読み取り専用で扱う。private-notesの新旧の保存先にある表は直接更新できない。更新する場合は、`atk wi-processing-lists checkout <保存元の絶対パス>`で取得し、出力された表を更新してから`atk wi-processing-lists commit <取得先の絶対パス>`で保存する。サブコマンドを指定しない場合はサブコマンド一覧を標準出力へ書き、何も変更しない。\n前提: 表のパスは呼び出し元が指定する。同時更新は本コマンドが排他制御する。\n復元・後始末: 記録した行の取り消しは、表を保管するリポジトリのGit履歴から行う。",
        "epilog": "実行例:\n\n  atk review-table show <表のパス>\n\n列は`round`、`track`、`location`、`issue`、`level`、`response`、`no-response-reason`の順とする。対応要否は専用の列を持たず、`response`と`no-response-reason`のどちらが埋まっているかで表す。`level`は空か、`要件`、`仕様`、`詳細`、`実装`のいずれかとする。新しく記録する行では`track`に`exec-review`を指定する。`plan-review`、`implementation-review`、`plan-conformance`および`independent`は保存済みの表の読み取り互換として扱い、`implementation-review`は読み込み時に`exec-review`へ正規化する。保存済みの8列形式は`response-needed`を読み込みの対象から外す。保存済みの7列形式のうち5列目が`yes`・`no`の値域を持つ行は旧形式とみなし、`level`を空として`response-needed`を読み込みの対象から外す。",
    },
    "atk review-table init": {
        "summary": "空のレビュー指摘管理表を作成する",
        "description": "空のレビュー指摘管理表を作成する。\n\n目的: 行を持たない空の実行レビュー指摘管理表を作成し、作成したパスを標準出力へ書く。レビューの指摘と対応を同じ表へ記録し始められるようにする。\n利用場面: 実行レビューを開始する前に、処理対象WI一覧と同じstemの表、一覧のないWIの直接実装の表、または原因commitに対応する計画がない処理のCI対応レビュー指摘管理表を用意するとき。\n対象と出力: 指定したパスへTSVファイルを作成する。同じパスに表が既にある場合は、何も変更せずに失敗する。\n前提: pathは一覧と同じディレクトリにある`<stem>.exec-review.tsv`。処理対象WI一覧がない場合は、一覧の作業先直下にある`"
        + table_inputs.WI_REVIEW_TABLE_NAME_FORMAT
        + "`か`"
        + table_inputs.CI_REVIEW_TABLE_NAME_FORMAT
        + "`で指定する。\n復元・後始末: 誤って作成した表は、そのファイルを削除して取り除く。",
        "epilog": "実行例:\n\n  atk review-table init <レビュー指摘管理表の絶対パス>",
    },
    "atk review-table add": {
        "summary": "レビュー担当の指摘を追加する",
        "description": "レビュー担当の指摘を追加する。\n\n目的: レビュー担当の指摘を1件または複数件追加する。指摘ごとに採否と対応を記録でき、未対応の指摘が残らないようにする。"
        "\n利用場面: レビューで実在の指摘を確定したとき。"
        "\n対象と出力: 全入力を検証した後、指定した表を1回ロックして一括で追記し、1回保存する。"
        "各セルはJSON文字列として保存し、同じロック内で表の全行を読み戻す。"
        "指摘箇所と指摘内容を送信元本文と比較し、既存行も含む全行の一致を確かめる。"
        "成功行には追加した件数・表のパス・表の行数と、追加した各行の指摘内容（改行を統一し末尾の改行を除く）のSHA-256の先頭16桁を"
        "`照合値:`として追加順にカンマ区切りで書き、保存本文そのものは書かない。照合値は採否集計が表の行を登録した担当へ帰属するために使う。"
        "不一致では非0で終了し、差異の特定に必要な内容を標準エラーへ書く。"
        "\n前提: `--round`と`--track`は全件共通。"
        "`--round`は現在のround（同じtrackの指摘の行と有効な判定の最大のround）以上とする。単数形は`--location-file`・`--issue-file`を使い、`--level`の省略時は空で保存する。"
        "複数件は`--items-file`へUTF-8の非空JSON配列を渡す。"
        "各要素は文字列location・issueが必須で、levelを指定するときは要件・仕様・詳細・実装から選ぶ。"
        "次は--round=2で受け付ける例（round 1では区分の行を省ける）。\n"
        '  [{"location":"対象の位置","issue":"指摘本文\\n検収: 対象の入力で期待結果を確認する\\n区分: 新しい変更","level":"仕様"}]\n'
        "単数形の3オプションと配列入力は併用できない。"
        "新しい指摘には問題と`検収:`を書く。2回目からは`区分:`も書く。"
        "前回から残存する指摘はaddで重ねず、`atk review-table recheck`で登録する。"
        "区分の意味は`agent-toolkit:exec-review/references/reviewer.md`「指摘の登録と再レビュー」を参照する。"
        "不正な入力は表を変更せず終了する。"
        "\n復元・後始末: 追加した行の応答は`atk review-table respond`で更新する。",
        "epilog": "実行例:\n\n  atk review-table add <レビュー指摘管理表の絶対パス> --round=1 --track=exec-review --level=詳細 --location-file=<対象箇所の絶対パス> --issue-file=<指摘原稿の絶対パス>",
    },
    "atk review-table respond": {
        "summary": "レビューイーの応答を更新する",
        "description": "レビューイーの応答を更新する。\n\n目的: `show`が出力した`row-id`で応答対象を一意に指定し、レビューイーの対応内容または対応不要理由を記録する。レビュー担当と委譲元が、各指摘への対応を確かめてから統合へ進めるようにする。\n利用場面: 指摘への採否を確定し、`show`で確認した短い`row-id`を使って対応内容か対応不要理由を記録するとき。\n対象と出力: 指定した表をロックして該当する行を更新する。保存済みの表から読み直した対応内容と対応不要理由のうち更新した方が、送信した本文（引き継いだ`再確認:`の行を含む）と一致するかを確かめる。有効な判定（`show --format=summary`が数える`atk review-table recheck`の判定）がある行は応答を変更できず、記録済みと同じ本文の場合だけ表を変更せず終了0とし、それ以外は表を変更せず非0で終了する。有効な判定でない`再確認:`の行は、記録する本文の末尾へ引き継ぐ。不一致では非0で終了し、差異の特定に必要な内容を標準エラーへ書く。特定できる行がない場合と複数ある場合は失敗する。\n前提: 応答対象は`show`が出力した`row-id`で指定する。従来の`round`、`track`、`location`、`issue`による部分複合キー指定も互換の指定方法として利用できる。"
        "修正前に採否を記録するには`--row-id`と`--decision-file`を指定する。"
        f"採否本文に`採否:`で始まる行を1つだけ置く。値は{_labels(DISPOSITION_VALUES)}のいずれかだけとし、理由は別の行に書く。"
        "採否の記録がなくても応答できる。記録済みなら採否と応答を一致させる。"
        "採用は`--response-file`、不採用・移管は`--no-response-reason-file`を使い、移管時だけ`移管先: <WIファイル名>`を1行添える。"
        "判定前に記録済みの採否と応答を訂正するときは、`--decision-file`と訂正後の応答を同時に指定する。"
        "\n標準ラベル: "
        f"対応内容は{_labels(RESPONSE_LABELS)}、対応不要理由は{_labels(NO_RESPONSE_REASON_LABELS)}。"
        "詳細は`agent-toolkit:exec-review/references/fix.md`「採否と応答の記録」を参照する。\n復元・後始末: 判定前の応答は上書きできる。判定後の修正は次の再レビューで前回のレビューHEADとの差分を確かめる。",
        "epilog": "実行例:\n\n"
        "  atk review-table respond <レビュー指摘管理表の絶対パス> --row-id=<N> --decision-file=<採否原稿の絶対パス>\n"
        "  atk review-table respond <レビュー指摘管理表の絶対パス> --row-id=<N> --response-file=<応答原稿の絶対パス>\n"
        "  判定前の訂正: atk review-table respond <表の絶対パス> --row-id=<N> --decision-file=<採否原稿の絶対パス> --response-file=<応答原稿の絶対パス>"
        "\n\n実値の取得:\n\n  atk review-table show <レビュー指摘管理表の絶対パス>",
    },
    "atk review-table show": {
        "summary": "レビュー指摘管理表を表示する",
        "description": "レビュー指摘管理表を表示する。\n\n目的: レビュー指摘管理表を保存順に表示するか、ラウンド番号と件数を確認する。"
        "`--format`は`tsv`、`jsonl`、`summary`を受理する。\n"
        "利用場面: 指摘と対応の状況を確認し、レビュー返却の未解決件数を表から得るとき。\n"
        "対象と出力: 指定した表を読み取り、標準出力へ書く。"
        "tsvは`row-id`を先頭に付けた8フィールドの表示形式で保存済み7列を表示し、jsonlはrow-idと各列を持つJSON Lines。"
        "保存済みの類似見直しの記録に節がある行は、jsonlでは`similar-review`（記録ファイルの絶対パスと節）を加え、tsvでは同じ所在を標準エラーへ書く。"
        "summaryはcurrent_round（同じtrackの指摘の行と有効な判定の最大のround。記録がなければ0）と"
        "next_round（その次のラウンド番号）を持つ1件のJSON。--round指定時は"
        "round・track・total_count・unanswered_count・answered_countも返す。"
        "未応答にはresponseとno-response-reasonがともに空の行を数える。過去ラウンドの応答は含めない。"
        "指定roundと同じtrackの過去roundにも指摘がある場合、previous_findingsの各要素へroundとrow_idsを返す。"
        "history_commandは全ラウンドの指摘と応答を読む公開操作、repetition_guidanceは反復原因の判定先を示す。"
        "過去の件数と同じ完成条件であることだけでは同じ指摘と判定せず、違反規定と発生条件を比較する。"
        "同じtrackの過去roundに指摘がある場合、直前の指摘roundをrecheck_round、その中で有効な`atk review-table recheck`の判定がない"
        "レビュー担当の指摘行をrecheck_pending_row_ids・recheck_pending_count、判定別の件数をrecheck_countsで返す。"
        "有効な判定は、recheck_roundより後で指定round以前に記録したものに限り、対応不十分・未対応は"
        "判定と同じroundへrecheckがその指摘から登録した行を指すものに限る。"
        "1行に複数の有効な判定があれば、最も新しいroundの保存順で最後の判定を使う。"
        "エージェント環境の長い出力は全量を保存し、保存先と行数を返す。表は変更しない。\n"
        "前提: --trackと--roundで行を限定できる。summaryで--roundを指定するときは1以上とし、track省略時はexec-review。"
        "--row-id Nで保存順の既存識別子により1行を選び、--field decision、--field responseまたは--field no-response-reasonで対象の本文を取得できる。"
        "改行・日本語・引用符を保持し、保存JSONの加工を要しない。"
        "対象行がない場合、--roundで指定したsummaryの各件数は0、tsvとjsonlは空の出力で終了0となる。\n"
        "復元・後始末: 読み取り専用のため不要。",
        "epilog": "実行例:\n\n  atk review-table show <レビュー指摘管理表の絶対パス>",
    },
    "atk review-table recheck": {
        "summary": "前回の指摘への応答をレビュー担当が確かめた判定を記録する",
        "description": "前回の指摘への応答をレビュー担当が確かめた判定を記録する。\n\n"
        "目的: 再レビューで、前のラウンドの指摘1件ごとに、レビューイーの修正または対応不要理由を確かめた判定（完了・対応不十分・未対応）を表へ残す。前回の指摘が直らないまま再レビューを通るのを防ぐ。"
        "\n利用場面: 再レビューを始めたレビュー担当が、直前の指摘ラウンドの各行を確かめたとき。"
        "\n対象と出力: 指定した表をロックし、指定行の応答のある列（対応内容か対応不要理由）の末尾へ"
        "`再確認: ラウンド<round> <判定>`の1行を追記して保存し、読み戻して確かめる。"
        "対応不十分・未対応では、`--issue-file`の本文の先頭へ`区分: 前回から残存`と`元の指摘: 行<指定行のrow-id>`の行を加えた指摘行を、"
        "指定行と同じtrack・指摘箇所・levelで現在のroundへ登録し、判定の行の末尾へ` 行<登録した行のrow-id>`を書く。"
        "このとき成功行には、addと同じ方法で登録した行の指摘内容から作った`照合値:`も書く。"
        "現在のroundより前の行、担当の記録ではない行、応答済みの行だけを受け付け、それ以外は表を変更せず非0で終了する。"
        "\n前提: `--row-id`は`show`が出力した識別子、`--round`は現在の再レビューのラウンド番号（2以上で、現在のround以上）とする。"
        "現在のroundは、同じtrackの指摘の行と有効な判定（summaryが数える判定）の最大のroundである。"
        "対応不十分・未対応では`--issue-file`に残る問題と検収方法を書く。区分と元の行番号はCLIが付ける。"
        "完了では`--issue-file`を省く。未記録の行は`show --format=summary`のrecheck_pending_row_idsで確かめる。"
        "\n復元・後始末: 誤った判定は、同じ行へ同じroundで正しい判定を再実行して直す。判定の行は追記され、集計は後の行を使う。"
        "そのroundで登録した行が未応答なら、対応不十分・未対応では同じ行を書き換え、完了ではレビュー担当の撤回として対応不要理由を書く。"
        "登録した行が応答済みなら、記録し直しは表を変更せず非0で終了する。前のroundの判定は記録し直せない。別のroundの判定と応答の他の行は残る。",
        "epilog": "実行例:\n\n  atk review-table recheck <レビュー指摘管理表の絶対パス> --row-id=<N> --round=<round> --verdict=完了\n"
        "  atk review-table recheck <レビュー指摘管理表の絶対パス> --row-id=<N> --round=<round> --verdict=対応不十分 "
        "--issue-file=<未解決の指摘原稿の絶対パス>\n\n実値の取得:\n\n  atk review-table show <レビュー指摘管理表の絶対パス>",
    },
    "atk review-table validate": {
        "summary": "レビュー指摘管理表を検証する",
        "description": "レビュー指摘管理表を検証する。\n\n目的: レビュー指摘管理表の列数、複合キー、応答の充足を検証する。応答の漏れや表の破損を残したまま修正や統合へ進むのを防ぐ。\n利用場面: レビューの収束を判定する前に、表の構造と未応答の行を確認するとき。\n対象と出力: 指定した表を読み取り、違反がある場合はその内容を標準エラーへ書いて非0の終了コードを返す。ファイルは変更しない。\n前提: `--allow-unanswered`を指定すると、未応答の行を許容して構造だけを検証する。\n復元・後始末: 読み取り専用のため不要。",
        "epilog": "実行例:\n\n  atk review-table validate <レビュー指摘管理表の絶対パス>",
    },
    "atk review-audit": {
        "summary": "自動レビューの未処置対象を取得し判定済みの識別子を記録する",
        "description": "自動レビューの未処置対象を取得し判定済みの識別子を記録する。\n\n目的: Copilot由来reviewとDependabotアラートの未処置対象を取得し、判定を確定したreview本文とアラートの識別子を対象リポジトリごとに記録する。\n利用場面: 監査前に対象を調べるとき、分類の確定後に識別子を記録するとき。\n対象と出力: GitHub APIと状態ディレクトリの`review-audit.json`を読み、markだけが記録を更新する。対象リポジトリの作業ツリーは変更しない。サブコマンドを指定しない場合は一覧を表示する。\n前提: リポジトリを`<owner>/<repo>`形式で指定する。\n復元・後始末: 記録が失われた場合は次回の監査が同じ分類を再導出する。",
        "epilog": "実行例:\n\n  atk review-audit pending --repo=ak110/dotfiles\n  atk review-audit mark --repo=ak110/dotfiles 123456789",
    },
    "atk review-audit list": {
        "summary": "判定済みの識別子を列挙する",
        "description": "判定済みの識別子を列挙する。\n\n目的: 指定したリポジトリについて記録済みの識別子を列挙する。任意の--revisionへ40桁16進SHAを指定すると、小文字へ正規化した同じ確認SHAで有効なDependabot記録と従来のCopilot記録を返す。review識別子を昇順で並べ、続けて`dependabot:<番号>`を番号の昇順で並べる。\n利用場面: 自動コードレビュー監査が、取得したreview本文から判定済みのものを除くとき。\n対象と出力: 状態ディレクトリの`review-audit.json`を読み取り、標準出力へ識別子を1件1行で書く。エージェント環境の長い出力は生成側が全量を保存して保存先と行数を返す。記録がない場合は何も書かず終了コード0で終わる。ファイルは変更しない。\n前提: `--repo`へ`<owner>/<repo>`形式のリポジトリを指定する。\n復元・後始末: 読み取り専用のため不要。",
        "epilog": "実行例:\n\n  atk review-audit list --repo=ak110/dotfiles --revision aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    },
    "atk review-audit pending": {
        "summary": "未処置のCopilot review・未解決threadがあるPRと未判定のDependabotアラートを取得する",
        "description": "未処置のCopilot review・未解決threadがあるPRと未判定のDependabotアラートを取得する。\n\n目的: GitHub APIから未判定のCopilot由来reviewと未解決のCopilot由来review threadと、openで未判定のDependabotアラートを取得し、監査の起動要否を判定する。\n利用場面: process-wiの監査担当を起動する前、merge-prで対象PRを判定する前、またはatk wi process-loopの待機中確認。\n対象と出力: 未処置対象が0件の場合も含め、標準出力へreviews、threads、dependabot、各件数（counts.reviews・counts.threads・counts.dependabot）を持つJSONを1行で出力する。エージェント環境では量によらず生成元でJSONを保存し、保存先と件数・Dependabotの取得状態を表示する。監査担当にはその保存先を直接渡せる。dependabotはstatus（available・disabled・unauthorized）とalertsを持ち、openのアラートが1件以上ある取得成功時は、default_branchとrevisionに対象ブランチ名と固定SHAを返し、各アラートは番号、manifest_path、パッケージ、エコシステム、修正済みのバージョン（ない場合はnull）、判定区分categoryを持つ。categoryはマニフェストがGitHub APIの`default_branch`で指定されたbranchに実在しなければinaccurate（誤検知）、実在すればmanifest_presentとする。Dependabotアラート機能が無効なリポジトリはstatus=disabled、権限不足の403はstatus=unauthorizedと応答本文のmessageを出力し、いずれも件数0で終了コード0とする。その他の取得失敗、応答の不正とpagination未終了は非0で終了する。記録と対象リポジトリは変更しない。\n前提: `--repo`へ`<owner>/<repo>`形式のリポジトリを指定し、gh認証が有効であること。\n復元・後始末: 読み取り専用のため不要。",
        "epilog": "実行例:\n\n  atk review-audit pending --repo=ak110/dotfiles\n\nDependabotの却下（誤検知・是正済みと判定したアラート）:\n\n  gh api --method PATCH 'repos/<owner>/<repo>/dependabot/alerts/<番号>' -f state=dismissed -f dismissed_reason=inaccurate -F dismissed_comment=@<コメントのファイル>\n\n応答のnumberが番号と一致しstateがdismissedであることを確かめてから、`atk review-audit mark --repo=<owner>/<repo> --revision <dependabot.revision> dependabot:<番号>`で記録する。反映待ち・要修正はopenのまま同じ形でmarkする。",
    },
    "atk review-audit mark": {
        "summary": "判定済みの識別子を記録する",
        "description": "判定済みの識別子を記録する。\n\n目的: 分類を確定したreviewとDependabotアラートの識別子を記録し、次回以降の判定対象から除く。\n利用場面: 自動コードレビュー監査が、是正済みまたは根拠付き対応不要と分類したreview本文と、判定したDependabotアラートを記録するとき。\n対象と出力: 状態ディレクトリの`review-audit.json`を排他更新し、今回指定した識別子だけを重複なく、`atk review-audit list`と同じ順で標準出力へ書く。任意の--revisionへ確認した40桁16進SHAを指定すると、小文字へ正規化してDependabot判定をその確認SHAに記録する。同じ確認SHAでpendingから除外し、GitHub APIのdefault_branchが指すブランチの更新後は再判定する。無revision形式も受理するが確認SHAのないDependabot記録はpending除外に使わず、確認SHA付きの記録を壊さない。Copilotの日時記録は維持する。Dependabotアラートは`dependabot:<番号>`で記録し、reviewの識別子と区別する。\n前提: `--repo`へ`<owner>/<repo>`形式のリポジトリを、位置引数へreviewの正の整数の識別子または`dependabot:<番号>`を1件以上指定する。\n復元・後始末: 記録の削除手段は設けない。`review-audit.json`を削除すると全記録が失われ、次回の監査が全件を再判定する。",
        "epilog": "実行例:\n\n  atk review-audit mark --repo=ak110/dotfiles --revision aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa 123456789 dependabot:48",
    },
}
