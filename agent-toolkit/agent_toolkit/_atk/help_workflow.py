# ruff: noqa: E501

from agent_toolkit._common import skill_modes
from agent_toolkit._review import table_inputs
from agent_toolkit._review.review_table_format import (
    ACCEPTANCE_RESULT_LABEL,
    CAUSE_AXES_LABEL,
    DECISION_LABELS,
    DISPOSITION_VALUES,
    LEGACY_RESPONSE_LABELS,
    METHOD_REVIEW_LABELS,
    NO_RESPONSE_REASON_LABELS,
)


def _labels(labels: tuple[str, ...]) -> str:
    return "・".join(f"`{label}`" for label in labels)


REVIEWED_HEAD_RULE = (
    "実行レビューの後の差が、統合先の取り込み（自動のmergeか、統合先の変更への追随だけの競合の解消）か、"
    "レビュー担当が`再レビュー: 不要`とした指摘の直しだけなら、レビューを取り直さず、検証した現在HEADを渡す。"
)

WORKFLOW_HELP: dict[str, dict[str, str]] = {
    "atk lane handoff": {
        "summary": "レーンを一時ブランチで公開担当へ渡す。",
        "description": (
            "レーンの成果を公開担当へ渡す。\n\n目的: 統合先を変えずに1本の一時ブランチで全件を渡す。"
            "\n利用場面: 公開を担当しない場所で実行レビューが収束したとき。"
            "\n対象と出力: originへpushし、CI成功後に結果とmerge_branchを記録して全件を1回のcommitでinboxへ戻す。"
            "ブランチ名、完全OIDと各WI名をJSONで返す。"
            "\n前提: 未完分の変更をレビュー前に外し、未完のWIは--unfinishedで指定する。未完分は結果と枝を付けずに戻す。"
            "\n復元・後始末: CI待ちでは同じ引数で再実行する。成功後は担当が作業を終え、委譲元がatk lane deleteで回収する。"
        ),
        "epilog": "実行例:\n\n  atk lane handoff --record <登録> --reviewed-head <完全OID> --result <結果のファイル>",
    },
    "atk lane integrate": {
        "summary": "レビュー済みレーンを統合し最終化する",
        "epilog": (
            "実行例:\n\n  atk lane integrate --record <所有登録の絶対パス> --reviewed-head <40桁のSHA> "
            "--manifest <統合入力の絶対パス> "
            "--writer-session <合意済み書込担当のセッションID> "
            "--writer-session <別の合意済み書込担当のセッションID>\n\n"
            "manifestの例（1行目は保存済み計画とWIの採用、2行目は計画なし・WIの採否を延期）:\n\n"
            '  {"plans": [{"name": "<計画ファイル名>", "commands": [], "saved": "<保存済み計画の絶対パス>"}], '
            '"wis": [{"name": "<WIファイル名>", "commands": [["atk", "wi", "adopt", "<WIファイル名>", '
            '"--note=<採用の根拠>"]]}], '
            '"verification": [["<検証コマンド>", "<引数>"]]}\n'
            '  {"plans": [], "wis": [{"name": "<WIファイル名>", "commands": []}], "verification": []}\n\n'
            "延期するWIには、統合の前に`atk wi record-observation`で再開記録（再開区分「反映後の観測だけが残る」と、"
            "統合範囲の実装commit）を保存する。\n\n"
            "実値の取得:\n\n  atk agents list\n\n対象のHEADは受理した実行レビューのレビューHEADを使う。" + REVIEWED_HEAD_RULE
        ),
        "description": "レビュー済みレーンを統合し最終化する。\n\n目的: レーンのGit統合と計画保存・WI終了・選定更新を再開可能に実行する。\n利用場面: レーンのレビューと検証が完了したとき。公開担当の制限で統合できない場合はatk lane handoffで渡す。\n対象と出力: --record ABS --reviewed-head OID --manifest ABSを指定する。割当のWIを別のセッションがリース中なら拒否する（--session-idは操作するセッションで、省略すると実行環境から解決する）。--target-worktreeと--target-branchは所有登録のrepoとbase_branchが既定で、別の値を指定すると所有登録と一致するか検証する。manifestのplans/wisは{name, commands}の順序付き配列（commandsは最終化argvの配列）、verificationはmerge後の検証argvの配列、verification_recordsは同条件の保存済み成功記録、verification_input_filesは範囲検証が候補外から読むファイルや内側で呼ぶ実行ファイルの絶対パス配列（変化・同定不能なら再実行）、verification_timeoutは正の有限秒数で未指定はCLI側の上限なし。lane_started_atは省略すると所有登録の開始時刻を使う。確定した{{integrated_head_short}}・{{completed_at}}・{{lane_seconds}}を最終化時に展開し、{{expand-file:ABS}}はテンプレートABSへ同じ値を展開したファイルの絶対パスへ置き換える（--note-fileなどファイルを受け取る引数に使い、--noteには使わない）。--note-fileへ直接渡したファイルの中身は置き換わらないため、参照を残すとadopt・rejectが拒否する。再開では保存値を使う。工程・HEAD・実行記録JSONを返す。\n前提: 登録、cleanなGit状態（統合先の未追跡ファイルは下記の作業ツリーの検査に従う）、レビュー対象HEADとの一致。合意済み書込担当は--writer-sessionへ反復指定する。\n復元・後始末: 分岐時はレーンで最新統合先を通常mergeし、元OIDを保つ。検証後に短い排他で統合先をffする。統合先の前進はtarget_advancedと終了1を返し、現在HEADと--restart-reviewで追加mergeする。競合は成果を保持して解消・commit・レビュー後、現在HEADと--restart-reviewで再開する。検証失敗でも統合先は更新しない。Git統合後は同じ入力で未完了の最終化だけを再開し（直前の実行に--restart-reviewを付けていても外す）、そのargvのみの補完には--amend-finalizationを使う。通常統合では履歴書換え対応表を生成しない。",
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
        "description": "エントリをinboxへ投入する。\n\n目的: AWIまたはUWIをinboxへ1件以上投入する。要求を後続の処理担当が処理できるキューへ残し、口頭のまま失われないようにする。\n利用場面: 改善要求、不具合、確認事項を後続のセッションへ引き継ぐとき。投入と同じ入力を副作用なしで検証するとき。\n対象と出力: private-notesリポジトリのinboxへファイルを追加し、commit・pushする。書き込み前に確定した本文と保存結果から読み直した本文が一致するかを確かめ、不一致では非0で終了して差異の特定に必要な内容を標準エラーへ書く。`--dry-run`では検証だけにとどめ、private-notes、remoteおよび対象リポジトリのいずれも変更せず、検証済み原稿のH1から最初のフェンス外H2直前までを原文の改行・空白・末尾空行のまま標準出力とmanaged-tempへ出力し、入力パス・冒頭保存先・文字数を返す。`--opening-output`がないときの冒頭は`出力保存先:`と同じディレクトリに置き、単一原稿では`draft-opening.md`、複数原稿では`--body-file`の入力順に1から数えた`draft-opening-<番号>.md`とする。frontmatterと管理用見出しは含めない。複数原稿は全件検証後に入力ごとに返す。その実行の標準出力の全体（冒頭、成功行、先送りの候補などを含む）を複数原稿でも1つのファイルとしてmanaged-tempへ保存し、最後の行の`出力保存先:`で絶対パスを示す（候補がないときも保存し、保存先の行自体は含めない）。検証・抽出保存・出力保存の失敗は非0で終了する。AWIでは、本文全体（逐語引用の節・引用・コードブロックを除く）から、判断を処理工程へ回す言い回しや見出しに一致する行を、保存と`--dry-run`のどちらでも`情報:`の行で先送りの候補として行番号と一致した語句つきで標準出力へ示す。候補は投入前レビューが判定する材料であり、成否と終了コードを変えない。\nAWIの種類: 原稿のfrontmatterに要望だけなら`kind: feature`、不具合や目標未達を含むなら`kind: bug`を書く。未指定や他の値は未分類として保存する。保存時は標準エラー、--dry-runでは標準出力に警告を出す。\n原稿ごとの依存: frontmatterの`key: prevention`を別の原稿の`needs: [prevention]`と本文の`{{key:prevention}}`から参照する。`needs`には保存済みWIのファイル名も指定できる。`--depends-on`は全原稿に共通。dry-runはキーが解決される予定を示す。\n再投入: 原稿の`proposal_id`、または解決できた作業契約の一時領域名とキーの組（`<領域名>/<キー>`）で既存の原稿を識別する。同じ識別子で内容が変わった場合は保存せずに拒否する。識別子がないAWIも、作業契約を解決できる場合は、同じ作業契約で保存される内容（起草の基点のOIDを除く）が一致するときは再登録しない。dry-runでも再登録を省く原稿を警告で示す。\n保存と同時の着手: `--start-processing`は保存した項目をそのままprocessingへ移し、`atk wi start-processing`と同じ所有を書く（調査・実装の基準にする新規のAWIを選定の候補に入れずに押さえる）。冷却期限: `--cooldown-until`と根拠の`--cooldown-reason`、または`--recheck`（本文に`## 再確認の手順`を要する）で保存時に付けられる。手段ごとの効果は`agent-toolkit:manage-wi/references/wi-fields.md`にある。`--hold`はユーザーの保留で、エージェント環境では`--user-instruction`がなければ拒否する。\n優先度: AWIの原稿のfrontmatterに `priority: high`（急ぐ）か `priority: low`（軽微）を書く。省略は `normal` で、付ける条件は`agent-toolkit:manage-wi/references/wi-fields.md`「優先度」にある。\n前提: 本文を`--body-file`または$EDITORで与える。対象リポジトリは省略時にカレントworktreeから解決する。\n復元・後始末: 投入した項目は`atk wi rm`で削除でき、削除後もprivate-notesのGit履歴から復元できる。`--dry-run`の抽出ファイルと出力ファイルは作成主体が検収・受渡しを終えてから回収し、残したファイルはmanaged-tempの7日保持後の自動削除に従う。",
        "epilog": "実行例:\n\n  atk wi add --body-file=<WI原稿の絶対パス>\n  atk wi add --target-repo=~/dotfiles --body-file=<WI原稿の絶対パス>",
    },
    "atk wi verify-merge": {
        "summary": "マージ用WIの完全OIDとCIを確認する",
        "description": (
            "取得済みの先端で必要な検証が通ったか確認する。\n\n"
            "目的: 検証したコミットと取り込むコミットを一致させる。検証していない内容が統合されるのを防ぐ。\n"
            "利用場面: マージ用WIの取り込み直前。\n"
            "対象と出力: 指定した先端の完全OIDのpush・手動CIを確認する。作業ブランチがCI対象外で実行がなければ、取り込み先のpush CIが確認できるか、同等検証の記録があるかで判定する。\n"
            "前提: WIにtarget_repoとmerge_branchを記録し、そのブランチの先端を取得していること。\n"
            "復元・後始末: WIとGitは変更しない。保留されていないマージ用WIでは、CIの失敗・未確認は取り込みを止めない（取り込みの判断はimplementスキルの「マージ用AWIの処理」）。"
        ),
        "epilog": "実行例:\n\n  atk wi verify-merge <WIのファイル名> --head <40桁のSHA>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only\n\n先端のOIDは取り込むブランチを取得してから `git rev-parse <取り込むブランチ>` で確認する。",
    },
    "atk wi wait": {
        "summary": "UWIへの回答または処理可能な新着AWIを待つ",
        "description": "UWIへの回答または処理可能な新着AWIを待つ。\n\n目的: 指定したUWIへの回答、または開始時集合にない対象リポジトリの処理可能なAWIを検知する。\n利用場面: 回答や新着を起床の契機にするとき。起床後はatk wi list --helpの候補取得例で全候補を取り直す。\n対象と出力: 両条件を指定した場合はいずれかの成立で終了する。検知時はtypeとfilenameを含むJSONを標準出力へ書いて0で終了する。時間切れは3、入力エラー（回答を求めない報告を--uwiに指定した場合を含む）は2、内部失敗は1。\n前提: Gitで管理したprivate-notesを使う。--new-sinceには開始時集合のJSONを指定する。\n復元・後始末: 待機自体は項目を編集しない。別ホストの変更は待機中の同期で取り込む。",
        "epilog": "実行例:\n\n  atk wi wait --uwi <WIのファイル名> --timeout 90\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi list": {
        "summary": "エントリを1件1行で一覧表示する",
        "description": "エントリを1件1行で一覧表示する。\n\n目的: 対象リポジトリと状態で限定したキュー項目を、ファイル名、target_repo、状態ラベル、本文冒頭の要約とともに列挙する。\n利用場面: 未処理の項目を把握するとき。処理対象の件数を確認するとき。ユーザーコメント付きのAWIを集めるとき（`--user-comment yes`）。implementで実装を終えた取り込み待ちのAWIを集めるとき（`--merge-branch yes`）。implementでマージ用へ更新しても`source`は由来の記録として元の値のまま残るため、`--source=implement`では取り込み待ちを網羅できない。\n対象と出力: private-notesを読み取り、標準出力へ1件1行で書く。エージェント環境では1行1レコードのJSON Lines、それ以外では形式の省略時にテキストで表示する。エージェント環境の長い出力は生成側が全量を保存して保存先と行数を返す。processingの項目には所有者を出す。JSON Linesでは`owner`（`kind`・`host`・`place`・`status`・`session`・`acquired`・`elapsed_seconds`）、テキストでは行末の`owner=<種類>@<ユーザー>@<ホスト> owner_status=<判定> elapsed=<経過>`である（OSユーザーの記録がない旧版の着手は`<種類>@<ホスト>`）（所有の記録がなければ`owner`はnull、テキストは`owner=未記録`）。種類は`conversation`（対話のセッション）・`delegate`（委譲先）・`lane`（このホストのレーンの所有登録が割り当てた委譲先）・`process_loop`（巡回のスーパーバイザー）・`user`（エージェント環境でない着手）・`legacy`（旧版の着手）で、別の場所の所有者は記録された種類をそのまま出す。場所はホスト名・OSユーザー・OSの種類の組で、同じPCでもOSユーザーが違うかWindowsとWSLなら別の場所とする。判定は`alive`（同じ場所で生存を確かめた）・`other_host`（別の場所の所有で、その場所の照会が判定する）・`unknown`（同じ場所で生死を確かめられない）・`ended`（所有者の終了を確かめた。既定の照会でinboxへ戻る）である。\n前提: --closed-since・--closed-untilで期間を指定すると、既定では同期や所有の照合をせず手元の採否記録だけを読む。日時を確認できない項目は含まない。期間を指定しない場合は、既定では同期の後に所有を照合する。`--skip-pull`は同期と所有の照合を省き、項目や共有履歴を変えずに手元の状態を読む。最新の状態は取り込まない。必ず同期する場合は`--pull`を指定する。\n復元・後始末: 所有者の終了を確かめた処理中の項目はinboxへ戻し、添付`history.md`に経緯を追記する。照会したセッション自身の所有記録も更新することがある。これらの変更はprivate-notesにcommit・pushする。",
        "epilog": (
            "現在の重複確認にはactiveを、過去の存在確認にはallを指定し、本文を比べて一致を確かめる。\n\n実行例:\n\n"
            "  atk wi list --state=active\n  atk wi list --state=all\n  atk wi list --state=all --created-since=2026-12-14\n\n"
            "時差付きの日時で1日分の採用件数を数える（開始を含み、終了を含まない）:\n"
            "  atk wi list --state=adopted --count --closed-since=2026-12-14T00:00:00+09:00 "
            "--closed-until=2026-12-15T00:00:00+09:00\n\n"
            "着手するWIを古い順に選ぶための全候補の取得（初回は1行目で開始時集合を保存する。再判定は2行目で取り直す）:\n\n"
            "  atk wi list --jsonl --state=processable --selection-candidates --target-repo=<対象worktreeの絶対パス> "
            '--target-branch=auto --pull --snapshot-output "<開始時集合JSONの絶対パス>"\n'
            "  atk wi list --jsonl --state=processable --selection-candidates --target-repo=<対象worktreeの絶対パス> "
            "--target-branch=auto --pull\n\n"
            "process-loopの登録全体では次の1回で全系統を取得し、target_repoで分ける。系統の登録がある対象だけ、さらにtarget_branchで分ける。\n"
            "  atk wi list --configured-repos --jsonl --state=processable --selection-candidates --pull\n\n"
            "単体の候補取得ではコミットの比較に使う対象worktreeの絶対パスを指定する。登録済みの系統の選定に渡す場合は、選定先と同じ系統を指定する。\n"
            "終了0を確認し、標準出力だけを候補JSONLとして保存してatk run-script pick-wi-checkの--candidate-fileへ渡す。"
            "選定の入力例はatk run-script pick-wi-check -- --helpを参照する。\n"
            "readyがtrueなら依存などの待ちは解消している。新たな着手の候補はreadyがtrueかつstateがinboxの中から、割当済みを除いて選ぶ。\n"
            "processingは新たに着手させず、現在の担当や再開を確認する。同じ対象内で先行WIを待つ候補はprerequisitesに先行WIを示す。\n"
            "候補がない場合は終了0で理由を標準エラーへ示す。明示した系統が未登録なら非0で理由と次の操作を示す。\n"
            "--new-sinceは開始時集合からの差分の確認に使う。選定時は差分に限定せず、全候補を使う。"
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
        "description": "AWIまたはUWIをprocessingへ移して処理中にする。\n\n目的: inboxのAWIまたはUWIをprocessingへ移し、処理中であることをキュー上へ表す。他の巡回やセッションが同じ項目を重ねて処理しないようにする。エージェントが項目を押さえる唯一の手段で、調査・本文の修正・マージ用への更新・代表へまとめる間もこれで押さえる。\n利用場面: 選定した対象の処理を開始するとき。UWIの回答が是正または元項目での作業を求め、その回答を反映する作業を始めるとき。担当交代の後任や再開したセッションが、処理中の項目の所有を引き継ぐとき。複数件を1回の実行で指定する。\n対象と出力: private-notesのinboxからprocessingへファイルを移動し、frontmatterの`owner`へ着手したホスト・所有者の種類（delegate・process_loop・conversation・user）・セッション・対話のセッションのプロセスを書いてcommit・pushする。所有者のホストで所有者が終わったと確かめた項目を、`atk wi list`・`atk status --pull`・巡回・agents_serverの照会が経緯を添付`history.md`に残してinboxへ戻す（委譲先はagents_serverの登録から消えたとき［保持期限の失効で解放された委譲先のうち、起動元が交代で停止したオーケストレーターを経由して稼働中のスーパーバイザーへ届くものは継続］、対話のセッションは着手時に記録したプロセスの終了を確かめた時）。プロセスの記録がなく生死の分からないセッションだけは、本文と添付の最終commitから24時間で同様に戻す。プロセスの記録がないセッションを除き、長く処理中の項目と判定できない項目は`atk status`の要対応に出る。着手は保存済みの待ち（冷却期限・根拠・再確認の回数）を変えない。processingの項目への実行は、所有を持つセッション（着手したセッションか、委譲元が着手のidを控えているセッション）か所有のセッションIDと同じセッションからだけ受け付け、所有を呼出元へ置き換える。エージェント環境でprocessingの項目を採否・差し戻しできるのは、所有を持つセッションに限る。エージェント環境ではholdの項目（ユーザーの保留）へ着手できず、`--user-instruction`はユーザーが会話で明示に指示したときだけ付ける。`--all`は非エージェント環境でholdの項目も候補にする。エージェント環境では、成功した各項目に正式なユーザーコメント欄または回答欄（スレッド形式のUWIではユーザーの投稿）があれば、欄の種類・保存本文上の1始まりの開始行・`atk wi show <ファイル名> --section ユーザーコメント`または`--section 回答`の読取方法を示す（スレッド形式のUWIの`--section 回答`はユーザーの投稿を時刻付きで並べる）。欄がない項目には追加しない。既読・未読は判定しない。\n前提: ファイル名で指定する対象がinboxにあるか、所有を持つprocessingにあること。\n復元・後始末: `atk wi return-to-inbox`でinboxへ戻す。",
        "epilog": "実行例:\n\n  atk wi start-processing <WIのファイル名>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi hold": {
        "summary": "ユーザーの指示で項目を保留する",
        "description": "ユーザーの指示で項目を保留する。\n\n目的: 項目をholdへ移し、ユーザーが解くまで自動処理の対象から外す。保留はユーザーが置き、ユーザーが解く。\n利用場面: ユーザーが画面か端末で項目を止めるとき。エージェント環境では、ユーザーが会話で明示に「保留して」と指示したときだけ`--user-instruction`を付けて実行する。エージェントは保留を待ちや押さえに使わず、項目を押さえて作業するときは`atk wi start-processing`、先行WIの終了やユーザーの回答を待つときは`atk wi set-dependencies`の依存（回答は事前承認型UWI）、決まった時刻まで待つときは冷却期限（既知の時刻は`--cooldown-until`と`--cooldown-reason`、時刻の分からない外部の出来事は`--recheck`）を使う。手段ごとの効果は`agent-toolkit:manage-wi/references/wi-fields.md`にある。\n対象と出力: private-notesの該当ディレクトリからholdへファイルを移動してcommit・pushする。終了からの移動では旧処理結果を除く。エージェント環境では、成功した各項目に正式なユーザーコメント欄または回答欄（スレッド形式のUWIではユーザーの投稿）があれば、欄の種類・保存本文上の1始まりの開始行・`atk wi show <ファイル名> --section ユーザーコメント`または`--section 回答`の読取方法を示す（スレッド形式のUWIの`--section 回答`はユーザーの投稿を時刻付きで並べる）。欄がない項目には追加しない。既読・未読は判定しない。\n前提: 対象がinboxまたはprocessingにあること。adoptedまたはrejectedから移す場合は`--state`を指定する。エージェント環境（`AI_AGENT`・`CODEX_CI`・`CLAUDECODE`・`CURSOR_AGENT`のいずれかを設定した環境）では`--user-instruction`がなければ移さずに失敗し、代わりの操作を示す。\n復元・後始末: `atk wi unhold`でinboxへ戻す。holdは自動処理からの除外だけを意味し、編集、回答、採用、不採用、削除はinboxと同じ条件で行える。",
        "epilog": "実行例:\n\n  atk wi hold <WIのファイル名>\n  atk wi hold <WIのファイル名> --user-instruction  # ユーザーが会話で保留を指示したときだけ\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi unhold": {
        "summary": "holdの項目をinboxへ戻す",
        "description": "holdの項目をinboxへ戻す。\n\n目的: holdの項目をinboxへ戻し、自動処理の対象へ復帰させる。見直しを終えた項目が保留のまま放置されないようにする。\n利用場面: ユーザーが保留を解くとき。エージェント環境では、ユーザーが会話で明示に解除を指示したときだけ`--user-instruction`を付けて実行する（指定がなければ失敗する）。エージェントはユーザーの保留を解かない。\n対象と出力: private-notesのholdからinboxへファイルを移動してcommit・pushする。エージェント環境では、成功した各項目に正式なユーザーコメント欄または回答欄（スレッド形式のUWIではユーザーの投稿）があれば、欄の種類・保存本文上の1始まりの開始行・`atk wi show <ファイル名> --section ユーザーコメント`または`--section 回答`の読取方法を示す（スレッド形式のUWIの`--section 回答`はユーザーの投稿を時刻付きで並べる）。欄がない項目には追加しない。既読・未読は判定しない。\n前提: 対象がholdにあること。保留元がprocessingであった場合もinboxへ戻る。\n復元・後始末: 再び保留する場合は`atk wi hold`を使う。",
        "epilog": "実行例:\n\n  atk wi unhold <WIのファイル名>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi return-to-inbox": {
        "summary": "processingまたは終了した項目をinboxへ戻す",
        "description": "processingまたは終了した項目をinboxへ戻す。\n\n目的: processing・adopted・rejectedの項目をinboxへ戻し、未処理の状態へ復帰させる。処理をやり直す項目を、終了扱いのまま失わずに再び処理へ回す。\n利用場面: 処理を中断するとき。決まった時刻まで再処理を避けるとき。誤って終了した項目を再処理へ戻すとき（修正するなら戻した後に`atk wi start-processing`で着手する）。\n対象と出力: private-notesの該当ディレクトリからinboxへファイルを移動し、終了からの移動では旧処理結果を除いてcommit・pushする。冷却期限は次のどちらかで付け、期限が来れば通常の候補に戻る。既知の時刻（利用枠の回復時刻、公開の予定日など）は`--cooldown-until <時差付き時刻>`と根拠の`--cooldown-reason`で付ける（根拠なしは非0で終了する）。時刻の分からない外部の出来事（上流の版の公開など）は`--recheck`で付け、ツールが期限を24時間後に、`cooldown_recheck`を待ち直した回数にする（本文に`## 再確認の手順`がなければ非0で終了する）。どちらも省くと保存済みの待ちを変えずに戻し、空文字列の`--cooldown-until ''`で期限・根拠・再確認の回数を外す。processingのAWIへの既知の期限はeditとreturn-to-inboxを合わせて2回まで。3回目は保存せずに拒否する。作業で解ける条件は期限で待たせず、担当を割り当てるか`atk wi set-dependencies`で依存を付ける。手段ごとの効果は`agent-toolkit:manage-wi/references/wi-fields.md`にある。エージェント環境では、成功した各項目に正式なユーザーコメント欄または回答欄（スレッド形式のUWIではユーザーの投稿）があれば、欄の種類・保存本文上の1始まりの開始行・`atk wi show <ファイル名> --section ユーザーコメント`または`--section 回答`の読取方法を示す（スレッド形式のUWIの`--section 回答`はユーザーの投稿を時刻付きで並べる）。欄がない項目には追加しない。既読・未読は判定しない。\n前提: 対象がprocessingにあること。adoptedまたはrejectedから戻す場合は対応する`--state`を指定する。\n復元・後始末: 処理を再開する場合は`atk wi start-processing`を使う。",
        "epilog": "実行例:\n\n  atk wi return-to-inbox <WIのファイル名> --cooldown-until=2026-12-10T09:00+09:00 --cooldown-reason='利用枠の回復時刻が12-10 09:00と画面に出ている'\n  atk wi return-to-inbox <WIのファイル名> --recheck\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi adopt": {
        "summary": "採用として終了し対応結果を記録する",
        "description": "採用として終了し対応結果を記録する。\n\n目的: 対応済みの項目をadoptedへ移して終了し、採否の結果と対応commitの短縮OID・件名を記録する。ユーザーと後続の担当が、どの変更で要求に応えたかを後から確かめられるようにする。\n利用場面: 要求への対応を完了し、対象リポジトリへ反映したとき。引用符・改行・バッククォートを含むメモは`--note-file`でシェルのエスケープを介さず渡す。\n対象と出力: private-notesのinbox・processing・holdのいずれかからadoptedへファイルを移動する。同名の項目が複数の状態にある場合はprocessing、inbox、holdの順に優先する。`--note`または`--note-file`の内容と、`--commit`で指定したcommitの短縮OID・件名を本文末尾の`## 処理結果`節へ追記してcommit・pushする。スレッド形式のUWIでは、`--reply`か`--reply-file`の一言をユーザーへの最後の投稿として残してから閉じる。終了した各項目の保存先を絶対パスで標準出力へ書く。エージェント環境では、成功した各項目に正式なユーザーコメント欄または回答欄（スレッド形式のUWIではユーザーの投稿）があれば、欄の種類・保存本文上の1始まりの開始行・`atk wi show <ファイル名> --section ユーザーコメント`または`--section 回答`の読取方法を示す（スレッド形式のUWIの`--section 回答`はユーザーの投稿を時刻付きで並べる）。欄がない項目には追加しない。既読・未読は判定しない。\n前提: 対象がinbox、processing、holdのいずれかにあること。`--note-file`はUTF-8ファイルの絶対パスで指定する。`--commit`で指定するrevisionと対象リポジトリはローカル作業ツリーで解決できること。\n復元・後始末: 終了した項目はキューの一覧に現れない。取り消す場合は`atk wi return-to-inbox --state=adopted`で再処理へ戻す。連続操作の中間では`--skip-push`でpushを省略し、最後の操作では指定しない。",
        "epilog": '実行例:\n\n  atk wi adopt <WIのファイル名> --note="計画で対応済み"\n  atk wi adopt <WIのファイル名> --commit=abc1234\n\n実値の取得:\n\n  atk wi list --state=all --summary-only',
    },
    "atk wi reject": {
        "summary": "不採用として終了し理由を記録する",
        "description": "不採用として終了し理由を記録する。\n\n目的: 対応しないと確定した項目をrejectedへ移して終了し、理由を記録する。ユーザーと後続の担当が、対応しなかった理由を後から確かめられるようにする。\n利用場面: 要求を採用しないと判断したとき。引用符・改行・バッククォートを含むメモは`--note-file`でシェルのエスケープを介さず渡す。\n対象と出力: private-notesのinbox・processing・holdのいずれかからrejectedへファイルを移動する。同名の項目が複数の状態にある場合はprocessing、inbox、holdの順に優先する。`--note`または`--note-file`の内容を本文末尾の`## 処理結果`節へ追記してcommit・pushする。スレッド形式のUWIでは、`--reply`か`--reply-file`の一言をユーザーへの最後の投稿として残してから閉じる。終了した各項目の保存先を絶対パスで標準出力へ書く。エージェント環境では、成功した各項目に正式なユーザーコメント欄または回答欄（スレッド形式のUWIではユーザーの投稿）があれば、欄の種類・保存本文上の1始まりの開始行・`atk wi show <ファイル名> --section ユーザーコメント`または`--section 回答`の読取方法を示す（スレッド形式のUWIの`--section 回答`はユーザーの投稿を時刻付きで並べる）。欄がない項目には追加しない。既読・未読は判定しない。\n前提: 対象がinbox、processing、holdのいずれかにあること。`--note-file`はUTF-8ファイルの絶対パスで指定する。`--if-inbox`を指定した場合は、pullの後も全対象がinboxにあるときだけ終了する。\n復元・後始末: 終了した項目はキューの一覧に現れない。取り消す場合は`atk wi return-to-inbox --state=rejected`で再処理へ戻す。連続操作の中間では`--skip-push`でpushを省略し、最後の操作では指定しない。",
        "epilog": '実行例:\n\n  atk wi reject <WIのファイル名> --note="現行実装で解消済み"\n\n実値の取得:\n\n  atk wi list --state=all --summary-only',
    },
    "atk wi rm": {
        "summary": "指定項目またはフィルターに一致する項目を削除する",
        "description": "指定項目またはフィルターに一致する項目を削除する。\n\n目的: 指定した項目、または対象リポジトリでフィルターに一致する項目をまとめて削除する。\n利用場面: 自身の誤りで投入した項目を整理するとき。統合先で要求を満たし参照されていない元項目か、検収済みの移管元を除去するとき。引用符・改行・バッククォートを含むメモは`--note-file`でシェルのエスケープを介さず渡す。\n対象と出力: private-notesから対象ファイルを削除してcommit・pushする。人間環境では全状態、エージェント環境ではinboxとholdに加えて、所有を持つセッション（着手したセッションか委譲元が着手のidを控えているセッション）のprocessingの項目を対象にできる（中止や組み替えで自分が押さえた項目の片付け。`--all`はinboxとholdだけ）。`--all`では`wi list`と同じ`--type`、`--status`、`--answered`および`--source`で候補を限定し、確認を求める場合だけ削除の前に一覧表示する。\n前提: 個別削除ではFILENAMEを1件以上、一括削除では`--all`と`--target-repo`を指定する。`--note-file`はUTF-8ファイルの絶対パスで指定する。人間環境でprocessingの項目を削除するには`--force`を指定する。指定がなければ削除を拒否する。エージェント環境では所有を持つprocessingの項目を`--force`なしで削除でき、所有を持たない項目は拒否する。\n復元・後始末: 削除した内容はprivate-notesのGit履歴に残るため、必要な場合はそのcommitから復元する。",
        "epilog": "実行例:\n\n  atk wi rm <WIのファイル名>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi edit": {
        "summary": "エントリの本文とメタデータを編集する",
        "description": "エントリの本文とメタデータを編集する。\n\n目的: 既存項目の本文とメタデータを、非対話または$EDITORで編集する。\n利用場面: 投入済みの要求へ情報を補うとき。記述の誤りを直すとき。マージ用AWIのマージ指定を解除するとき。冷却期限を設定または解除するとき。更新原稿を保存前に確かめるとき（`--dry-run`）。\n対象と出力: private-notesの対象ファイルを書き換えてcommit・pushする。書き込み前に確定した本文と保存結果から読み直した本文が一致するかを確かめ、不一致では非0で終了して差異の特定に必要な内容を標準エラーへ書く。エージェントの実行環境から起動した場合は、`## ユーザーコメント`節を編集の対象から外し、保存済みの内容をそのまま残す。例外として`--move-user-comment <整理に使ったコメントのファイル>`を指定した場合は、保存済みのコメントがそのファイルの内容と一致し、全行が本文の`## ユーザー発言の逐語引用`に含まれるときだけコメント節を削除して保存し、満たさないときは保存しない（コメントを本文へ移した後の整理に使う）。\n優先度: AWIの `--body-file` のfrontmatterに `priority: high`・`normal`・`low` のどれかを書く。書かなければ今の値を保つ。\n前提: 対象はinbox・processing・holdのいずれかにあり、編集で保存状態は変わらない。FILENAMEを省略した場合は、inbox配下でファイル名順が最大の項目を$EDITORで開く。非対話の本文編集には`--body-file`を使う。`--cooldown-until`はinbox・processing・holdのAWIへ既知の時刻をタイムゾーン付きISO 8601日時で渡して期限を設定し、根拠の`--cooldown-reason`を必須とする。`--recheck`は時刻の分からない外部の出来事を待つ再確認の期限（24時間後）を付けて待ち直した回数を1増やし、本文に`## 再確認の手順`を要する。作業で解ける条件は担当の割り当てか依存で表す。手段ごとの効果は`agent-toolkit:manage-wi/references/wi-fields.md`にある。空文字列の`--cooldown-until`で期限・根拠・再確認の回数を解除する。processingのAWIへの既知の期限はeditとreturn-to-inboxを合わせて2回まで。3回目は保存せずに拒否する。ユーザーが期限を解除すると見送りの回数も消える。UWIへの期限の指定は拒否し、保存済みの期限は空文字列で解除できる。本文frontmatterからの同キーの変更は受理しない。`--append`は`--body-file`の本文を追記する。AWIの追記原稿の先頭にfrontmatterがあるときは、`merge_branch`・`merge_ci_workflow`・`merge_local_verification`だけを受け付け、本文には含めずに保存する。旧形式のUWIへの追記は経過節（`## 経過`）へ入り、スレッド形式のUWIへの追記はエージェントの返事の投稿になる。AWIの経緯（`## 経緯: <主題>`・見送り・延期・着手の解放の節）は添付に保存し、`## 追記:`の節は本文に残し、`atk wi show <WI> --history`で読める。観測の再開記録は`atk wi record-observation`で保存し、追記では受け付けない。AWIへの追記が本文の既存のH2（処理結果・経緯・追記を除く）と同じ見出しで始まるときは保存せず、`## 追記:`の見出しか本文の置換へ案内する。エージェントの実行環境から起動した場合、本文へ`## ユーザーコメント`節を含めると編集を拒否する。マージ用への更新（`merge_branch`を持つ本文への置換）では形式を検査する。取り込みの可否は`atk wi verify-merge`で確認する。`--detail`による詳細化の保存ではfrontmatterへ`detailed: true`を付ける。--appendによる追記は拒否しない。`--dry-run`はFILENAMEと`--body-file`による本文置換を保存と同じ取り込みと検証にかけ、成立したらキューへ保存せず、検証済み入力原稿のH1から最初のフェンス外H2直前までを原文のまま標準出力とmanaged-tempへ出力する。入力パス・冒頭保存先・文字数を返し、差分なしでも抽出する。`--opening-output`がないときの冒頭は`出力保存先:`と同じディレクトリの`draft-opening.md`に置く。その実行の標準出力の全体をmanaged-tempへ保存し、最後の行の`出力保存先:`で絶対パスを示す（保存先の行自体は含めない）。検証・抽出保存・出力保存の失敗は非0で終了する。抽出と出力の回収は作成主体が検収・受渡しを終えた後に行い、残したファイルは7日保持後の自動削除に従う。他の拒否では保存と同じ終了コード、理由および次の操作を返す。`--append`と併用した`--dry-run`は、更新同期をせず手元の現在の本文に対し、保存と同じ挿入位置・対象・種別・状態・形式を検査し、追記原稿の絶対パスと実際に挿入される追記本文を標準出力へ示す（冒頭抽出と`--opening-output`は使わない）。本保存は従来どおり更新同期の後の現在の本文を検査して追記する。未pushのcommitの送信、対象ファイルの書き換えやcommit・pushはせず、private-notesとremoteを変えない。AWIでは、本文全体（逐語引用の節・引用・コードブロックを除く）から、判断を処理工程へ回す言い回しや見出しに一致する行を、保存と`--dry-run`のどちらでも`情報:`の行で先送りの候補として行番号と一致した語句つきで標準出力へ示す。候補は投入前レビューが判定する材料であり、成否と終了コードを変えない。エージェントの実行環境からAWIへ`## 追記:`で始まるH2を含む追記か本文の置換（マージ用への更新と`--detail`を除く）を保存・`--dry-run`したときは、要件の意味を変えたなら別の担当の検収が要ることを`情報:`の行で示す。この案内も成否と終了コードを変えない。\n復元・後始末: 編集前の内容はprivate-notesのGit履歴に残る。",
        "epilog": "実行例:\n\n  atk wi edit <WIのファイル名> --body-file=<WI原稿の絶対パス>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi record-observation": {
        "summary": "反映後の観測の再開記録を保存する",
        "description": "反映後の観測の再開記録を保存する。\n\n目的: 公開後の確認だけが残るAWIを、後の担当が観測から再開できるようにする。\n利用場面: 延期adoptの統合の前。観測先への反映を確かめたとき。観測の時刻や期限が変わったとき。観測で未達が分かり、再実装へ戻すとき。\n対象と出力: 値をAWIのfrontmatterの`observation`へ保存し、本文の`## 反映後の観測の再開記録`を値から作った表示に置き換えてcommit・pushする。前の表示は添付（history.md）に残る。再開の判定と画面の表示は値だけを読み、本文の書き方に左右されない。\n前提: 対象はinbox・processing・holdのAWIであること。初回は`--commit`・`--remaining-file`・`--earliest`・`--deadline`・`--plan`を指定する。2回目からは変わった値だけを指定し、ほかは前の値を保つ。`--commit`を変えると前の反映と待機の記録を外す。`--resume=reimplement`では`--remaining-file`へ観測commit・未達条件・操作・実結果・証拠の所在を書く。\n復元・後始末: 前の値はprivate-notesのGit履歴に残る。",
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
        "epilog": "実行例:\n\n  atk wi reply <UWIのファイル名> --body-file=<返事の絶対パス>\n  atk wi reply <UWIのファイル名> --question-file=<聞き直しのJSONの絶対パス>\n\n実値の取得:\n\n  atk wi list --type=uwi --summary-only",
    },
    "atk wi commit": {
        "summary": "外部編集後の未コミット変更を確定してpushする",
        "description": "外部編集後の未コミット変更を確定してpushする。\n\n目的: 外部のエディターなどで直接編集したprivate-notesの未コミット変更を確定し、pushする。\n利用場面: `atk`以外の手段でキューのファイルや保存済みの処理対象WI一覧を編集した後。push待ちのローカルcommitを送信するとき。\n対象と出力: private-notesの作業ツリーの変更をcommitしてpushする。差分がない場合も滞留しているcommitをpushする。\n前提: private-notesがrebaseの途中でないこと。\n復元・後始末: commitの後の取り消しはprivate-notesのGit履歴から行う。",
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
        "description": "CI失敗を1回確認して新規AWIを投入する。\n\n目的: 常駐監視と共有するCI収集・重複除外・本文生成・保存を1回実行する。CIの失敗を見落とさず、重複なくAWIとして処理へ回す。\n利用場面: process-loopの定期の仕事や、エージェントがprocess-wiの実行途中などにCI失敗を確認するとき。\n対象と出力: --configured-reposでは巡回対象をまとめて確認し、対象ごとに結果を示す。一部でも失敗したら終了コードは非0。単体は--target-repoのローカル作業ツリー、未指定時は現在の作業ツリーを対象とする。GitHubのワークフローとイベント別の直近完了run、GitLabの最新pipelineと有効なPipeline Scheduleを確認し、GitLabでは、元と宛先がどちらも保護ブランチのMR（openのものと、直近7日以内にmergeしたもの）の最新pipelineで失敗したallow_failureのジョブも確認し（同じMRの同じジョブは、AWIを終えた後も含めて1回だけ登録する）、未投入の失敗をsource=alert-monitor・alert_keys付きのAWIへ保存する。GitHubでは、Issue・PRの取り込みを有効にした登録（`atk config repos`の`github_issues`）に限り、続けてIssue・PRも取り込む。--configured-reposでは最後に、同じホストの`atk serve`が保存した推定費用の結果（`serve/session-costs.json`）から単価表に無いモデルを集め、モデルごとに1件だけ単価の追加を求めるAWIをdotfiles宛てに保存する（alert_keysは`model-price:<モデル名>`）。dotfilesの登録が`edit=allow`でないとき、保存結果が無いか現行の単価表で算出したものでないときは保存せず、成功行に理由を書く。CIの確認と、取り込みを有効にした登録の取り込みは、呼び出しごとに毎回行う。ただし共有の公開担当（`atk config repos`の`publisher`）が別の場所のリポジトリは、どちらの指定でもCIの確認と取り込みを行わず、成功行に担当を書く。--configured-reposの単価表に無いモデルの監視と公開投稿の照合は、公開担当の記録の最初の場所（記録がなければこの場所）だけが行う。成功行へ投入件数を書き、0件を含め終了コード0で終わる。CIの全体・一部の取得失敗は理由と投入件数を分けて示し、Issue・PRの取り込みの失敗は取り込みの成功行を出さずに理由を示し、どちらも終了コード1で終わる。対象・引数の不正は終了コード2、保存失敗は非0で終わる。\n前提: private-notes、対象のorigin、追跡先またはorigin/HEADとforgeの認証が有効であること。\n復元・後始末: 実行後に終了する。保存したAWIは通常のキュー操作で扱う。process-loop・process-wi・Dependabot監査は起動せず、呼び出す時機は各環境が選ぶ。",
        "epilog": "実行例:\n\n  atk wi check-alerts\n  atk wi check-alerts --configured-repos\n  atk wi check-alerts --target-repo <リポジトリの絶対パス> --forge github",
    },
    "atk wi process-loop": {
        "summary": "process-loopのスーパーバイザーを起動し、稼働を照会し、オーケストレーターへ伝える",
        "description": "process-loopのスーパーバイザーを起動し、稼働を照会し、オーケストレーターへ伝える。\n\n目的: LLMのオーケストレーターのセッションをスーパーバイザーが起動・起こし・交代・停止し、WI処理を常駐して進める。\n利用場面: スーパーバイザーを起動するとき（run）、稼働を確かめるとき（status）、次のリリースに入るAWIや処理量・滞留・レーン・負荷の集計を読むとき（snapshot）、/interveneからオーケストレーターへ伝えるとき（tell）、オーケストレーターが交代を求めるとき（handoff）、オーケストレーターがatkの操作をスーパーバイザーのセッションIDで行うとき（exec）、オーケストレーターが判断を記録するとき（judgment）、点検報告をprocess-loop画面の概要に表示するとき（judgment report）、オーケストレーターが効率の点検の実施を記録するとき（periodic-done）、自ホストのdotfilesの更新候補を確認するとき（dotfiles-candidate）、止めるとき（stop）。\n対象と出力: 各サブコマンドを参照する。\n前提: 同じOSアカウントの状態ディレクトリ`process-loop/supervisor/`を使う。\n復元・後始末: 各サブコマンドを参照する。",
        "epilog": "実行例:\n\n  atk wi process-loop run\n  atk wi process-loop status\n  atk wi process-loop logs\n"
        "  atk wi process-loop snapshot",
    },
    "atk wi process-loop run": {
        "summary": "process-loopのスーパーバイザーを前景で起動する",
        "description": "process-loopのスーパーバイザーを前景で起動する。\n\n目的: オーケストレーターのセッションを起動し、担当のturn終了などの契機で起こし、交代と停止を制御する。\n利用場面: WI処理を常駐して進めるとき。\n対象と出力: 状態ディレクトリの`process-loop/supervisor/`に`run.lock`、稼働の記録`runner.json`、配送の読み位置とオーケストレーターのセッションIDの記録`state.json`（歴代のオーケストレーターの一覧を含む）を書く。オーケストレーターをagents_serverの委譲先として起動し、担当とオーケストレーターのturn終了・`tell`の伝言・リリースの便の締切・定期の仕事の結果を、オーケストレーターのturnの区切りで1通にまとめて送る。定期の仕事のうち、自ホストのdotfilesの更新、CI失敗とIssue・PRの確認、公開待ちと放置されたレーンの点検、キューの再判定、画面への点検報告（前回からの変化の確認）は30分、ログ点検は3時間、GLATasksの取り込みは6時間、追従一覧の確認は24時間ごとにスーパーバイザーがコマンドで進め、判断か処置が要る時だけ出力を渡す。効率の点検は24時間ごとに期日を渡す。オーケストレーターが止まったとき、`handoff`で交代を求めたとき、配布物が更新されたとき、コンテキスト使用量が上限を超えたときは後任を起動する。スーパーバイザーと、スーパーバイザーが起動するagents_serverは、update-dotfilesが作るローカル導入用marketplace（`.local-plugin-marketplace/.claude-plugin/marketplace.json`）のagent-toolkitの`source`が指す公開中の配布物で動く。作業ツリーから起動したときは公開中の配布物で起動し直し、`source`が別の配布物へ変わったときだけ自分を起動し直す（作業ツリーの変化では起動し直さない）。ローカル導入用marketplaceがないか`source`を読めない時と`--launched-code`を指定したときは、起動したコードのまま動き、その配布物の世代が変わったら自分を起動し直す。`stop`かシグナル（SIGTERM・SIGINT）で終了コード0で終わる。オーケストレーターの停止・起動失敗が1時間に3回に達すると、スーパーバイザーは終了せず、30分休んでから再試行する。休止だけでは通知せず、`status`が理由と再開予定を示す。起動失敗など、スーパーバイザーが追跡する失敗が同じ理由で30分続く場合は、Web Pushで一度知らせる。子のatkとagents_serverが使う管理領域は、最初の起動で`state.json`に記録した領域に固定し、公開中の配布物へ移った後も変えない。\nLinuxでは設定`process_loop_service`を`true`にすると（`atk config set process_loop_service true`か`atk serve`の設定画面）、systemdのユーザーサービス`atk-process-loop.service`として常駐し、異常終了とPCの再起動の後も自動で起動する。\n前提: 同じOSアカウントで1つだけ動く。2つ目の起動は稼働中のPIDを示して終了コード0で戻る。\n復元・後始末: 終了時に`run.lock`を放す。",
        "epilog": "実行例:\n\n  atk wi process-loop run\n  agent-toolkit/scripts/atk wi process-loop run --launched-code  # 作業ツリーのコードのまま試走する",
    },
    "atk wi process-loop status": {
        "summary": "process-loopのスーパーバイザーの稼働と採用件数を表示する",
        "description": "process-loopのスーパーバイザーの稼働と採用件数を表示する。\n\n目的: スーパーバイザー（`atk wi process-loop run`）が動いているかと、今のオーケストレーター、処理量の目標と比べる採用件数を確かめる。\n利用場面: 稼働を確認するとき。オーケストレーターと監査役が処理量を目標と比べるとき。\n対象と出力: `run.lock`の保持者（`runner.json`のプロセス）が生きていれば稼働中と`<ユーザー>@<ホスト>`・PIDを、いなければこのホストでは停止と書く。手元の稼働によらず、設定`remote_hosts`の各接続先へatk serveのprocess-loop画面と同じ判定で稼働を単発SSHで照会し（各接続先数秒まで）、場所ごとに稼働中・停止・応答なしを書く。場所の名前は相手が名乗った`<ユーザー>@<ホスト>`で、そのまま`tell --to`に渡せる。SSHの別名で登録した場所には接続先も添え、応答しない接続先は`remote_hosts`の値で書く。起動の案内は、どの場所でも停止していると確かめたときだけ出す。`--local`は`remote_hosts`へ接続せず、このホストの記録だけを示す。Linuxではサービス`atk-process-loop.service`の有効・稼働の状態（未設定ならその旨）、今のオーケストレーターのセッションIDと世代、スーパーバイザーのセッションID（担当・レーン・WIのリースの所有者）、スーパーバイザーが止まった理由（あれば）、記録の場所も書く。process-loop画面と同じ定義で、手元のprivate-notesの履歴から数えた直近3時間と30分の採用件数（マージ用AWIを除く値と含めた値）と、処理量の判定（目標の60件と、3時間より前から処理できたのに残る通常のAWIの積み残し）も書く（読めない値は「未確認」）。巡回の対象として登録したリポジトリと系統ごとに、WIの区分（未割当・再開・一括着手可・先行の処理待ち・レーンに割り当て済み・他のセッションが処理中・公開担当の取り込み待ち）の件数とレーン数（「使用中N/上限M（担当が動作中・担当停止・回収待ち）」。使用中は`atk lane create`が空き番号を探す時に使用中とする割当、上限は作成と同じ値）を、`atk status`・`snapshot`・`candidates`と同じ形で書く（atk serveのWI一覧とprocess-loop画面は、未着手・待ち・処理中の3つにまとめた件数を示す）。 未割当のマージ用AWIの件数・最古・経過も書く。経過は巡回が初めて未割当を観測した時点から数える。`--json`はprocess-loop画面と同じ集計（`--at`の時刻。`--previous`は旧版との互換のために受け取り、使わない）と、`--at`を付けない時のリポジトリと系統ごとの`repositories`（区分とレーン数の要約`summary`、atk serveの画面と同じ3つの件数`counts`、レーンの使用中・上限・内訳`lanes`、識別子`repo`・`branch`・`short_name`）と、場所ごとの稼働`places`（`place`、このホストかを示す`local`、`running`・`stopped`・`unanswered`のどれかの`state`、別の場所には接続先の`remote_host`）をJSONで書く。スーパーバイザーと別のホストで動く`atk serve`は、SSH先のヘルパー経由で`--json --local`を読む。ファイルは変更しない。\n前提: スーパーバイザーと同じ状態ディレクトリを使う。採用件数は同期（pull）せずに手元の履歴から数える。\n復元・後始末: 変更がないため不要。",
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
        "description": "process-loopの処理量・滞留・次のリリースに入るAWI・レーン・負荷を集計する。\n\n目的: 監査役・/intervene・オーケストレーターが、オーケストレーターのセッションを読む前に客観的な成果と停滞の事実を把握する。\n利用場面: 監査・継続監視の開始時、または定期の仕事で処理量と滞留を確かめるとき。\n対象と出力: このホストでのスーパーバイザーの稼働とホスト名・最終起こし経過時間・未達積残（配送保留を除く）・確証待ちの配送と項目、直近30分と3時間の採用件数（全件およびマージ用AWIを除く件数）・新規件数・交代回数、次のリリースに入る採用済みAWI（origin/developだけに対応commitがあるもの）のファイル名と表題、キューのマージ用・hold・cooldown・未回答UWI件数、リポジトリと系統ごとのWIの区分（未割当・再開・一括着手可・先行の処理待ち・レーンに割り当て済み・他のセッションが処理中・公開担当の取り込み待ち）の件数とレーン数（「使用中N/上限M（担当が動作中・担当停止・回収待ち）」。使用中は`atk lane create`が空き番号を探す時に使用中とする割当、上限は作成と同じ値）、このスーパーバイザーの稼働中レーンと直近3時間に統合したレーンごとの経過時間・直近報告・段階（起動・plan_ready・integration_ready・integrated）の時刻と隣り合う段階の所要・統合準備から統合（未統合なら現在）までの待ち・統合準備・統合時検証とその失敗・実行レビューの回数（記録にない値は「未記録」）、検証枠の混雑とCPU負荷を出力する。`--json`で機械可読なJSONを返す。ファイルは変更しない。\n前提: スーパーバイザーと同じ状態ディレクトリとprivate-notesを読む。\n復元・後始末: 読み取り専用のため不要。",
        "epilog": "実行例:\n\n  atk wi process-loop snapshot\n  atk wi process-loop snapshot --json",
    },
    "atk wi process-loop candidates": {
        "summary": "process-loopの未割当の選定候補を、前回の判断とともに1件1行で出す",
        "description": "process-loopの未割当の選定候補を、前回の判断とともに1件1行で出す。\n\n目的: オーケストレーターが、交代の後も仕分けをやり直さず、古いものを含む候補から割り当てるWIを選ぶ。\n利用場面: オーケストレーターがキューを再判定するとき、レーンへ割り当てるWIを選ぶとき。\n対象と出力: 巡回の対象として登録したリポジトリと系統ごとに、見出しへWIの区分（未割当・再開・一括着手可・先行の処理待ち・レーンに割り当て済み・他のセッションが処理中・公開担当の取り込み待ち）の件数を`atk status`などと同じ形で示し、まだ割り当てていない区分（未割当・再開・一括着手可・先行の処理待ち）の候補を`priority`の`high`・`normal`・`low`の順に、同じ優先度では古い順で出し、`high`と`low`はその語を付けて示す。1行に、ファイル名、登録からの日数、区別（UWI、マージ用、処理中から再開を待つもの、先行も未着手で1組で割り当てれば始められる「一括着手可」、先行が処理中の「先行の処理待ち」）、表題、印、前回の判断と時刻を載せる。印は、判断の記録がない〔新〕、判断の後に本文か区別が変わった〔変〕、どちらも変わっていない〔済〕の3つで、区別を変えないfrontmatterの変更は数えない。オーケストレーターのセッションで最初の表と、他のセッションからの表では、区別のない〔済〕のうち古い方から10件を超える分の表題を省き、同じ判断のWIを1行にまとめる。同じオーケストレーターの2回目からの表では、〔新〕〔変〕、区別が前の表から変わったもの、古い方から10件の〔済〕だけを出し、変わらない候補は件数を示す。`--all`は全件を表題付きで出す。レーンに割り当て済み・公開担当の取り込み待ちのWIは見出しの件数だけ、他のセッションが処理中のWIは件数とファイル名を示す。対象の一部でも取得できなければ失敗する。オーケストレーターのセッションから実行すると、表に出した時点の本文のダイジェストを状態ディレクトリの`selection.json`へ控え、候補でなくなったWIの判断を消す。\n前提: スーパーバイザーと同じ状態ディレクトリとprivate-notesを読む。`--pull`で取得してから表示する。\n復元・後始末: 不要。",
        "epilog": "実行例:\n\n  atk wi process-loop candidates --pull\n  atk wi process-loop candidates --all",
    },
    "atk wi process-loop tell": {
        "summary": "オーケストレーターへユーザーの指示か事実の連絡を伝える",
        "description": "オーケストレーターへユーザーの指示か、送り手の注記・依頼を伝える。\n\n目的: /interveneのセッションで受けたユーザーの指示と、送り手の事実の連絡・依頼を、どのホストで動くprocess-loopにも、スーパーバイザーの次の起こしでオーケストレーターへ渡す。\n利用場面: /interveneのセッションからオーケストレーターへ依頼するとき、WIへの追記や記録の所在などの事実と送り手自身の依頼を伝えるとき（`--note`だけ）、伝言の配達を確かめるとき（`--status`）。\n対象と出力: 伝言を1件1ファイルでprivate-notesの共有の受付`process-loop/messages/`へ書いてcommitとpushをし、伝言のID（`msg-<名前>`、取り消しは`release-<名前>`）と配達の確かめ方を示す。稼働中のスーパーバイザーはどの場所でも受付を取得し、配達の印`process-loop/marks/<名前>/`をpushして、オーケストレーターのturnの区切りで届ける。1回限りの伝言は、push済みの履歴で最初の印のスーパーバイザーだけが届けるので、1か所へ一度だけ届く。`--keep`の指示は、動いている全部の場所へ1回ずつ届き、後から動かし始めた場所にも、取り消されていなければ最初の取得で届く。`--to <ホスト>`か`--to <ユーザー>@<ホスト>`は届ける場所を、`atk wi process-loop status`が示す名前で指定する（`--keep`ではその場所だけへ届く）。別の場所が宛先なら、伝言を保存した後に設定`remote_hosts`の接続先へ照会し（各接続先数秒まで）、宛先の場所とその稼働（稼働中・停止・応答なし）を示す。応答しない場所は名前を確かめられず、`status`も`remote_hosts`の値で示すため、それがSSHの別名なら実際の`<ユーザー>@<ホスト名>`を渡す。当たる場所を確かめられなければ、伝言を受け付けたまま、確かめた場所の名前を並べて警告する（終了コード0）。取り消しと置き換えは対象が届いた場所へ届き、`--to`を受け付けない。本文は「ユーザーの指示（/intervene経由）」の見出し（`--said-at`の時刻を添える）で、`--note`の注記は「送り手の注記・依頼（ユーザーの指示ではない。依頼の採否はオーケストレーターが決める）」の見出しで届く。本文を省いた注記だけの伝言はその見出しだけで届き、`--keep`・`--said-at`・`--replace`を受け付けない。`--keep`の指示は届いた後、オーケストレーターの作業契約`contract.md`の「有効なユーザーの指示」の節に残り、取り消すまですべての後任へ渡る。エージェントは`--keep`に外す条件を`--until`で添える（無ければ終了コード2で拒否する）。条件は契約の指示に並び、成立したらオーケストレーターが外す。注記は契約に残さない。`--release <ID>`は未配達の伝言を取り下げの印で配達させず、配達済みの伝言は「取り消した」の知らせを送り、契約の節からも外す。エージェントは取り消しの理由を`--note`で渡す（無ければ終了コード2で拒否する）。理由は知らせに載り、ユーザーが指示を撤回した取り消しと、規範へ反映したので残す指定を外した取り消しを、オーケストレーターが区別する。`--replace <ID>`は取り消しと新しい伝言を1回で行い、契約の節の同じ項目を書き換える。存在しないIDと取り消し済みのIDは終了コード2で拒否し、何も書かない。`--status <ID>`はprivate-notesを取得し、届いた場所すべての配達の印（`<ユーザー>@<ホスト>`、スーパーバイザーのセッションID、時刻）か、取り下げか、未配達（届く場所が決まっていれば宛先も）を示す。配達の印が付く前に取り消したか置き換えた伝言は、その旨（置き換えなら代わりに届く伝言のID）を示し、確かめ直しは要らない。その取り消しの知らせも、配達を待つ必要が無いと示す。`--wait <秒数>`を併せると、配達の印か取り下げが付くまで、未送信のcommitをpushしない取得だけの照会を間隔を置いて繰り返し、入口から指定秒数以内に終えた照会で判定する。結果は出力1行目の語と終了コードで分ける: `結果: 配達の印あり`（0）、`結果: 上限まで未配達`（3。確認できる履歴を確かめたうえで印が無い。最後に確かめた時刻を添える）、`結果: 取り下げ`（4。配達の印が付く前に取り消したか置き換えた。上限まで待たない）、`結果: 取り消し済み`（0。取り消しの知らせで、対象がどこにも届いていない。上限まで待たない）、`結果: 確認不能`（5。同期に失敗したか、private-notesを読めないか、確認できる履歴を確かめられないか、上限までに照会を1回も終えられず、印の有無を判定できない）。動いている全部の場所へ届く伝言（`--to`のない`--keep`と、その取り消し・置き換え）でも、最初の1か所の印で待つのを終える。残りの場所に届いたかは、`atk wi process-loop status`で動いている場所を確かめ、`--status <ID>`で照会し直す。待つ照会で保存先に伝言が無いと確認できた場合は終了コード2を返す。どこでもスーパーバイザーが止まっていれば未配達のまま残り、次に起動したスーパーバイザーが届ける。private-notesにremoteがないかpushできなかったときは、他のホストへ届かないことを警告し、終了コード0で戻る。委譲先（オーケストレーター・担当）のセッションからの実行は終了コード2で拒否する。ただし、今のオーケストレーターが行う理由付きの`--release`は受け付ける。\n前提: ユーザーが起動したセッションから、単発の指示は逐語で渡す。エージェントが継続指示（`--keep`）を仲介する場合は、新規でも置き換えでも「要約」と明記し、対象・行動・適用期間・判断条件を本文だけで判断できるように書く。必要な外部情報は送り手が確認し、解除条件は`--until`に分ける。送り手独自の判断と依頼は注記へ入れ、ユーザーに尋ねずに送る。\n復元・後始末: 送った伝言は`--release`で取り消し、`--replace`で置き換える。",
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
    "atk wi process-loop exec": {
        "summary": "オーケストレーターのatkの操作をスーパーバイザーのセッションIDで実行する（互換の入口）",
        "description": "オーケストレーターのatkの操作をスーパーバイザーのセッションIDで実行する。\n\n目的: 担当・レーン・WIの所有をスーパーバイザーのセッションIDにそろえ、オーケストレーターが交代しても所有を失わないようにする。\n利用場面: 通常は使わない。オーケストレーターのセッションから呼んだatkは、atk wi process-loop自身を除いて入口でスーパーバイザーのセッションIDへ切り替わるため、このコマンドを付けなくても同じ結果になる。以前の手順の呼び出しを受け付けるために残す。\n対象と出力: `--`の後の引数でatkをスーパーバイザーのセッションIDを呼出元にして実行し、その出力と終了コードをそのまま返す。オーケストレーターのセッション以外からの実行は終了コード2で拒否する。\n前提: オーケストレーターのセッションから使う。\n復元・後始末: 実行した操作に従う。",
        "epilog": "実行例:\n\n  atk wi process-loop exec -- agents start --arguments-file <起動引数の絶対パス>\n  atk wi process-loop exec -- lane create --repo <リポジトリ> --base-branch develop --lane lane-01 --selection-file <選定YAML>",
    },
    "atk wi process-loop judgment": {
        "summary": "画面の概要に点検報告を残す、または段取りと選定の判断を記録・取消する",
        "description": "現在のオーケストレーターが、その場所の段取りと、割り当てなかったWIごとの判断を記録する。reportでは画面の概要に点検報告を記録する。通知UWIは作らない。\n\n目的: オーケストレーターの判断をprocess-loop画面でユーザーが読めるようにし、その場所の段取りを交代の理由によらず後任へ渡す。\n利用場面: その場所だけの段取り（レーンを増やさない理由、枠待ち、起動の順番など）を決めたとき（lane-reason）、選定の候補を割り当てなかったとき（selection）。1件のWIに結び付く判断はそのWIへ追記し、複数のWIやレーンに及ぶ指示はAWIの先行適用へ書く。\n対象と出力: reportは同じセッション・点検秒で置き換え、直近20件を残す（--clear不可）。次のリリースのWI一覧を自動で添え、点検報告の実施時刻も記録する。`lane-reason`は、process-loopの状態ディレクトリの`judgment.json`へ300文字以内の本文で1件だけ書き、書くたびに置き換え、記録時点のレーン一覧も残す。スーパーバイザーが後任を起動するときに作業契約`contract.md`の「この場所の段取り」の節へ載せ、process-loop画面の「指示」タブにも出す。`selection`は、WIのファイル名をキー、60文字以内で改行のない判断を値とするJSONオブジェクトを`--file`で受け取り、複数件を1回で`selection.json`へ記録する（空の値はその1件を消す）。最後に出した`atk wi process-loop candidates`の表にないWIが1件でもあれば、何も記録しない。判断は次の表に載り、後任の作業契約には載せない。\n前提: 現在のオーケストレーターのセッションから実行する。他のセッションからは失敗し、記録を変えない。\n復元・後始末: `lane-reason`は`--clear`で記録を取り消す。`selection`は、取り消すWIの値を空にした`--file`で消す。",
        "epilog": "実行例:\n\n  atk wi process-loop judgment lane-reason --text 'Claudeの週の利用枠が経過の割合を超えたため、レーンを増やさない（外す条件: 使用率が経過の割合以下）'\n"
        "  atk wi process-loop judgment report --checked-at 2026-12-11T13:00:00+09:00 --file report.md\n"
        "  atk wi process-loop judgment lane-reason --clear\n"
        "  atk wi process-loop judgment selection --file selection.json",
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
        "description": "process-loopのスーパーバイザーとオーケストレーターを止める。\n\n目的: オーケストレーターを区切りで止め、スーパーバイザーも終える。担当とリースは残り、次のrunで続く。\n利用場面: WI処理の常駐を止めるとき。\n対象と出力: 引数なしでは停止の求めを書く。スーパーバイザーはオーケストレーターのturnの区切りか、担当の終了などを待って結果を保留した時に止まる。止まるまでの間は、常駐の側からの新しい`atk lane create`を断り、既存のレーンの続きは通す。このホストのスーパーバイザーが止まっていれば何もせず終了コード0で終わる（別のホストのスーパーバイザーは止めない。止めるには`tell`でオーケストレーターに頼むか、そのホストで`stop`を実行する）。サービスとして常駐させている場合、サービスは有効のまま残り、PCの再起動後に再び起動する。`--drain`は、このホストを終了待ちにする。新しいWIとレーンを受け付けず、着手済みの仕事が統合か受け渡しまで終わり、担当とpushの途中のものがなくなったら止まる。サービスは無効にし、設定`process_loop_service`も`false`にするため、PCの再起動後も起動しない。動いていなければ記録を書かず終了コード2で終わる。残りの担当の数と待っている理由は`status`・`snapshot`と`atk serve`のprocess-loop画面が示す。`--resume`は終了待ちを解除して通常の巡回に戻す（止まり始めた後は終了コード1）。`--drain`と`--resume`は、常駐のオーケストレーターとその担当からは受け付けない。終了待ちの間に引数なしで実行すると、仕上げを待たずに止まる。\n前提: スーパーバイザーと同じ状態ディレクトリを使う。\n復元・後始末: 次の`atk wi process-loop run`で再開する。サービスは`systemctl --user start atk-process-loop.service`か、設定`process_loop_service`の`true`の再保存で再開する。",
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
        "description": "レーン専用資源を準備して割当を登録する。\n\n目的: レーンの専用worktreeとbranchを、リポジトリ・統合先ごとの固定の枠（lane-01〜上限）に作り、割当識別子と割り当てたWIで登録する。レーンの作業を他の作業ツリーから隔離し、使い終えた枠を持ち主のセッションに依らず回収できるようにする。\n利用場面: 初期レーンを起動する前、統合済みレーンを同じ資源で再開するとき、中断したレーンを再開するとき。\n対象と出力: --integration-worktree、または--repo（作業ツリーの最上位）と--base-branchの組に、laneと、割り当てるWIの出所（process-wiは--selection-file、選定YAMLを使わないprocess-loopは--wiの反復）を加えて指定する。同じmerge_branchの未終了WIは全件をまとめて指定する。専用branch・worktree・表示番号display_lane・record_pathをJSONで返す。同じ割当識別子の登録があれば、その資源と成果を再利用する（作ったセッションが終わっていても同じ）。\nWIの状態: 割り当てるWIのうちinboxのものを、作業ツリーの準備より先にprocessingにし、操作したセッションを所有者にする（started_wis）。担当は`atk wi start-processing`で所有を引き継ぐ。冷却期限・別リポジトリの先行・未回答のUWIなどを待つWIは着手せずに割り当てへ残す（not_started_wis）。別のセッションか場所が処理中のWIは割り当てから外して続ける（dropped_wis）。残りがなければ割り当てを変えずに終了2とし、--selection-fileの割当では外すWIが1件でもあれば終了2とする。準備の失敗では、この操作で着手したWIだけをinboxへ戻す。--wiの縮小では、外したWIのうち操作したセッションが所有するものをinboxへ戻す（returned_wis）。\n上限: --selection-fileで一部のWIだけを選んだ場合も、`atk status`と同じく対象リポジトリ・系統の着手可能な候補全体（N件）からレーン数の上限を決める。(N+9)//10を基準とし、最小1、最大は4と論理CPU数の半分（切り捨て）の大きい方とする。自動配分・明示番号・明示パス・再開・番号の付け替えのすべてで上限外の番号には作らない。上限内に空きがなければ、各番号を使う割当を示して終了2とする。上限が下がる前から上限外の番号で稼働中の割当は止めない。\n書き込みの権限: ローカル資源への操作は割当のWIを同一ホストの別のセッションがリース中（processing）なら拒否する。別ホストのリースは通常の--wi縮小でbranchを動かさずに外せ、同一ホストの他のセッションのリースは稼働がない状態で--force（任意の--reason）を付けた--wi縮小に限り外せる（統合途中や新--wiに他のセッションのリースが残る場合は拒否）。--session-idは操作するセッションで、省略すると実行環境から解決する。\n前提: --worktreeを省略すると、同じGitリポジトリの主作業ツリーの.claude/worktrees/process-wi-<番号>（系統を登録したrepositoryではprocess-wi-<統合先ブランチ>-<番号>）を作成先とする。WorktreeCreate hookへ渡す名前も作成先と同じ名前とする。番号を別の割当が使っていれば上限内の空き番号へ作る。--commands-fileはcreate・prepare・deleteをキーとするJSON objectで、値はshellを使わないargv配列。各引数の{repo}・{worktree}・{branch}・{lane}を資源の値へ展開し、repoをcwdとして実行する。--timeoutの正の有限上限（省略600秒）は、固有手順、hook定義にtimeoutがないWorktreeCreate・WorktreeRemove hook、atk lane integrateの最終化操作へ適用する。\n復元・後始末: 失敗時は資源と登録を保持して回復へ使う。使い終えた割当はatk lane deleteで回収する。",
        "epilog": "実行例:\n\n  atk lane create --repo <リポジトリの絶対パス> --base-branch develop --lane lane-01 --selection-file <選定YAMLの絶対パス>",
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
        "description": "使い終えたレーン資源を割当ごとに判定して回収する。\n\n目的: すべての割当の登録を、持ち主のセッションに依らず割当のWIの処理状態とGitの事実で判定し、利用中の資源と未統合の成果を失わずに、不要になった作業ツリーとbranchと登録を片付ける。\n利用場面: 統合を終えた割当の回収、セッションの最後、保持した対象の再回収。\n対象と出力: 全登録（--laneで1割当）を先に判定し、removedとretainedの理由、実体がないため登録だけを回収したmissing、資源を共有する別の登録があるため登録だけを外したdetached、最終化や環境準備が未完了のまま回収したunfinalized（phaseと割当のWI）、切り替えた先で残したbranchのkept_branches、リポジトリごと消えていたため登録だけを外したrepository_gone、result_pathをJSONで返す。--listではすべての登録を読み、削除しない。--laneを省いて--repoを付けると登録外資源（orphan_candidates、回収ではorphans）も扱う。--laneの割当識別子の登録が複数のリポジトリ・統合先にあるときは何も変えずに候補を示し、--repo <統合先worktree>で1件に限定する（同じ統合先に複数あるときは--record <登録の絶対パス>で指す）。未回収がある場合は終了1、入力不正と対象を1件に決められないときは2。\n前提: 登録のrepoからGitを照会し、repoが消えていれば同じGit共通ディレクトリの作業ツリーを使う。リポジトリ・Git共通ディレクトリ・作業ツリーのどれも無いと確かめられ、未処置のWIがない登録は、登録だけを外す。不在を確かめられない時は保持する。割当のWIがprocessing（リース中）なら保持する。終了（解放・完了・失敗）した担当だけが使った作業ツリーに担当のCLIが残っていれば、そのCLIのプロセスを停止してから回収する。実行中・中断・再開予約の担当のCLIと、担当のCLIでないプロセスは停止せず、保持の理由に示す。公開後の観測担当を記録したWI（選定原本では`pick-wi-check --handoff-observation`、選定原本のない最終化済みの割当では本コマンドの--handoff-observation）は割当から外れ、保持の理由にならない。通常の回収では割当の全WIの処置を確かめ、branchの成果が統合先から辿れること（最終化で記録した先端、祖先、treeの完全一致）を確かめた登録は、作業ツリーに残る変更・生成物・中断したGit操作を保持の理由にせず強制的に除去する。最終化の後に、今の採否（adopted・rejected）か、processingからinboxへ差し戻した後に着手し直していないことで残りのWIの処置を確かめた割当も回収するが、未commit・未追跡の変更があれば保持する。割当の全WIの処置（選定の統合状態か統合の記録）を確かめられない割当は、Gitの状態（一部の統合、branchの切替、開始HEADのまま）に依らず環境準備を終えていれば保持し、準備未完了なら作業ツリーに未commit・未追跡の変更がないときだけ回収する。作業ツリーのbranchが登録と異なる場合も、その先端が統合先から辿れれば回収し、切り替えた先のbranchは統合先から辿れupstreamがなく他のworktreeと登録が使っていないときだけ消す。--earlyでは最終化後も変更を検査し、branchの切替や外部の削除手順がある割当は保持する。通常の回収では最終化の未完了は、成果が辿れれば保持の理由にしない。同じworktreeかbranchを別の登録が指すときは保持し、--discardではその登録だけを外してworktreeと共有のbranchを残す。--discardは--laneで指定した割当を不要と確定したときの指定で、未統合の成果も捨てる（割当のWIを同一ホストの別のセッションがリース中なら保持。別ホストのリースのみなら回収できる）。--discardと--forceの回収では、操作したセッションが所有する未処置のWIをinboxへ戻し、returned_wisに示す。不要と確定したときのbranchの先端を登録へ保存し、同じ先端のときだけbranchを消す。どの場合も稼働中の担当、主・統合先のworktree、upstreamを設定したbranch、ロック、別worktreeの内包は保持する。\n復元・後始末: 回収した登録のロック・報告・統合の記録も残さず、統合の記録と報告は回収結果と同じ期限付き領域へ移す。登録のないロックと空の置き場所も消す。部分失敗は登録を保持し、同じ操作で残る処理から続ける。\n試行用worktree: --laneを省いた回収では、atk trial-worktreeで登録した試行も同じ機会に再試行し、結果をtrialsに返す。",
        "epilog": "実行例:\n\n  atk lane delete --lane lane-01\n  atk lane delete --lane lane-01 --repo <統合先worktreeの絶対パス> --discard\n  atk lane delete --list\n  atk lane delete --list --summary --repo <統合先worktreeの絶対パス>\n  atk lane delete --lane lane-01 --handoff-observation <延期adoptのWI>",
    },
    "atk lane recover": {
        "summary": "部分統合済みのレーンを中断して番号を空ける",
        "description": "部分統合済みのレーンを中断して番号を空ける。\n\n目的: 一部のWIを統合・最終化済みで未処置のWIが残る割当について、成果（branch）と所有登録・統合の記録を残したまま作業ツリーだけを外し、上限内の番号を空ける。\n利用場面: レーン数が満枠でCI修正や新しいレーンを先に作る必要があるとき。\n対象と出力: --laneで1割当を指定し（同じ割当識別子が複数のリポジトリ・統合先にあるときは--repo <統合先worktree>で限定する）、元branchとHEADを登録の`recovery`へ記録してから作業ツリーを解放し、recoveredとretainedの理由をJSONで返す。中断した登録は固定作成先を占有しない。`atk lane delete`は、保持の理由（未処置のWIなど）がある間は中断した登録を残し、全WIを処置して成果が統合先に入れば再開を待たずに旧登録と旧branchだけを回収する。保持した登録がある場合は終了1、入力不正は2。\n前提: 割当のWIを同一ホストの別のセッションがリース中でないこと、Git共通ディレクトリの一致、担当と外部プロセスの終了、未commit・未追跡の変更がないこと。中断前に、そのレーンで書き込む担当を止め、計画・再開位置とbranchのHEADを記録しておく。\n復元・後始末: 未処置WIが残るレーンの再開は`atk lane create --integration-worktree <同じ統合先> --lane <同じ割当識別子> --selection-file <同じ選定YAML>`で、上限内の空き番号へ作業ツリーを作り直す（branchのHEADが中断時から変わっていれば拒否する）。途中で失敗した登録は到達点を保持し、同じlane recoverで続ける。",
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
        "区分の意味は`agent-toolkit:exec-review-reviewer/SKILL.md`「主な手順」を参照する。"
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
        "\n標準ラベル（採否の値以外は内容に応じて使う）: "
        f"採否は{_labels(DECISION_LABELS)}、方式の見直しは{_labels(METHOD_REVIEW_LABELS)}、"
        f"対応内容は{_labels((*LEGACY_RESPONSE_LABELS, ACCEPTANCE_RESULT_LABEL, CAUSE_AXES_LABEL))}、"
        f"対応不要理由は{_labels(NO_RESPONSE_REASON_LABELS)}。"
        "詳細は`agent-toolkit:exec-review/references/review-record-response.md`「指摘への応答と採否の書式」を参照する。\n復元・後始末: 判定前の応答は上書きできる。判定後の修正は次の再レビューで前回のレビューHEADとの差分を確かめる。",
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
