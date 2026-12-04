# ruff: noqa: E501

from agent_toolkit._common import skill_modes

CI_REVIEW_TABLE_NAME_FORMAT = "ci-<修正系列の開始時のHEADの7文字以上の一意な短縮OID>.exec-review.tsv"
WI_REVIEW_TABLE_NAME_FORMAT = "wi-<処理開始時点の短縮OID>-<先頭WIのstem>.exec-review.tsv"

WORKFLOW_HELP: dict[str, dict[str, str]] = {
    "atk lane integrate": {
        "summary": "レビュー済みレーンを統合し最終化する",
        "epilog": (
            "実行例:\n\n  atk lane integrate --record <所有登録の絶対パス> --reviewed-head <40桁のSHA> "
            "--manifest <統合入力の絶対パス> "
            "--session-id <担当セッションID> --writer-session <合意済み書込担当のセッションID> "
            "--writer-session <別の合意済み書込担当のセッションID>\n\n"
            "manifestの例（1行目は保存済み計画とWIの採用、2行目は計画なし・WIの採否を延期）:\n\n"
            '  {"plans": [{"name": "<計画ファイル名>", "commands": [], "saved": "<保存済み計画の絶対パス>"}], '
            '"wis": [{"name": "<WIファイル名>", "commands": [["atk", "wi", "adopt", "<WIファイル名>", '
            '"--target-repo", "<対象リポジトリの絶対パス>", "--commit=<レビュー済みHEAD>", "--note=<採用の根拠>"]]}], '
            '"verification": [["<検証コマンド>", "<引数>"]]}\n'
            '  {"plans": [], "wis": [{"name": "<WIファイル名>", "commands": []}], "verification": []}\n\n'
            "実値の取得:\n\n  atk agents list\n\n対象のHEADは受理した実行レビューのレビューHEADを使う。"
        ),
        "description": "レビュー済みレーンを統合し最終化する。\n\n目的: レーンのGit統合と計画保存・WI終了・選定更新を再開可能に実行する。\n利用場面: レーンのレビューと検証が完了したとき。\n対象と出力: --record ABS --reviewed-head OID --manifest ABS --session-id IDを指定する。--target-worktreeと--target-branchは所有登録のrepoとbase_branchが既定で、別の値を指定すると所有登録と一致するか検証する。manifestのplans/wisは{name, commands}の順序付き配列（commandsは最終化argvの配列）、verificationはmerge後の検証argvの配列、verification_recordsは同条件の保存済み成功記録、verification_input_filesは範囲検証が候補外から読むファイルや内側で呼ぶ実行ファイルの絶対パス配列（変化・同定不能なら再実行）、verification_timeoutは正の有限秒数で未指定はCLI側の上限なし。lane_started_atは省略すると所有登録の開始時刻を使う。確定した{{integrated_head_short}}・{{completed_at}}・{{lane_seconds}}と{{expand-file:ABS}}を最終化時に展開し、再開では保存値を使う。工程・HEAD・実行記録JSONを返す。\n前提: 所有登録、cleanなGit状態、レビュー対象HEADとの一致。合意済み書込担当は--writer-sessionへ反復指定する。\n復元・後始末: 分岐時はレーンで最新統合先を通常mergeし、元OIDを保つ。検証後に短い排他で統合先をffする。統合先の前進はtarget_advancedと終了1を返し、現在HEADと--restart-reviewで追加mergeする。競合は成果を保持して解消・commit・レビュー後、現在HEADと--restart-reviewで再開する。検証失敗でも統合先は更新しない。Git統合後は同じ入力で未完了の最終化だけを再開し、そのargvのみの補完には--amend-finalizationを使う。通常統合では履歴書換え対応表を生成しない。",
    },
    "atk run-script": {
        "summary": "登録済みplugin内Pythonスクリプトを実行する",
        "description": "登録済みplugin内Pythonスクリプトを実行する。\n\n目的: agent向け補助スクリプトを現在のagent-toolkit環境で実行する。\n利用場面: skillまたは規範が登録名で補助処理を起動するとき。\n対象と出力: 閉じた登録表のscriptだけを実行し、scriptの終了コードをそのまま返す。エージェント環境では、標準出力と標準エラーのそれぞれが`atk --help`の示す長さを超える場合に全量を保存し、標準出力は`保存先:`・`行数:`、標準エラーは`標準エラー保存先:`・`標準エラー行数:`だけを書く。`session-review-evidence`の`--user-events`は逐語引用の出所ファイルとして渡すため、短い標準出力も保存し、続けて`kind`が`user`の行ごとに`発話: record=<record> line=<line> <本文の冒頭（改行を空白へ置き換えた先頭60文字。切り詰めた場合は末尾に`…`）>`を保存ファイルと同じ順で1行ずつ書く（該当が無ければ`発話: 0件`）。保存先と行数の案内を含む標準出力が49152バイトを超える場合は、全件数と保存順の先頭最大20件、保存ファイルから発話を抽出する方法を返す。`--grep`・`--tool-calls`は長い標準出力を保存した場合だけ、`一致: record=<record> line=<line> kind=<kind> [role=<role>] [tool=<tool>] <本文の冒頭>`を保存順で書く。一致が20件を超える場合は、`一致: 全<N>件`、`内訳:`（kindとrole/tool別の件数）、`記録別:`（件数の多い記録から10記録）の行に続けて先頭20件だけを書き、最後に残り件数と保存先から読む方法を示す。冒頭は改行を空白へ置き換えた先頭160文字で、短縮時は末尾に`…`を付け、該当なしは`一致: 0件`を返す。`--summary-only`と`--fixed-string`は一覧を追加しない。エージェント環境でない場合は両出力をそのまま表示する。\n前提: SCRIPTは公開済みの登録名であること。scriptへ渡す引数は`--`の後へ置く。\n復元・後始末: 対象scriptが定める契約に従う。run-script自身は状態を残さない。",
        "epilog": "実行例:\n\n  atk run-script wi-processing-list-check -- <処理対象WI一覧の絶対パス>",
    },
    "atk run-skill": {
        "summary": "定期実行から任意のスキルを自律モードで1回実行する",
        "description": "定期実行から任意のスキルを自律モードで1回実行する。\n\n目的: cron、systemd timer、Windowsのタスクスケジューラーなど端末を持たない定期実行から、指定した対象リポジトリで指定したスキルを自律モードの最上位セッションとして1回実行する。\n利用場面: ログの点検など、ユーザーが定期的に任せたいスキルをcronの1行から起動するとき。\n対象と出力: `orchestrate_model`の候補列から可用な候補を選び（Claudeは利用可能な統括接続への切替を先に試し、代替がない場合の利用上限の待機はengine別設定に従う）、Claudeは`claude -p`、Codexは`codex exec`で対象リポジトリの作業ツリーのrootから起動する。--work-dirで実行cwdを指定した場合は--target-repoに報告先repo URLも受理する。review-session batch（--args batch agent-toolkit:review-session）はアカウント共通排他・非活動対象の固定・対象別準備・報告同期後の範囲確定を行い、対象0件ではモデルを起動しない。報告先は対象最多のrepo、全対象不明なら実行pluginの配布元とする。セッションは結果を報告用UWIへ保存し、判断が要る対応は事前承認型UWIへ回す。これらのUWIは`source`が`run-skill`、`scope`がスキル名とモードの組（通常起動はスキル名）となり、回答すると同じ対象リポジトリと同じスキルの次回の実行が取り込む。実行ごとに`atk config get state_dir`が示す状態ディレクトリの`run-skill/`へログを1件作成し、採用した候補、Claudeのセッション識別子、セッションの標準出力と標準エラーおよび終了状態を保存する。標準エラーが端末の場合はログ作成直後に絶対パス、取得直後に子の識別子、実行中にassistantの発言とtool呼出の要約を標準エラーへ表示し、同じログに保存する。標準出力だけのリダイレクトでも表示し、端末の無い起動では追加表示しない。思考と生JSON全体は端末に表示しない。正常終了では標準出力へログの絶対パスを含む成功行を1行書き、それ以外は標準エラーへ失敗行と次の操作を書く。\n再開: `atk run-skill --resume <RUN_ID>`で、ログの「実行識別子」を指定する。元の会話・実行ID・報告先・batchの準備範囲・残時間を引き継ぎ、同じログへ追記する。再開時はスキル・対象・cwd・引数・timeoutを変更しない。完了済み実行は再起動しない。\n終了コード: 0は正常終了。1は同じ対象リポジトリと同じスキル・モードの実行が進行中のため起動しなかった場合とセッションを起動できなかった場合。124は`--timeout`を超えたためセッションと子孫を終了させた場合。それ以外の値はセッションの異常終了の終了コード（シグナルによる終了は128＋シグナル番号）と、全候補の可用性判定の失敗で最後の候補が返した終了コード。2は引数と、`orchestrate_model`の設定の書式の誤り。\n前提: 定期実行の環境変数`PATH`に`atk`・`claude`・`codex`の実行ファイルの場所を含めること。\n復元・後始末: 未完了の実行入力とログは保持する。完了済みの再開記録とログは、最終更新から30日経過後の実行開始時に回収する。ロックは実行の終了時に解放する。",
        "epilog": "実行例:\n\n  atk run-skill --target-repo <リポジトリの絶対パス> my-skill\n  atk run-skill --args '対象: web' --timeout 7200 "
        + skill_modes.PROCESS_WI
        + "\n\ncronへ登録する例（標準出力を破棄し、失敗行だけをcronのメール通知へ渡す）:\n\n  PATH=<atkが見つかるPATH>\n  0 3 */3 * * atk run-skill --target-repo <リポジトリの絶対パス> my-skill >/dev/null",
    },
    "atk wi add": {
        "summary": "エントリをinboxへ投入する",
        "description": "エントリをinboxへ投入する。\n\n目的: AWIまたはUWIをinboxへ1件以上投入する。要求を後続の処理担当が処理できるキューへ残し、口頭のまま失われないようにする。\n利用場面: 改善要求、不具合、確認事項を後続のセッションへ引き継ぐとき。投入と同じ入力を副作用なしで検証するとき。\n対象と出力: private-notesリポジトリのinboxへファイルを追加してcommitとpushを行う。書き込み前に確定した本文と保存結果から読み直した本文が一致するかを確かめ、不一致では非0で終了して差異の特定に必要な内容を標準エラーへ書く。`--dry-run`では検証だけを行い、private-notes、remoteおよび対象リポジトリのいずれも変更せず、検証済み原稿のH1から最初のフェンス外H2直前までを原文の改行・空白・末尾空行のまま標準出力とmanaged-tempへ出力し、入力パス・冒頭保存先・文字数を返す。frontmatterと管理用見出しは含めない。複数原稿は全件検証後に入力ごとに返す。その実行の標準出力の全体（冒頭、成功行、先送りの候補などを含む）を複数原稿でも1つのファイルとしてmanaged-tempへ保存し、最後の行の`出力保存先:`で絶対パスを示す（候補が無い時も保存し、保存先の行自体は含めない）。検証・抽出保存・出力保存の失敗は非0で終了する。AWIでは、本文全体（逐語引用の節・引用・コードブロックを除く）から、判断を処理工程へ回す言い回しや見出しに一致する行を、保存と`--dry-run`のどちらでも`情報:`の行で先送りの候補として行番号つきで標準出力へ示す。候補は投入前レビューが判定する材料であり、成否と終了コードを変えない。\n原稿ごとの依存: frontmatterの`key: prevention`を別の原稿の`needs: [prevention]`と本文の`{{key:prevention}}`から参照する。`needs`には保存済みWIのファイル名も指定できる。`--depends-on`は全原稿に共通。dry-runはキーが解決される予定を示す。\n再投入: 原稿の`proposal_id`、または解決できた作業契約の一時領域名とキーの組（`<領域名>/<キー>`）で既存の原稿を識別する。同じ識別子で内容が変わった場合は保存せずに拒否する。識別子がないAWIも、作業契約を解決できる場合は、同じ作業契約で保存される内容（起草の基点のOIDを除く）が一致する時は再登録しない。dry-runでも再登録を省く原稿を警告で示す。\n前提: 本文を`--body-file`または$EDITORで与える。対象リポジトリは省略時にカレントworktreeから解決する。\n復元・後始末: 投入した項目は`atk wi rm`で削除でき、削除後もprivate-notesのGit履歴から復元できる。`--dry-run`の抽出ファイルと出力ファイルは作成主体が検収・受渡しを終えてから回収し、残したファイルはmanaged-tempの7日保持後の自動削除に従う。",
        "epilog": "実行例:\n\n  atk wi add --body-file=<WI原稿の絶対パス>",
    },
    "atk wi verify-merge": {
        "summary": "マージ用WIの完全OIDとCIを確認する",
        "description": (
            "取得済みの先端で必要な検証が通ったか確認する。\n\n"
            "目的: 検証したコミットと取り込むコミットを一致させる。検証していない内容が統合されるのを防ぐ。\n"
            "利用場面: マージ用WIの取り込み直前。\n"
            "対象と出力: 指定した先端の完全OIDのpush・手動CIを確認する。作業ブランチがCI対象外で実行が無ければ、取り込み先のpush CIが確認できるか、同等検証の記録があるかで判定する。\n"
            "前提: WIにtarget_repoとmerge_branchを記録し、そのブランチの先端を取得していること。\n"
            "復元・後始末: WIとGitは変更しない。取り込み先の既知のCI失敗なら、処理中は`atk wi hold --state=processing <ファイル名>`で保留し、holdへの移行を確認する。修正後のベースブランチを作業ブランチへmergeしてpushし、新しい先端で同じ確認に成功してから保留を解く。"
        ),
        "epilog": "実行例:\n\n  atk wi verify-merge <WIのファイル名> --head <40桁のSHA>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only\n\n先端のOIDは取り込むブランチを取得してから `git rev-parse <取り込むブランチ>` で確認する。",
    },
    "atk wi wait": {
        "summary": "UWIへの回答または処理可能な新着AWIを待つ",
        "description": "UWIへの回答または処理可能な新着AWIを待つ。\n\n目的: 指定したUWIへの回答、または開始時集合に無い対象リポジトリの処理可能なAWIを検知する。\n利用場面: エージェントが回答や新規の処理対象を待つとき。\n対象と出力: 両条件を指定した場合はいずれかの成立で終了する。検知時はtypeとfilenameを含むJSONを標準出力へ書いて0で終了する。時間切れは3、入力エラーは2、内部失敗は1。\n前提: Gitで管理したprivate-notesを使う。--new-sinceには開始時集合のJSONを指定する。\n復元・後始末: 待機自体は項目を編集しない。別ホストの変更は待機中の同期で取り込む。",
        "epilog": "実行例:\n\n  atk wi wait --uwi <WIのファイル名> --timeout 90\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi list": {
        "summary": "エントリを1件1行で一覧表示する",
        "description": "エントリを1件1行で一覧表示する。\n\n目的: 対象リポジトリと状態で限定したキュー項目を、ファイル名、target_repo、状態ラベル、本文冒頭の要約とともに列挙する。\n利用場面: 未処理の項目を把握するとき。処理対象の件数を確認するとき。ユーザーコメント付きのAWIを集めるとき（`--user-comment yes`）。\n対象と出力: private-notesを読み取り、標準出力へ1件1行で書く。エージェント環境では1行1レコードのJSON Lines、それ以外では形式の省略時にテキストで表示する。エージェント環境の長い出力は生成側が全量を保存して保存先と行数を返す。ファイルは変更しない。\n前提: 指定が無ければremoteと同期する。同期を避ける場合は`--skip-pull`、必ず同期する場合は`--pull`を指定する。\n復元・後始末: 読み取りだけを行うため不要。",
        "epilog": (
            "現在の重複確認にはactiveを、過去の存在確認にはallを指定し、本文を比べて一致を確かめる。\n\n実行例:\n\n"
            "  atk wi list --state=active\n  atk wi list --state=all\n\n"
            "WI選定の候補取得（1行目は実行の初回で、開始時集合を保存する。取り直しは2行目で、開始時集合を上書きしない）:\n\n"
            "  atk wi list --jsonl --state=processable --selection-candidates --target-repo=<対象worktreeの絶対パス> "
            "--target-branch=auto --pull --snapshot-output <開始時集合JSONの絶対パス>\n"
            "  atk wi list --jsonl --state=processable --selection-candidates --target-repo=<対象worktreeの絶対パス> "
            "--target-branch=auto --pull\n\n"
            "標準出力だけを候補JSONLとして保存し、atk run-script pick-wi-checkの--candidate-fileへ加工せずに渡す。"
            "新着かどうかは開始時集合と比べる（--new-since）。"
        ),
    },
    "atk wi show": {
        "summary": "指定エントリまたは全件の本文を表示する",
        "description": "指定エントリまたは全件の本文を表示する。\n\n目的: ファイル名で指定した項目、または対象範囲の全件の本文をfrontmatterとともに表示する。\n利用場面: 処理を始める前に要求の原文を確認するとき。複数件を1回の実行で取得するとき。\n対象と出力: private-notesを読み取り、標準出力へtarget_repoごとに区切って書く。各項目の見出し行は`### <ファイル名> [<状態>]`とし、`<状態>`へfrontmatterのstateを書く。通常配置はYYYY/MMで、旧配置の読取互換も同じ状態値へ正規化する。UWIでは状態に続けて`/answered`または`/unanswered`を書く。`--summary-only`ではtarget_repoとファイル名・状態の見出しを同じ形式で書き、その次の行へAWIはH1表題、UWIは質問本文の先頭行を省略せずに書き、frontmatterと他の本文を省く。エージェント環境では、FILENAMEを2件以上指定した場合と`--all`を指定した場合は量によらず標準出力を保存して`保存先:`・`行数:`を返す。FILENAMEが1件の場合と`--summary-only`の場合は`atk --help`が示す長さ以下なら直接表示し、超える場合は同じく保存する。長い標準エラーは`標準エラー保存先:`・`標準エラー行数:`で返す。ファイルは変更しない。\n前提: FILENAMEを1件以上指定するか`--all`を指定する。FILENAME指定時は共通WI配置の年月ディレクトリと旧配置を探索し、`--target-repo`を省略した場合は対象リポジトリで限定しない。\n復元・後始末: 読み取りだけを行うため不要。",
        "epilog": "実行例:\n\n  atk wi show <WIのファイル名> --skip-pull\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi grep": {
        "summary": "本文を正規表現か固定文字列で検索して該当行または一致した項目を列挙する",
        "description": "本文を正規表現か固定文字列で検索して該当行または一致した項目を列挙する。\n\n目的: 対象範囲のキュー項目の本文全体をPythonの正規表現か固定文字列で検索し、該当行、または一致した項目の件数・ファイル名・要約を列挙する。\n利用場面: 同じ主題の既存項目を探すとき。特定の識別子を含む項目を洗い出すとき。キュー全体から候補を探すときは`--summary-only`で候補と表題を先に得て、本文は`atk wi show`で読む。\n対象と出力: private-notesを読み取り、標準出力へ書く。出力形式を指定しない場合は該当行ごとの`<ファイル名>:<行番号>:<該当行>`の形式である。`-c`・`--count`は一致した項目ごとに`<ファイル名>:<一致行数>`を書き、値は項目ごとの一致行数で`atk wi list --count`の総件数（整数1つ）とは異なる。`-l`・`--files-with-matches`は一致した項目のファイル名だけを書く。`--summary-only`は一致した項目ごとに`atk wi list --summary-only`と同じ`filename`・`summary`へ一致行数の`match_count`と状態の`state`を加えた1件1行のJSON Linesを書く。3つの形式は併用できない。エージェント環境の長い出力は生成側が全量を保存して保存先と行数を返す。該当が0件のときは標準エラーへ`該当0件: `で始まる行を書き、終了コード1を返す。ファイルは変更しない。\n前提: PATTERNは、省略時と`-E`ではPythonのreモジュールが解釈できる正規表現として、`-F`・`--fixed-strings`では固定文字列として解釈する。-Eと-Fは併用できない。識別子、パス、本文の一部などの語を探すときは`-F`を付け、記号を正規表現として使うときだけ`-F`を付けない。\n復元・後始末: 読み取りだけを行うため不要。",
        "epilog": '現在の重複確認にはactiveを、過去の存在確認にはallを指定し、`--summary-only`で得た候補の本文を`atk wi show`で比べて一致を確かめる。\n\n実行例:\n\n  atk wi grep --summary-only -F "worktree-stash" --state=active\n  atk wi grep --summary-only -F "worktree-stash" --state=all\n  atk wi grep -F "text[1] 文字" --state=all\n  atk wi grep "worktree-stash|stash-pop" --state=active',
    },
    "atk wi start-processing": {
        "summary": "AWIまたはUWIをprocessingへ移して処理中にする",
        "description": "AWIまたはUWIをprocessingへ移して処理中にする。\n\n目的: inboxのAWIまたはUWIをprocessingへ移し、処理中であることをキュー上へ表す。他の巡回やセッションが同じ項目を重ねて処理しないようにする。\n利用場面: 選定した対象の処理を開始するとき。UWIの回答が是正または元項目での作業を求め、その回答を反映する作業を始めるとき。複数件を1回の実行で指定する。\n対象と出力: private-notesのinboxからprocessingへファイルを移動し、frontmatterの`lease`へ着手したホスト・会話・期限（6時間）を書いてcommitとpushを行う。期限は着手した会話の`atk wi list`・`atk status --pull`と、巡回が監視する統括・agents_serverで稼働中の委譲先の生存が延ばす。期限が過ぎた項目と、着手した委譲先がagents_serverの登録から消えた項目は、`atk wi list`・`atk status --pull`・巡回が経緯を本文の`## 着手の解放`へ残してinboxへ戻す。エージェント環境でprocessingの項目を採否・差し戻し・保留できるのは、着手した会話とその委譲先に限る。`--all`ではholdの項目も候補にする。エージェント環境では、成功した各項目に正式なユーザーコメント欄または回答欄があれば、欄の種類・保存本文上の1始まりの開始行・`atk wi show <ファイル名> --section ユーザーコメント`または`--section 回答`の読取方法を示す。欄が無い項目には追加しない。既読・未読は判定しない。\n前提: ファイル名で指定する対象がinboxにあること。\n復元・後始末: `atk wi return-to-inbox`でinboxへ戻す。",
        "epilog": "実行例:\n\n  atk wi start-processing <WIのファイル名>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi hold": {
        "summary": "inbox・processingまたは終了した項目を保留する",
        "description": "inbox・processingまたは終了した項目を保留する。\n\n目的: 項目をholdへ移し、自動処理の対象から外す。見直しや判断を待つ項目が古い内容のまま自動処理されるのを防ぐ。\n利用場面: 外部条件が整うまで処理させないとき。誤って終了した項目を回答待ちにするとき。\n対象と出力: private-notesの該当ディレクトリからholdへファイルを移動し、commitとpushを行う。終了からの移動では旧処理結果を除く。エージェント環境では、成功した各項目に正式なユーザーコメント欄または回答欄があれば、欄の種類・保存本文上の1始まりの開始行・`atk wi show <ファイル名> --section ユーザーコメント`または`--section 回答`の読取方法を示す。欄が無い項目には追加しない。既読・未読は判定しない。\n前提: 対象がinboxまたはprocessingにあること。adoptedまたはrejectedから移す場合は`--state`を指定する。エージェント環境（`AI_AGENT`・`CODEX_CI`・`CLAUDECODE`・`CURSOR_AGENT`のいずれかを設定した環境）では、processingの項目の保留に`--state=processing`を要し、指定しない場合は移さずに失敗する。別セッションが処理中の要求を改訂する場合は保留せず、新しい項目の投入か`atk wi edit --append`による追記を使う。`--all`はエージェント環境ではprocessingの項目を候補に含めない。\n復元・後始末: `atk wi unhold`でinboxへ戻す。holdは自動処理からの除外だけを意味し、編集、回答、採用、不採用、削除はinboxと同じ条件で行える。",
        "epilog": "実行例:\n\n  atk wi hold <WIのファイル名>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi unhold": {
        "summary": "holdの項目をinboxへ戻す",
        "description": "holdの項目をinboxへ戻す。\n\n目的: holdの項目をinboxへ戻し、自動処理の対象へ復帰させる。見直しを終えた項目が保留のまま放置されないようにする。\n利用場面: 保留の理由が解消したとき。\n対象と出力: private-notesのholdからinboxへファイルを移動し、commitとpushを行う。エージェント環境では、成功した各項目に正式なユーザーコメント欄または回答欄があれば、欄の種類・保存本文上の1始まりの開始行・`atk wi show <ファイル名> --section ユーザーコメント`または`--section 回答`の読取方法を示す。欄が無い項目には追加しない。既読・未読は判定しない。\n前提: 対象がholdにあること。保留元がprocessingであった場合もinboxへ戻る。\n復元・後始末: 再び保留する場合は`atk wi hold`を使う。",
        "epilog": "実行例:\n\n  atk wi unhold <WIのファイル名>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi return-to-inbox": {
        "summary": "processingまたは終了した項目をinboxへ戻す",
        "description": "processingまたは終了した項目をinboxへ戻す。\n\n目的: processing・adopted・rejectedの項目をinboxへ戻し、未処理の状態へ復帰させる。処理をやり直す項目を、終了扱いのまま失わずに再び処理へ回す。\n利用場面: 処理を中断するとき。外部条件待ちで一定期間だけ再処理を避けるとき。誤って終了した項目を再処理へ戻すとき。\n対象と出力: private-notesの該当ディレクトリからinboxへファイルを移動し、終了からの移動では旧処理結果を除いてcommitとpushを行う。`--cooldown-days`を指定すると、指定した日数だけ再処理の対象から外す。エージェント環境では、成功した各項目に正式なユーザーコメント欄または回答欄があれば、欄の種類・保存本文上の1始まりの開始行・`atk wi show <ファイル名> --section ユーザーコメント`または`--section 回答`の読取方法を示す。欄が無い項目には追加しない。既読・未読は判定しない。\n前提: 対象がprocessingにあること。adoptedまたはrejectedから戻す場合は対応する`--state`を指定する。\n復元・後始末: 処理を再開する場合は`atk wi start-processing`を使う。",
        "epilog": "実行例:\n\n  atk wi return-to-inbox <WIのファイル名> --cooldown-days=3\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi adopt": {
        "summary": "採用として終了し対応結果を記録する",
        "description": "採用として終了し対応結果を記録する。\n\n目的: 対応済みの項目をadoptedへ移して終了し、採否の結果と対応commitの短縮OID・件名を記録する。ユーザーと後続の担当が、どの変更で要求に応えたかを後から確かめられるようにする。\n利用場面: 要求への対応を完了し、対象リポジトリへ反映したとき。引用符・改行・バッククォートを含むメモは`--note-file`でシェルのエスケープを介さず渡す。\n対象と出力: private-notesのinbox・processing・holdのいずれかからadoptedへファイルを移動する。同名の項目が複数の状態にある場合はprocessing、inbox、holdの順に優先する。`--note`または`--note-file`の内容と、`--commit`で指定したcommitの短縮OID・件名を本文末尾の`## 処理結果`節へ追記してcommitとpushを行う。終了した各項目の保存先を絶対パスで標準出力へ書く。エージェント環境では、成功した各項目に正式なユーザーコメント欄または回答欄があれば、欄の種類・保存本文上の1始まりの開始行・`atk wi show <ファイル名> --section ユーザーコメント`または`--section 回答`の読取方法を示す。欄が無い項目には追加しない。既読・未読は判定しない。\n前提: 対象がinbox、processing、holdのいずれかにあること。`--note-file`はUTF-8ファイルの絶対パスで指定する。`--commit`で指定するrevisionと対象リポジトリはローカル作業ツリーで解決できること。後日の利用で効果を確かめる実装commit付きAWIだけ `--effect-check=pending` を付ける。\n復元・後始末: 終了した項目はキューの一覧に現れない。取り消す場合は`atk wi return-to-inbox --state=adopted`で再処理へ戻す。連続操作の中間では`--skip-push`でpushを省略し、最後の操作では指定しない。",
        "epilog": '実行例:\n\n  atk wi adopt <WIのファイル名> --note="計画で対応済み"\n  atk wi adopt <WIのファイル名> --commit=abc1234\n  atk wi adopt <WIのファイル名> --commit=def5678 --effect-check=pending\n\n実値の取得:\n\n  atk wi list --state=all --summary-only',
    },
    "atk wi reject": {
        "summary": "不採用として終了し理由を記録する",
        "description": "不採用として終了し理由を記録する。\n\n目的: 対応しないと確定した項目をrejectedへ移して終了し、理由を記録する。ユーザーと後続の担当が、対応しなかった理由を後から確かめられるようにする。\n利用場面: 要求を採用しないと判断したとき。引用符・改行・バッククォートを含むメモは`--note-file`でシェルのエスケープを介さず渡す。\n対象と出力: private-notesのinbox・processing・holdのいずれかからrejectedへファイルを移動する。同名の項目が複数の状態にある場合はprocessing、inbox、holdの順に優先する。`--note`または`--note-file`の内容を本文末尾の`## 処理結果`節へ追記してcommitとpushを行う。終了した各項目の保存先を絶対パスで標準出力へ書く。エージェント環境では、成功した各項目に正式なユーザーコメント欄または回答欄があれば、欄の種類・保存本文上の1始まりの開始行・`atk wi show <ファイル名> --section ユーザーコメント`または`--section 回答`の読取方法を示す。欄が無い項目には追加しない。既読・未読は判定しない。\n前提: 対象がinbox、processing、holdのいずれかにあること。`--note-file`はUTF-8ファイルの絶対パスで指定する。`--if-inbox`を指定した場合は、pullの後も全対象がinboxにあるときだけ終了する。\n復元・後始末: 終了した項目はキューの一覧に現れない。取り消す場合は`atk wi return-to-inbox --state=rejected`で再処理へ戻す。連続操作の中間では`--skip-push`でpushを省略し、最後の操作では指定しない。",
        "epilog": '実行例:\n\n  atk wi reject <WIのファイル名> --note="現行実装で解消済み"\n\n実値の取得:\n\n  atk wi list --state=all --summary-only',
    },
    "atk wi rm": {
        "summary": "指定項目またはフィルターに一致する項目を削除する",
        "description": "指定項目またはフィルターに一致する項目を削除する。\n\n目的: 指定した項目、または対象リポジトリでフィルターに一致する項目をまとめて削除する。\n利用場面: 自身の誤りで投入した項目を整理するとき。統合先で要求を満たし参照されていない元項目か、検収済みの移管元を除去するとき。引用符・改行・バッククォートを含むメモは`--note-file`でシェルのエスケープを介さず渡す。\n対象と出力: private-notesから対象ファイルを削除し、commitとpushを行う。人間環境では全状態、エージェント環境ではinboxとholdを対象にできる。`--all`では`wi list`と同じ`--type`、`--status`、`--answered`および`--source`で候補を限定し、確認を求める場合だけ削除の前に一覧表示する。\n前提: 個別削除ではFILENAMEを1件以上、一括削除では`--all`と`--target-repo`を指定する。`--note-file`はUTF-8ファイルの絶対パスで指定する。processingの項目を削除するには`--force`を指定する。指定が無ければ削除を拒否する。\n復元・後始末: 削除した内容はprivate-notesのGit履歴に残るため、必要な場合はそのcommitから復元する。",
        "epilog": "実行例:\n\n  atk wi rm <WIのファイル名>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi edit": {
        "summary": "エントリの本文とメタデータを編集する",
        "description": "エントリの本文とメタデータを編集する。\n\n目的: 既存項目の本文とメタデータを、非対話または$EDITORで編集する。\n利用場面: 投入済みの要求へ情報を補うとき。記述の誤りを直すとき。再処理抑制期限を設定または解除するとき。更新原稿を保存前に確かめるとき（`--dry-run`）。\n対象と出力: private-notesの対象ファイルを書き換え、commitとpushを行う。書き込み前に確定した本文と保存結果から読み直した本文が一致するかを確かめ、不一致では非0で終了して差異の特定に必要な内容を標準エラーへ書く。エージェントの実行環境から起動した場合は、`## ユーザーコメント`節を編集の対象から外し、保存済みの内容をそのまま残す。例外として`--move-user-comment <整理に使ったコメントのファイル>`を指定した場合は、保存済みのコメントがそのファイルの内容と一致し、全行が本文の`## ユーザー指摘の逐語引用`に含まれる時だけコメント節を削除して保存し、満たさない時は保存しない（コメントを本文へ移した後の整理に使う）。\n前提: 対象はinbox・processing・holdのいずれかにあり、編集で保存状態は変わらない。FILENAMEを省略した場合は、inbox配下でファイル名順が最大の項目を$EDITORで開く。非対話の本文編集には`--body-file`を使う。`--cooldown-until`はinbox・holdのAWIへタイムゾーン付きISO 8601日時を渡して期限を設定し、空文字列で期限を解除する。UWIへの日時の指定は拒否し、保存済みの期限は空文字列で解除できる。本文frontmatterからの同キーの変更は受理しない。`--append`は`--body-file`の本文を追記し、UWIを対象にしない。エージェントの実行環境から起動した場合、本文へ`## ユーザーコメント`節を含めると編集を拒否する。エージェントの実行環境から起動した場合、holdの詳細化済み（`detailed: true`）のAWI、holdの`source: implement`のAWIの本文置換を拒否する。`source: implement`のAWIは、`merge_branch`を持つ本文への置換（マージ用への更新）だけを受け付ける。マージ用への更新では形式を検査する。取り込みの可否は`atk wi verify-merge`で確認する。`--detail`による詳細化の保存ではfrontmatterへ`detailed: true`を付ける。--appendによる追記は拒否しない。`--dry-run`はFILENAMEと`--body-file`による本文置換を保存と同じ取り込みと検証にかけ、成立したらキューへ保存せず、検証済み入力原稿のH1から最初のフェンス外H2直前までを原文のまま標準出力とmanaged-tempへ出力する。入力パス・冒頭保存先・文字数を返し、差分なしでも抽出する。その実行の標準出力の全体をmanaged-tempへ保存し、最後の行の`出力保存先:`で絶対パスを示す（保存先の行自体は含めない）。検証・抽出保存・出力保存の失敗は非0で終了する。抽出と出力の回収は作成主体が検収・受渡しを終えた後に行い、残したファイルは7日保持後の自動削除に従う。他の拒否では保存と同じ終了コード、理由および次の操作を返す。`--append`と併用した`--dry-run`は、更新同期をせず手元の現在の本文に対し、保存と同じ挿入位置・対象・種別・状態・形式の検査を行い、追記原稿の絶対パスと実際に挿入される追記本文を標準出力へ示す（冒頭抽出と`--opening-output`は使わない）。本保存は従来どおり更新同期の後の現在の本文を検査して追記する。未pushのcommitの送信、対象ファイルの書き換え、commitとpushを行わず、private-notesとremoteを変えない。AWIでは、本文全体（逐語引用の節・引用・コードブロックを除く）から、判断を処理工程へ回す言い回しや見出しに一致する行を、保存と`--dry-run`のどちらでも`情報:`の行で先送りの候補として行番号つきで標準出力へ示す。候補は投入前レビューが判定する材料であり、成否と終了コードを変えない。\n復元・後始末: 編集前の内容はprivate-notesのGit履歴に残る。",
        "epilog": "実行例:\n\n  atk wi edit <WIのファイル名> --body-file=<WI原稿の絶対パス>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi effect-check": {
        "summary": "採用済みAWIの効果と確認待ち・確認不要の理由を記録する",
        "description": (
            "採用済みAWIの効果と確認待ち・確認不要の理由を記録する。\n\n"
            "目的: 実装済みの対策を実利用で確認し、結果を元のAWIへ保存する。採用した対策がユーザーの目的を実際に果たしたかを、採用とは別に確かめる。\n"
            "利用場面: 振り返りで適用機会と効果を調べるとき。\n"
            "対象と出力: FILENAMEを1件以上指定し、全対象へ同じ判定と理由を適用する。全件を検証してから書き込み、"
            "通常のrepo lockの下でcommitとpushを一回にまとめる。採用状態、要求本文、コメント、既存処理結果と"
            "ファイル別判定を保持する。--fileを省略すると、作業項目の目的を達したかの判定を全体へ保存する"
            "（confirmed・insufficientも指定できる）。--fileを指定した部分確認はpending、全変更ファイルが"
            "confirmedならconfirmed、一つでもinsufficientならinsufficientを記録する。規範以外の変更も集約対象とする。"
            "pending・not_requiredは--fileを省略して全体判定と理由を保存する。処理結果節のない旧項目には"
            "既存本文を保持して節と全体効果行を末尾へ追記する。pendingは日数によらず確認待ちとして保持する。"
            "一覧は`atk wi list --state=adopted --effect-check=pending`で対象を限定できる。\n"
            "前提: --worktreeは対象リポジトリを指定する（省略時はカレントディレクトリ）。ファイル別判定では対応commitの解決を要する。"
            "--fileはリポジトリ相対パス、--checked-onはYYYY-MM-DD（省略時は実行日）、--review-recordは判定の記録位置を指定する。"
            "pending・not_requiredには--reason、insufficientには保存済み是正先の--corrective-awiが必須。"
            "全体へのconfirmed・insufficientには--reasonで判定の根拠を添えられる。"
            "機会なしや日時・commit不明は全体のpendingと理由を保存できる。同じ引数での再実行は判定行を重複させない。\n"
            "復元・後始末: 変更前の内容はprivate-notesのGit履歴に残る。途中保存やcommit・pushの失敗を解消して同じ引数で再実行する。"
        ),
        "epilog": "実行例:\n\n  atk wi effect-check <WIのファイル名> --worktree <リポジトリの絶対パス> --file agent-toolkit/skills/atk-mode/SKILL.md --verdict confirmed --review-record session:42\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi set-dependencies": {
        "summary": "AWIの明示依存だけを更新する",
        "description": "AWIの明示依存だけを更新する。\n\n目的: 既存AWIの明示依存だけを更新する。\n利用場面: 先に終了すべき項目が判明したとき。依存を解除するとき。\n対象と出力: private-notesの対象ファイルのfrontmatterへ依存先のファイル名を記録し、commitとpushを行う。\n前提: 対象がinbox、processingまたはholdにあること。依存の更新は保存状態を変えない。`--depends-on`を省略すると依存を全て解除する。\n復元・後始末: 変更前の依存はprivate-notesのGit履歴に残る。",
        "epilog": "実行例:\n\n  atk wi set-dependencies <WIのファイル名> --depends-on=<WIのファイル名>\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi record-observation": {
        "summary": "未終了AWIの反映後の観測の再開記録を更新する",
        "description": (
            "AWIの再開記録を最新の一節に更新する。\n\n"
            "目的: 次に行う観測か再実装を引き継ぐ。反映後の確認や再実装が担当の交代で失われないようにする。\n"
            "利用場面: 公開後の観測だけが残るか、観測して再実装が必要と判定したとき。\n"
            "対象と出力: 最新の見出しと再開区分を保存し、commitとpushを行う。状態と冷却期限は変えない。\n"
            "前提: 対象は未終了のAWIとし、詳細はUTF-8のファイルで渡す。\n"
            "復元・後始末: 区分を変える場合は同じコマンドで更新する。旧記録の境界が不明なら保存せず、該当パスの履歴を確認する。"
        ),
        "epilog": "実行例:\n\n  atk wi record-observation <WIのファイル名> needs-verify --body-file observation.md\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi set-priority": {
        "summary": "AWIの優先区分と根拠を設定・解除する",
        "description": "AWIの優先区分と根拠を設定・解除する。\n\n目的: 優先が必要な項目を、古い項目から着手する通常の順より先に扱う。\n利用場面: 起票時や処理中に、処理・統合・公開・更新・委譲の進行が現に妨げられている、利用環境が使えない状態が続く、具体的なデータ損失の危険がある、または通常の着手前に無視できない害が再発する見込みが高い場合。根拠が失われたら優先を解除する。\n対象と出力: private-notesの対象ファイルのfrontmatterへ`priority: urgent`を設定し、本文の「優先の根拠」節へ根拠を書く。解除時は区分だけを取り除く。変更時はcommitとpushを行う。`atk wi list`のJSON出力の`priority`・`priority_reason`へ現れる。\n前提: 対象がinbox、processingまたはholdのAWIであること。他の更新を上書きしないよう、想定する更新前の区分を`--expect`で、途中で止まった操作の再実行を冪等にする識別子を`--operation-id`で渡せる。urgentには影響・証拠・解除条件をまとめた`--reason`が必要で、単にバグという分類や改善の期待だけでは付けない。区分の無い項目は通常扱いになる。重要フラグ`important`とは別の値である。\n復元・後始末: 変更前の値はprivate-notesのGit履歴に残る。",
        "epilog": "実行例:\n\n  atk wi set-priority <WIのファイル名> urgent --reason '委譲先が起動できない。証拠はagents_serverの起動ログ。修正の配布後に解除する。'\n\n実値の取得:\n\n  atk wi list --state=all --summary-only",
    },
    "atk wi answer": {
        "summary": "UWIへ回答する",
        "description": "UWIへ回答する。\n\n目的: UWIへ回答を記録し、回答待ちの依存を解除できる状態にする。ユーザーの判断を待っていた作業が回答を受けて再開できるようにする。\n利用場面: ユーザーが確認事項へ回答するとき。\n対象と出力: private-notesの対象UWIの回答節へ本文を書き込み、commitとpushを行う。引数を省略すると、未回答のUWIを1件ずつ表示して$EDITORで開く。\n前提: 回答欄はユーザーだけが書き込む。エージェント環境から起動した場合は書き込みを拒否する。\n復元・後始末: 記録した回答はprivate-notesのGit履歴に残る。",
        "epilog": '実行例:\n\n  atk wi answer <WIのファイル名> "承認済みの計画で進める"\n\n実値の取得:\n\n  atk wi list --state=all --summary-only',
    },
    "atk wi commit": {
        "summary": "外部編集後の未コミット変更を確定してpushする",
        "description": "外部編集後の未コミット変更を確定してpushする。\n\n目的: 外部のエディターなどで直接編集したprivate-notesの未コミット変更を確定し、pushする。\n利用場面: `atk`以外の手段でキューのファイルや保存済みの処理対象WI一覧を編集した後。push待ちのローカルcommitを送信するとき。\n対象と出力: private-notesの作業ツリーの変更をcommitしてpushする。差分が無い場合も滞留しているcommitをpushする。\n前提: private-notesがrebaseの途中でないこと。\n復元・後始末: commitの後の取り消しはprivate-notesのGit履歴から行う。",
        "epilog": "実行例:\n\n  atk wi commit",
    },
    "atk wi pull": {
        "summary": "private-notesを明示的に同期する",
        "description": "private-notesを明示的に同期する。\n\n目的: private-notesをupstreamと明示的に同期する。\n利用場面: キュー本文を表示せず、後続操作の前に最新状態だけを取得するとき。\n対象と出力: private-notesへfast-forward同期と既存のlegacy予約移行を適用し、成功時は同期対象の絶対パスを1行だけ表示する。キュー項目の本文は表示しない。\n前提: private-notesが有効なGitリポジトリで、upstreamとfast-forward同期できること。\n復元・後始末: fast-forwardで取得した履歴は通常のGit履歴として残る。失敗時は既存のGit回復手順に従う。",
        "epilog": "実行例:\n\n  atk wi pull",
    },
    "atk wi check-alerts": {
        "summary": "CI失敗を1回確認して新規AWIを投入する",
        "description": "CI失敗を1回確認して新規AWIを投入する。\n\n目的: 常駐監視と共有するCI収集・重複除外・本文生成・保存を1回実行する。CIの失敗を見落とさず、重複なくAWIとして処理へ回す。\n利用場面: エージェントがprocess-wiの実行途中などにCI失敗を確認するとき。\n対象と出力: --target-repoのローカル作業ツリー、未指定時は現在の作業ツリーを対象とする。GitHubのワークフローとイベント別の直近完了run、GitLabの最新pipelineと有効なPipeline Scheduleを確認し、未投入の失敗をsource=alert-monitor・alert_keys付きのAWIへ保存する。成功行へ投入件数を書き、0件を含め終了コード0で終わる。全体・一部の取得失敗は理由と投入件数を分けて示し、終了コード1で終わる。対象・引数の不正は終了コード2、保存失敗は非0で終わる。\n前提: private-notes、対象のorigin、追跡先またはorigin/HEADとforgeの認証が有効であること。\n復元・後始末: 実行後に終了する。保存したAWIは通常のキュー操作で扱う。process-loop・process-wi・Dependabot監査は起動せず、呼び出す時機は各環境が選ぶ。",
        "epilog": "実行例:\n\n  atk wi check-alerts\n  atk wi check-alerts --target-repo <リポジトリの絶対パス> --forge github",
    },
    "atk wi submit": {
        "summary": "自己完結したWI要求を独立監督へ永続受付する",
        "description": "WI要求を独立した投入実行へ渡す。\n\n目的: 親の終了後もWIの意味確認・保存・報告を完遂する。\n利用場面: 確定済みの要件と由来・逐語原文・証拠を投入専用セッションへ引き渡すとき。\n対象と出力: --request-fileのJSONを状態ディレクトリのwi-submitへ保存し、監督のPID世代と所有移管を確認してJSON受付票を返す。同じrequest_idの同じ入力は同じ受付へ対応し、異なる入力は拒否する。--showは受付と結果・未報告の所在を返す。--finishは対応するrun-skill実行から要求ごとの結果を保存する。\n前提: JSONの項目は`agent-toolkit:draft-wi/references/wi-submission.md`「入力と受付票」、投入セッションの契約は`agent-toolkit:draft-wi/references/wi-submission.md`「投入セッション契約」を参照する。受付票は投入完了と区別する。\n復元・後始末: 未完了・未報告は保持し、SessionStart/SessionEndと--showで再観測する。成否不明の要求を新しいモデルへ再送しない。完了して報告同期済みの受付とログは最終更新から30日後の再観測で回収する。",
        "epilog": "受付入力: 単一の要求object、または同じtarget_repoと一意のrequest_idを持つ要求objectの非空配列。\n単一入力には単一応答、配列には入力順の応答配列を返す。同時に確定した要求は1つの配列で渡す。\n\n実行例:\n\n  atk wi submit --request-file <要求JSONの絶対パス>\n  atk wi submit --show request-1\n  atk wi submit --finish <結果JSONの絶対パス>\n  atk wi submit --resume request-1",
    },
    "atk wi process-loop": {
        "summary": "巡回を担う対話セッションを起動・再起動する",
        "description": "巡回を担う対話セッションを起動・再起動する。\n\n目的: 現在の作業ディレクトリで巡回スキルを起動し、終了後に次のセッションを開く。\n利用場面: 巡回を続けたいとき。1セッションで終える場合は--onceを使う。\n対象と出力: 対話CLIを前景で起動する。正常終了後は再開予約または新規会話で起動し、異常終了が3回続けば診断ログを案内して非0で終了する。常駐中（--onceを除く）は60秒ごとに次にやること（区切り、公開、リリース判定、公開中と稼働中のバージョンの不一致、新着のWI）を判定して起動入力・ツール実行後の通知・待機コマンドで会話へ届け、会話の開始から30分ごとに点検（`atk run-skill --args inspect agent-toolkit:process-loop`）を、交代の時点で前の会話の振り返り（`atk run-skill --args batch agent-toolkit:review-session`）を背景で起動する。\n前提: 利用可能な統括向けのCLIとモデル設定があること。WIの選定、公開、更新は起動したセッションが担う。\n復元・後始末: --once、シグナル、中断要求では再起動しない。追加指示は稼働中の巡回会話への配送時か次の実起動時、再開予約は実起動時に消費する。",
        "epilog": "実行例:\n\n  atk wi process-loop\n  atk wi process-loop --once",
    },
    "atk wi process-loop rotate": {
        "summary": "統括の次の会話への交代を予約する",
        "description": "統括の次の会話への交代を予約する。\n\n目的: レーンを動かしたまま別の会話へ統括を交代する。\n利用場面: 成果報告を保存・送達した後や、ホストの更新・モデル変更で会話を替えるとき。\n対象と出力: 現在の会話IDと引き継ぎ記録の絶対パスを登録する。予約後は atk agents-exit-session で終了する。\n前提: 中断要求のない常駐の対話統括から、引き継ぎ記録を指定する。\n復元・後始末: 後任が起動入力の記録からレーンと未完了の作業を引き取る。",
        "epilog": "実行例:\n\n  atk wi process-loop rotate --handoff-file <引き継ぎ記録の絶対パス>\n  atk agents-exit-session",
    },
    "atk wi process-loop abort": {
        "summary": "process-loopへ新たな選定を止めて終了するよう要求する",
        "description": "process-loopへ新たな選定を止めて終了するよう要求する。\n\n目的: 稼働中のprocess-loopへ中断を要求し、次のツール実行後に巡回会話へ届け、新たな選定を止めて書き込み担当と公開の結果を回収し、完了報告を保存して終了させる。\n利用場面: 進行中の成果を回収してprocess-loopを安全に止めたいとき。\n対象と出力: 中断要求の状態ファイルを作成し、中断要求を設定したことを標準出力へ書く。会話を強制停止せず、巡回会話へ中断を通知する。\n前提: process-loopと同じOSアカウントの状態ディレクトリを使う。稼働中の巡回会話が無い場合は次回起動時に中断する。--onceの会話と委譲先には通知しない。\n復元・後始末: 要求は`atk wi process-loop abort-cancel`で解除できる。process-loopが中断で終了した時点でも解除される。",
        "epilog": "実行例:\n\n  atk wi process-loop abort",
    },
    "atk wi process-loop abort-cancel": {
        "summary": "process-loopへの中断要求を解除する",
        "description": "process-loopへの中断要求を解除する。\n\n目的: 設定済みの中断要求を取り消し、process-loopが反復を続ける状態へ戻す。\n利用場面: 中断を要求した後に、process-loopの継続へ判断を変えたとき。\n対象と出力: 中断要求の状態ファイルを削除し、中断要求を解除したことを標準出力へ書く。要求が無い場合も中断要求が設定されていないことを書いて正常終了する。\n前提: process-loopと同じOSアカウントの状態ディレクトリを使う。\n復元・後始末: 解除後に再び止める場合は`atk wi process-loop abort`を実行する。",
        "epilog": "実行例:\n\n  atk wi process-loop abort-cancel",
    },
    "atk wi process-loop decision-submit": {
        "summary": "process-loopの判断の結果を検証して保存する",
        "description": "process-loopの判断の結果を検証して保存する。\n\n目的: 常駐スケジューラーが`atk run-skill`で起動した判断担当が、担当する判断（select・accept・comment・escalate）の結果を返す。\n利用場面: 判断担当が結果のJSONを書いた後。形が分からない時は先に--schemaで入力の所在と結果のJSON Schemaを確かめる。\n対象と出力: 判断の入力と照合して形を検証し、正しければ状態ディレクトリの`process-loop/judgments/<ID>/result.json`へ書き、判断の識別子と保存先をJSONで標準出力へ書く。誤りは保存せず、項目ごとの位置と理由を標準エラーへ書いて終了コード1を返す。\n前提: スケジューラーが同じ識別子の入力を書いている。判断担当の会話では担当する判断の識別子だけを受け付ける。\n復元・後始末: 出し直すと前の結果を置き換える。",
        "epilog": "実行例:\n\n  atk wi process-loop decision-submit --judgment accept-lane-01-1 --schema\n  atk wi process-loop decision-submit --judgment accept-lane-01-1 --file /tmp/result.json",
    },
    "atk wi process-loop status": {
        "summary": "常駐スケジューラーの状態と、中断要求・再開予約・保持中の追加指示を表示する",
        "description": "常駐スケジューラーの状態と、中断要求・再開予約・保持中の追加指示を表示する。\n\n目的: 常駐スケジューラー（`atk wi process-loop run`）の稼働と状態、次のprocess-loopの起動に使う制御状態を確かめる。\n利用場面: スケジューラーが動いているか、レーン・判断・要求がどこにあるか、中断、再開、追加指示が設定済みかを確認するとき。\n対象と出力: スケジューラーの稼働（PID、最後の周期の時刻、バージョン）、状態（mode、選定の停止、レーン、判断中、未処置の要求、記録の件数）、写しの`state.json`と記録`events.jsonl`を畳み込み直した結果の照合、最新の報告の見出しを書き、続けて対話CLIの統括の制御状態を書く。ファイルは変更しない。\n前提: process-loopと同じ状態ディレクトリを使う。\n復元・後始末: 変更が無いため不要。照合が不一致の時は、スケジューラーを止めて状態ディレクトリの`process-loop/state.json`を消すと、次の起動で記録から作り直す。",
        "epilog": "実行例:\n\n  atk wi process-loop status",
    },
    "atk wi process-loop run": {
        "summary": "常駐スケジューラーを前景で起動する",
        "description": "常駐スケジューラーを前景で起動する。\n\n目的: 会話を持たない決定的なスケジューラーが、WIキュー・登録リポジトリ・受付箱・レーンの報告を観測して状態を記録し、選定・検収・停滞の判断を`atk run-skill`の子で起こし、レーン（WIの着手、`atk lane create`、担当の起動・送信・停止、片付け）を動かし、定期の進捗報告を状態から組んで保存・送信する。\n利用場面: 対話CLIの統括（`atk wi process-loop`）と並べて、新しい統括の状態と報告を動かすとき。systemdのユーザーサービスやtmuxなど端末の無い起動でも同じに動く。\n対象と出力: 状態ディレクトリの`process-loop/`に、追記だけの記録`events.jsonl`、その写し`state.json`、報告`reports/<報告ID>.json`、稼働の記録`runner.json`を書く。報告の間隔は`progress_report_minutes`（0は60分）で、`progress_report_argv`が設定されていれば報告のMarkdownを最後の引数で渡して送る。起動時は選定を止めた状態で始め、レーンを作らない。--selectでは選定を動かした状態で始め、容量（1本）の範囲でレーンを作る。担当は`atk lane report`で相の区切りを報告し、相はその報告とGitの事実だけで進む。\n前提: 同じOSアカウントで1つだけ動く。2つ目の起動は稼働中のPIDを示して終了コード0で戻る。\n復元・後始末: SIGTERMかSIGINTで周期の区切りに終了コード0で止まる。強制終了しても次の起動で記録から同じ状態へ戻る。記録は8MBごとに退避し、退避した記録・報告・処置は30日、終わった判断の入出力は7日で消す。",
        "epilog": "実行例:\n\n  atk wi process-loop run\n  atk wi process-loop run --select\n  atk wi process-loop status",
    },
    "atk wi process-loop resume": {
        "summary": "次回の会話再開を予約する",
        "description": "次回の会話再開を予約する。\n\n目的: 次の起動で指定した会話を再開する。Claude Codeでは会話IDが必要で、起動前に同じ会話を圧縮する。Codexでは引数を省略して会話を選べる。\n利用場面: 現在の処理を終えてから会話を再開するとき。会話IDはprocess-loop statusで確かめる。\n対象と出力: 同じOSアカウントの状態へ1件保存し、後から受理した予約で置き換える。予約時にCLIは起動しない。\n前提: 停止中も設定できる。対象の停止を確認できない場合やabortでは予約を保持する。停止済みの会話の圧縮失敗・時間切れはログへ記録し、圧縮なしで同じ会話を再開する。予約は実起動で1回消費する。\n復元・後始末: 未消費分はresume-cancelで取り消せる。",
        "epilog": "実行例:\n\n  atk wi process-loop status\n  atk wi process-loop resume SESSION_ID",
    },
    "atk wi process-loop resume-cancel": {
        "summary": "未消費の再開予約を取り消す",
        "description": "未消費の再開予約を取り消す。\n\n目的: 次回の再開指定を解除する。\n利用場面: 予約を取り消すとき。\n対象と出力: 同じOSアカウントの未消費予約だけを削除し、結果を表示する。\n前提: 既に起動したCLIは停止しない。\n復元・後始末: 必要ならresumeで予約し直す。",
        "epilog": "実行例:\n\n  atk wi process-loop resume-cancel",
    },
    "atk wi process-loop instruct": {
        "summary": "稼働中か次に起動する1会話へ渡す追加指示を保持する",
        "description": "稼働中か次に起動する1会話へ渡す追加指示を保持する。\n\n目的: 稼働中の巡回会話があれば次のツール実行後にその会話へ、無ければ次に起動する1会話へ追加指示を届ける。\n利用場面: 巡回中または次に起動する会話に方針を伝えるとき。\n対象と出力: 本文と出所を保持し、件数を標準出力へ書く。本文と出所がともに一致する投入は重ねて保持しない。出所を特定できない本文も保持するが、ユーザー由来とは扱わない。\n前提: process-loopと同じOSアカウントの状態ディレクトリを使う。手入力の--from-userは対話端末で使う。エージェント送信は--from-agentでスキル・処理名を渡す。環境から会話IDを得られない場合は、確認できた自分の会話IDを--sender-sessionで渡す。保持中の合計が上限を超える投入は非0で終了する。\n復元・後始末: 保持は`atk wi process-loop instruct-cancel`で破棄できる。稼働中の通知・待機では取り出した時、次回起動では実起動に成功した時に消費する。--onceの会話と委譲先には通知しない。",
        "epilog": "実行例:\n\n  atk wi process-loop instruct --from-user 'まず既存のテストコードを読んでから実装する'\n  atk wi process-loop instruct --from-agent agent-toolkit:process-loop/inspect --body-file <本文ファイルの絶対パス>",
    },
    "atk wi process-loop wait": {
        "summary": "統括が配下の終了・通知、次にやること、追加指示のどれかが現れるまで待つ",
        "description": "統括が配下の終了・通知、次にやること、追加指示のどれかが現れるまで待つ。\n\n目的: 巡回の統括が、配下の委譲先の終了・通知と、起動コマンドが判定した次にやること（区切り、公開、リリース判定、公開中と稼働中のバージョンの不一致、新着のWI）と未消費の追加指示を1つの待機で受け取る。\n利用場面: 巡回の統括が次の契機を待つとき。統括は配下の結果もこのコマンドで待つ。\n対象と出力: 配下があれば`atk agents wait`と同じ行で配下の終了・通知を返す。配下が無ければ信号だけを待つ。起動コマンドの判定の状態ファイルと追加指示の状態ファイルを読む。未配送の項目か追加指示が現れたら、見出し`起動コマンドが判定した次にやること:`の本文と追加指示を標準出力へ書いて終了コード0で終わり、届けた項目を配送済み、追加指示を消費済みにする。上限秒数まで現れなければ終了コード3で終わる。上限は開始時に1回だけ決め、配下の待機（先行する待機のロックの取得を含む）と信号の待機に同じ期限を使う。\n前提: `atk wi process-loop`が起動した常駐の統括の会話から実行する。委譲先と--onceの会話では非0で終了する。上限は既定・最大とも1800秒。\n復元・後始末: 配送済みの項目は同じ会話へ再配送しない。",
        "epilog": "実行例:\n\n  atk wi process-loop wait\n  atk wi process-loop wait --timeout 600",
    },
    "atk wi process-loop instruct-cancel": {
        "summary": "保持中の追加指示を破棄する",
        "description": "保持中の追加指示を破棄する。\n\n目的: 未配送の追加指示を全件取り消す。\n利用場面: 投入した追加指示を送らない判断へ変えたとき。\n対象と出力: 追加指示の状態ファイルを削除し、破棄した件数を標準出力へ書く。保持中の追加指示が無い場合も、その状態を書いて正常終了する。\n前提: process-loopと同じOSアカウントの状態ディレクトリを使う。\n復元・後始末: 破棄した本文は復元できないため、必要な場合は同じ本文を投入し直す。",
        "epilog": "実行例:\n\n  atk wi process-loop instruct-cancel",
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
        "summary": "保存済みの一覧またはCI対応レビュー指摘管理表を作業先へ取得する",
        "description": (
            "保存済みの一覧と付属記録を作業先へ取得する。"
            "\n\n目的: 保存済みの記録を編集できるようにする。"
            "\n利用場面: 保存済みの一覧やCI対応レビュー指摘管理表を更新するとき。"
            "\n対象と出力: 取得元と同じ名前の作業ディレクトリに複写し、取得したパスを表示する。"
            "\n前提: 新旧に同じ相対パスがある場合は絶対パスで指定する。同名の作業ファイルは上書きしない。"
            "\n復元・後始末: 更新後は `atk wi-processing-lists commit` で取得元へ保存する。"
        ),
        "epilog": "実行例:\n\n  atk wi-processing-lists checkout <保存済み一覧の相対パス>",
    },
    "atk wi-processing-lists commit": {
        "summary": "一覧と付属記録またはCI対応レビュー指摘管理表をprivate-notesへ保存する",
        "description": (
            "一覧と付属記録またはCI対応レビュー指摘管理表をprivate-notesへ保存する。"
            "\n\n目的: 作業中の記録を後から参照できるようにする。"
            "\n利用場面: 実行レビューの収束後やCI対応の記録を保存するとき。"
            "\n対象と出力: 新規の一覧は作業先と同じ名前の保存先、取得した一覧は取得元に保存する。"
            "CI対応レビュー指摘管理表は保存先のciに置く。対象を限定したcommitとpushを行う。"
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
            "所有記録が無ければ所有セッションは「なし」、該当する一覧が無ければ空になる。"
            "\n前提: 旧作業先と新作業先の両方が対象。"
            "\n復元・後始末: 一覧の本文は変更しない。"
        ),
        "epilog": "実行例:\n\n  atk wi-processing-lists list",
    },
    "atk lane create": {
        "summary": "レーン専用資源を準備して所有と回収入力を登録する",
        "description": "レーン専用資源を準備して所有と回収入力を登録する。\n\n目的: レーンの専用worktreeとbranchを作成し、終了時回収の入力を登録する。レーンの作業を他の作業ツリーから隔離し、終了後に資源が残らないようにする。\n利用場面: 初期レーンを起動する前、統合済みレーンを同じ資源で再開するとき。\n対象と出力: --integration-worktree、または--repoと--base-branchの組に、lane・selection-fileを加えて指定する。専用branch・worktreeと所有session、record_pathをJSONで返す。--integration-worktreeでは、そのworktreeとチェックアウト中のbranchをintegration_worktree・base_branchとして返す。同じ登録の準備済み資源は再利用する。\n前提: --worktreeを省略すると、同じGitリポジトリの主作業ツリーの.claude/worktrees/process-wi-<lane>（系統を登録したrepositoryではprocess-wi-<統合先ブランチ>-<lane>）を作成先とし、linked worktreeから呼んでも同じパスへ解決する。WorktreeCreate hookへ渡す名前も作成先と同じ名前とする。固定作成先を別sessionの登録が保持する場合は、回収条件を満たせば回収してから同じパスへ再作成し、未統合・dirty・稼働中の資源と所有登録の無い資源は変更せず理由と回復操作を返して終了2とする。--commands-fileはcreate・prepare・deleteをキーとするJSON objectで、値はshellを使わないargv配列。各引数の{repo}・{worktree}・{branch}・{lane}を資源の値へ展開し、repoをcwdとして実行する。create手順は指定worktreeをGitへ登録し、prepareは必要な前提ファイルと環境を準備する。--timeoutの正の有限上限（省略600秒）は、固有手順（create・prepare・delete）、hook定義にtimeoutが無いWorktreeCreate・WorktreeRemove hook、atk lane integrateの最終化操作へ適用し、実行記録と両出力を保存する。hook定義のtimeoutとintegrateの検証argvは自身の上限で終わる。--reuse-recordは終了を確認した別sessionの登録を新所有sessionへ移して成果を再利用する。再利用元のworktreeが無い場合は移管せず、`atk lane delete --session-id <再利用元の所有session>`で登録を回収してから作成し直す。旧配置（個別managed-temp）の登録も同じ作成先のまま引き継ぐ。\n復元・後始末: 失敗時は資源と登録を保持して回復へ使う。統合後に選定の統合状態を保存し、session終了時に回収する。",
        "epilog": "実行例:\n\n  atk lane create --repo <リポジトリの絶対パス> --base-branch develop --lane lane-01 --selection-file <選定YAMLの絶対パス>",
    },
    "atk lane verify-project": {
        "summary": "統合と同じ入口でプロジェクトの証拠を作成・照合する",
        "description": (
            "統合先の基点を含むレーン候補で、プロジェクトの必須検証と同じ起動条件を使う。"
            "\n\n目的: 統合する前に証拠の作成と受理可否の確認を行う。"
            "\n利用場面: 統合先・候補・証拠参照を固定した後。"
            "\n対象と出力: 検証の記録パスを返す。Git統合、WI・選定・所有登録の更新はしない。"
            "\n前提: プロジェクトが lane-project-verification を宣言し、候補と統合先が指定したHEADにあること。"
            "\n復元・後始末: 統合先や候補が変わったら追随して取り直す。"
        ),
        "epilog": "実行例:\n\n  atk lane verify-project --record <所有登録> --target-worktree <絶対パス> "
        "--base <完全OID> --candidate-head <完全OID> --mode check",
    },
    "atk lane merge-release": {
        "summary": "公開済みのリリースを統合先のbranchへ戻す",
        "description": (
            "公開済みのリリースのcommitを、統合先の排他の中で統合先のbranchへmergeする。"
            "\n\n目的: リリースbranchで行った採番を、統合を止めずに開発branchへ戻す。"
            "\n利用場面: リリースのPRをマージした後。"
            "\n対象と出力: 統合先worktreeとリリースのcommitの完全OIDを受け取り、merge後のHEADを返す。取り込み済みならalready_mergedを返す。"
            "\n前提: リリースのcommitを取得済みで、統合先がcleanで中断状態が無いこと。"
            "\n復元・後始末: 競合したらmergeを中止して終了2とし、統合先を変えない。pushは通常の公開で行う。"
        ),
        "epilog": "実行例:\n\n  atk lane merge-release --target-worktree <絶対パス> --release-head <完全OID>",
    },
    "atk lane delete": {
        "summary": "所有sessionの安全なレーン資源をまとめて回収する",
        "description": "所有sessionの安全なレーン資源をまとめて回収する。\n\n目的: 記録された所有sessionのレーン資源を安全条件で回収する。未統合の成果を失わずに、不要になった作業ツリーとbranchを片付ける。\n利用場面: sessionの最後と、終了処理が保持した対象の再回収。\n対象と出力: 全登録を先に判定し、removedとretainedの理由・残る操作、実体が無いため登録だけを回収したmissing、result_pathをJSONで返す。--listでは全sessionの登録と前回結果を読み、--session-idで1所有sessionへ限定できる。読取は作成と削除を行わない。未回収がある場合は終了1、入力不正は2。\n前提: 所有登録のrepoからGitを照会する。repoが消えている場合だけ同じGit共通ディレクトリを持つ作業ツリーを使い、別リポジトリへの置き換えや照会不能は保持する。統合先branchと所有記録を代替先に置き換えない。固有のdelete手順・WorktreeRemove hookに元の場所が必要な場合は保持する。Git登録と所有記録が一致し、担当と外部プロセスが終了し、存在するworktreeがcleanで、branchが統合先へ到達するか、finalizedの統合入力HEADを保ち、選定の統合状態が統合済みであること。worktreeのパス、Git登録、branchが全て無いと確定した登録は、これらの判定を省いて回収する。worktreeのパスが無くGit登録だけが残る場合はその登録を強制解除し、branchが残る場合は統合済み判定を続ける。終了済み・未解放でcwdが対象worktree配下の委譲sessionは、所有agents_serverへ解放を要求してから使用中を再判定する。実行中・所有側無応答・解放後の残存資源は保持し、session_idと公開stop後の同じlane deleteの再実行を案内する。確認不能は保持する。\n復元・後始末: worktreeのパスが無い登録では固有delete手順を実行せず、警告と最後に記録したHEADを残す。存在する資源は固有delete手順、worktree、branch、旧配置の登録が持つ個別managed-tempの順で回収する。組込み回収では、既知のキャッシュ・仮想環境・生成出力だけが残る登録済みレーンも回収する。判別できない無視対象は保持する。WorktreeRemoveが設定された作業ツリーの撤去はhookが担う。部分失敗は登録を保持し、同じ操作で残る処理から続ける。主作業ツリー、他sessionの登録、証拠とsessionのmanaged-tempは削除しない。\n試行用worktree: --laneを省いた回収では、atk trial-worktreeで登録した試行も同じ機会に再試行し、結果をtrialsに返す。試行の保持はレーンの未回収に数えない。",
        "epilog": "実行例:\n\n  atk lane delete --session-id <作成した所有session>",
    },
    "atk lane recover": {
        "summary": "旧レーンの作業ツリーを解放し成果のbranchを残す",
        "description": "旧レーンの作業ツリーを解放し成果のbranchを残す。\n\n目的: 選定YAMLが失効し所有登録にも選定情報が無い旧登録が固定作成先を占有し続ける状態を、成果を失わずに解消する。--suspendでは、部分統合済みのレーンの番号を一時的に空ける。\n利用場面: `atk lane delete`や`atk lane create`が「選定原本が失効し、所有登録に選定情報が無い」と返したとき。--suspendは、レーン数が満枠でCI修正などのレーンを先に作る必要があるとき。\n中断（--suspend）: 自分が所有する現在のレーンを--laneで1件だけ指定する。一部のWIを`atk lane integrate`で統合・最終化済みで、未処置のWIが残るレーンだけを受け付ける。作業ツリーだけを解放し、branch・所有登録・選定の割当は残す。再開は同じ所有sessionで`atk lane create --integration-worktree <同じ統合先> --lane <同じ割当識別子> --selection-file <同じ選定YAML>`を実行し、空いている番号へ作業ツリーを作り直す（branchのHEADが中断時から変わっていれば拒否する）。中断前に、そのレーンで書き込む担当を止め、計画・再開位置とbranchのHEADを記録しておく。\n対象と出力: --session-idの所有sessionの登録（--laneで限定）ごとに、元branchとHEADを登録の`recovery`へ記録してから作業ツリーを解放し、recoveredとretainedの理由をJSONで返す。branchと所有登録は残し、回復済みの登録は固定作成先の所有判定と`atk lane delete`の回収対象から外れる。保持した登録がある場合は終了1、入力不正は2。\n前提: --suspendを除き、選定原本も所有登録の選定情報も無い登録に限る。所有一致、Git共通ディレクトリの一致、担当と外部プロセスの終了、未commit・未追跡の変更が無いことを確かめ、成立しない登録は保持する。組み込みの回復では、Gitで無視されていても回収可能と確認できないファイルがあれば、対象のパスを示して保持する。\n復元・後始末: 途中で失敗した登録は到達点を保持し、同じlane recoverで残る工程から続ける。残したbranchは`atk lane delete --list`の登録本文と本操作の結果から読める。",
        "epilog": "実行例:\n\n  atk lane recover --session-id <旧登録の所有session> --lane lane-01",
    },
    "atk lane report": {
        "summary": "レーン担当が相の区切りの報告を検証して保存する",
        "description": "レーン担当が相の区切りの報告を検証して保存する。\n\n目的: 常駐スケジューラー（`atk wi process-loop run`）がレーンの相を進める根拠を、担当の会話の終わり方に依らないファイルで受け取る。\n利用場面: スケジューラーが起動したレーン担当が、計画の準備（plan_ready）、統合準備（integration_ready）、統合の完了（integrated）、続行できない時（blocked）の区切りに達したとき。返却やturnの終了より先に保存する。\n対象と出力: --fileのJSONを報告の形（`--schema`）で検証し、Gitの事実（`head`がレーンのbranchの先端であること、integratedでは`integrated_head`を統合先branchが含み、所有登録の統合が`atk lane integrate`で完了していること）と、相ごとの必須欄（integration_readyのreviewとverification、integratedのintegrated_head、blockedのblocker）を確かめてから、所有登録と同じディレクトリの`reports/`へ1件のファイルとして保存する。保存したパスをJSONで返す。形と事実の誤りは項目ごとの理由を示して終了1で、何も保存しない。所有登録と報告のファイルを読めない時は終了2。\n前提: --recordは`atk lane create`が返した所有登録の絶対パス。\n復元・後始末: 保存した報告はスケジューラーが読み、同じ区切りを出し直しても相は1回だけ進む。報告は所有登録とともに`atk lane delete`の回収に従う。",
        "epilog": "実行例:\n\n  atk lane report --record <所有登録の絶対パス> --schema\n  atk lane report --record <所有登録の絶対パス> --file <報告のJSONの絶対パス>",
    },
    "atk review-table": {
        "summary": "レビュー指摘管理表（7列TSV）を操作する",
        "description": "レビュー指摘管理表（7列TSV）を操作する。\n\n目的: 実行レビューの指摘、指摘レベル、対応内容を7列のTSVへ排他的に記録し、指摘ごとの採否と対応を後から確かめられるようにする。保存済みの旧形式のレビュー指摘管理表も読み取る。\n利用場面: レビュー担当が指摘を追加するとき。レビューイーが応答を記録するとき。保存済みの旧レビュー結果を参照するとき。\n対象と出力: 現行のレビュー指摘管理表を読み書きし、保存済みの旧形式のレビュー指摘管理表は読み取り専用で扱う。private-notesの新旧の保存先にある表は直接更新できない。更新する場合は、`atk wi-processing-lists checkout <保存元の絶対パス>`で取得し、出力された表を更新してから`atk wi-processing-lists commit <取得先の絶対パス>`で保存する。サブコマンドを指定しない場合はサブコマンド一覧を標準出力へ書き、何も変更しない。\n前提: 表のパスは呼び出し元が指定する。同時更新は本コマンドが排他制御する。\n復元・後始末: 記録した行の取り消しは、表を保管するリポジトリのGit履歴から行う。",
        "epilog": "実行例:\n\n  atk review-table show <表のパス>\n\n列は`round`、`track`、`location`、`issue`、`level`、`response`、`no-response-reason`の順とする。対応要否は専用の列を持たず、`response`と`no-response-reason`のどちらが埋まっているかで表す。`level`は空か、`要件`、`仕様`、`詳細`、`実装`のいずれかとする。新しく記録する行では`track`に`exec-review`を指定する。`plan-review`、`implementation-review`、`plan-conformance`および`independent`は保存済みの表の読み取り互換として扱い、`implementation-review`は読み込み時に`exec-review`へ正規化する。保存済みの8列形式は`response-needed`を読み込みの対象から外す。保存済みの7列形式のうち5列目が`yes`・`no`の値域を持つ行は旧形式とみなし、`level`を空として`response-needed`を読み込みの対象から外す。",
    },
    "atk review-table init": {
        "summary": "空のレビュー指摘管理表を作成する",
        "description": "空のレビュー指摘管理表を作成する。\n\n目的: 行を持たない空の実行レビュー指摘管理表を作成し、作成したパスを標準出力へ書く。レビューの指摘と対応を同じ表へ記録し始められるようにする。\n利用場面: 実行レビューを開始する前に、処理対象WI一覧と同じstemの表、一覧の無いWIの直接実装の表、または原因commitに対応する計画がない処理のCI対応レビュー指摘管理表を用意するとき。\n対象と出力: 指定したパスへTSVファイルを作成する。同じパスに表が既にある場合は、何も変更せずに失敗する。\n前提: pathは一覧と同じディレクトリにある`<stem>.exec-review.tsv`。処理対象WI一覧が無い場合は、一覧の作業先直下にある`"
        + WI_REVIEW_TABLE_NAME_FORMAT
        + "`か`"
        + CI_REVIEW_TABLE_NAME_FORMAT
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
        "各要素は文字列location・issueが必須で、levelを指定する時は要件・仕様・詳細・実装から選ぶ。"
        "次は--round=2で受け付ける例（round 1では区分の行を省ける）。\n"
        '  [{"location":"対象の位置","issue":"指摘本文\\n類似見直し完了件数: 2\\n検収: 対象の入力で期待結果を確認する\\n区分: 新しい変更","level":"仕様"}]\n'
        "単数形の3オプションと配列入力は併用できない。"
        "指摘内容は`類似見直し完了件数:`を行頭に置き、同じ行へ類似見直しで確かめた箇所の件数を整数だけで書き、ラベルの行のほかに問題を書いた行を置く。"
        "2以上のroundでは`区分:`の行を1つ置き、同じ行へ修正に起因・前回の見落とし・新しい変更・要求追加のいずれか1つだけを書く（補足は別の行へ書く）。"
        "前回の指摘が残る区分「前回から残存」の行は、`atk review-table recheck`の対応不十分・未対応が登録するため、addでは受け付けない。"
        "exec-reviewの指摘には`検収:`を行頭に置き、同じ行へ修正後に実行できる確認を書く。CLIが新しい契約の印を付ける。"
        "指摘箇所が`担当の記録:`で始まる行は、これらのラベルを求めない。"
        "各ラベルに書く内容は`agent-toolkit:exec-review/references/review-record.md`「レビュー指摘管理表への登録」が定める。"
        "不正な入力は表を変更せず終了する。"
        "\n復元・後始末: 追加した行の応答は`atk review-table respond`で更新する。",
        "epilog": "実行例:\n\n  atk review-table add <レビュー指摘管理表の絶対パス> --round=1 --track=exec-review --level=詳細 --location-file=<対象箇所の絶対パス> --issue-file=<指摘原稿の絶対パス>",
    },
    "atk review-table respond": {
        "summary": "レビューイーの応答を更新する",
        "description": "レビューイーの応答を更新する。\n\n目的: `show`が出力した`row-id`で応答対象を一意に指定し、レビューイーの対応内容または対応不要理由を記録する。レビュー担当と委譲元が、各指摘への対応を確かめてから統合へ進めるようにする。\n利用場面: 指摘への採否を確定し、`show`で確認した短い`row-id`を使って対応内容か対応不要理由を記録するとき。\n対象と出力: 指定した表をロックして該当する行を更新する。保存済みの表から読み直した対応内容と対応不要理由のうち更新した方が、送信した本文（引き継いだ`再確認:`の行を含む）と一致するかを確かめる。有効な判定（`show --format=summary`が数える`atk review-table recheck`の判定）がある行は応答を変更できず、記録済みと同じ本文の場合だけ表を変更せず終了0とし、それ以外は表を変更せず非0で終了する。有効な判定でない`再確認:`の行は、記録する本文の末尾へ引き継ぐ。不一致では非0で終了し、差異の特定に必要な内容を標準エラーへ書く。特定できる行が無い場合と複数ある場合は失敗する。\n前提: 応答対象は`show`が出力した`row-id`で指定する。従来の`round`、`track`、`location`、`issue`による部分複合キー指定も互換の指定方法として利用できる。最新ラウンドの未応答指摘には、修正前に`--row-id`と`--decision-file`で採否を記録する。最終応答は`--response-file`か`--no-response-reason-file`の一方を指定する。判定前に記録済みの採否と応答を訂正する時は、`--decision-file`と訂正後の応答を同時に指定する。`--response-file`の本文は`違反を確認した規定:`・`類似見直し完了件数:`・`採用する修正範囲:`・`採用しない修正方針:`を、`--no-response-reason-file`の本文は`根拠の所在:`・`判断主体:`を、それぞれ行頭に置き、同じ行のラベルの後へ空でない内容を書く。新しい契約で登録したexec-reviewの指摘への`--response-file`には`検収結果:`も必要で、同じ行へ空でない内容を書く。旧行と対応不要理由には求めない。`類似見直し完了件数:`には確かめた箇所の件数を整数で書く。判断主体はメイン・レーン担当・統括・ユーザー・レビュー担当の1値を指定する。移管時は登録済みWIのファイル名を任意の`移管先:`へ1件書く。CLIは形式を検査し、登録確認は記録する担当が行う。ラベルの欠落・空値・重複、不正な判断主体と移管先は表を変更せず非0で終了する。各ラベルに書く内容は`agent-toolkit:exec-review/references/review-record-response.md`「レビュー指摘管理表への応答」が定める。\n復元・後始末: 誤った更新は、判定の前なら同じコマンドで正しい値へ上書きする。判定の後に修正を変えた場合も表の応答は変えない。変えた修正は、次の再レビューが前回のレビューHEADからの修正差分として確かめる。",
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
        "summaryはcurrent_round（同じtrackの指摘の行と有効な判定の最大のround。記録がなければ0）と"
        "next_round（その次のラウンド番号）を持つ1件のJSON。--round指定時は"
        "round・track・total_count・unanswered_count・answered_countも返す。"
        "未応答にはresponseとno-response-reasonがともに空の行と、新しい契約で登録した指摘に対応内容はあるが空でない`検収結果:`がない行を数える。過去ラウンドの応答は含めない。"
        "指定roundと同じtrackの過去roundにも指摘がある場合、previous_findingsの各要素へroundとrow_idsを返す。"
        "history_commandは全ラウンドの指摘と応答を読む公開操作、repetition_guidanceは反復原因の判定先を示す。"
        "過去の件数と同じ完成条件であることだけでは同じ指摘と判定せず、違反規定と発生条件を比較する。"
        "同じtrackの過去roundに指摘がある場合、直前の指摘roundをrecheck_round、その中で有効な`atk review-table recheck`の判定が無い"
        "レビュー担当の指摘行をrecheck_pending_row_ids・recheck_pending_count、判定別の件数をrecheck_countsで返す。"
        "有効な判定は、recheck_roundより後で指定round以前に記録したものに限り、対応不十分・未対応は"
        "判定と同じroundへrecheckがその指摘から登録した行を指すものに限る。"
        "1行に複数の有効な判定があれば、最も新しいroundの保存順で最後の判定を使う。"
        "エージェント環境の長い出力は全量を保存し、保存先と行数を返す。表は変更しない。\n"
        "前提: --trackと--roundで行を限定できる。summaryで--roundを指定する時は1以上とし、track省略時はexec-review。"
        "--row-id Nで保存順の既存識別子により1行を選び、--field decision、--field responseまたは--field no-response-reasonで対象の本文を取得できる。"
        "改行・日本語・引用符を保持し、保存JSONの加工を要しない。"
        "対象行が無い場合、--roundで指定したsummaryの各件数は0、tsvとjsonlは空の出力で終了0となる。\n"
        "復元・後始末: 読み取りだけを行うため不要。",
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
        "判定の根拠は書かない。対応不十分・未対応では、`--issue-file`へ`類似見直し完了件数:`の行（整数だけ）と残る問題を書いた行を書き、区分と元の指摘の行は書かない。exec-reviewの差戻しでは同じ本文に空でない`検収:`も書く。"
        "完了では`--issue-file`を指定しない。未記録の行は`show --format=summary`のrecheck_pending_row_idsで確かめる。"
        "\n復元・後始末: 誤った判定は、同じ行へ同じroundで正しい判定を再実行して直す。判定の行は追記され、集計は後の行を使う。"
        "そのroundで登録した行が未応答なら、対応不十分・未対応では同じ行を書き換え、完了ではレビュー担当の撤回として対応不要理由を書く。"
        "登録した行が応答済みなら、記録し直しは表を変更せず非0で終了する。前のroundの判定は記録し直せない。別のroundの判定と応答の他の行は残る。",
        "epilog": "実行例:\n\n  atk review-table recheck <レビュー指摘管理表の絶対パス> --row-id=<N> --round=<round> --verdict=完了\n"
        "  atk review-table recheck <レビュー指摘管理表の絶対パス> --row-id=<N> --round=<round> --verdict=対応不十分 "
        "--issue-file=<未解決の指摘原稿の絶対パス>\n\n実値の取得:\n\n  atk review-table show <レビュー指摘管理表の絶対パス>",
    },
    "atk review-table validate": {
        "summary": "レビュー指摘管理表を検証する",
        "description": "レビュー指摘管理表を検証する。\n\n目的: レビュー指摘管理表の列数、複合キー、応答の充足を検証する。応答の漏れや表の破損を残したまま修正や統合へ進むのを防ぐ。\n利用場面: レビューの収束を判定する前に、表の構造と未応答の行を確認するとき。\n対象と出力: 指定した表を読み取り、違反がある場合はその内容を標準エラーへ書いて非0の終了コードを返す。ファイルは変更しない。\n前提: `--allow-unanswered`を指定すると、未応答の行を許容して構造だけを検証する。\n復元・後始末: 読み取りだけを行うため不要。",
        "epilog": "実行例:\n\n  atk review-table validate <レビュー指摘管理表の絶対パス>",
    },
    "atk review-audit": {
        "summary": "自動レビューの未処置対象を取得し判定済みの識別子を記録する",
        "description": "自動レビューの未処置対象を取得し判定済みの識別子を記録する。\n\n目的: Copilot由来reviewとDependabotアラートの未処置対象を取得し、判定を確定したreview本文とアラートの識別子を対象リポジトリごとに記録する。\n利用場面: 監査前に対象を調べるとき、分類の確定後に識別子を記録するとき。\n対象と出力: GitHub APIと状態ディレクトリの`review-audit.json`を読み、markだけが記録を更新する。対象リポジトリの作業ツリーは変更しない。サブコマンドを指定しない場合は一覧を表示する。\n前提: リポジトリを`<owner>/<repo>`形式で指定する。\n復元・後始末: 記録が失われた場合は次回の監査が同じ分類を再導出する。",
        "epilog": "実行例:\n\n  atk review-audit pending --repo=ak110/dotfiles\n  atk review-audit mark --repo=ak110/dotfiles 123456789",
    },
    "atk review-audit list": {
        "summary": "判定済みの識別子を列挙する",
        "description": "判定済みの識別子を列挙する。\n\n目的: 指定したリポジトリについて記録済みの識別子を列挙する。任意の--revisionへ40桁16進SHAを指定すると、小文字へ正規化した同じ確認SHAで有効なDependabot記録と従来のCopilot記録を返す。review識別子を昇順で並べ、続けて`dependabot:<番号>`を番号の昇順で並べる。\n利用場面: 自動コードレビュー監査が、取得したreview本文から判定済みのものを除くとき。\n対象と出力: 状態ディレクトリの`review-audit.json`を読み取り、標準出力へ識別子を1件1行で書く。エージェント環境の長い出力は生成側が全量を保存して保存先と行数を返す。記録が無い場合は何も書かず終了コード0で終わる。ファイルは変更しない。\n前提: `--repo`へ`<owner>/<repo>`形式のリポジトリを指定する。\n復元・後始末: 読み取りだけを行うため不要。",
        "epilog": "実行例:\n\n  atk review-audit list --repo=ak110/dotfiles --revision aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    },
    "atk review-audit pending": {
        "summary": "未処置のCopilot review・未解決threadがあるPRと未判定のDependabotアラートを取得する",
        "description": "未処置のCopilot review・未解決threadがあるPRと未判定のDependabotアラートを取得する。\n\n目的: GitHub APIから未判定のCopilot由来reviewと未解決のCopilot由来review threadと、openで未判定のDependabotアラートを取得し、監査の起動要否を判定する。\n利用場面: process-wiの監査担当を起動する前、merge-prで対象PRを判定する前、またはatk wi process-loopの待機中確認。\n対象と出力: 未処置対象が0件の場合も含め、標準出力へreviews、threads、dependabot、各件数（counts.reviews・counts.threads・counts.dependabot）を持つJSONを1行で出力する。エージェント環境では量によらず生成元でJSONを保存し、保存先と件数・Dependabotの取得状態を表示する。監査担当にはその保存先を直接渡せる。dependabotはstatus（available・disabled・unauthorized）とalertsを持ち、openのアラートが1件以上ある取得成功時は、default_branchとrevisionに対象ブランチ名と固定SHAを返し、各アラートは番号、manifest_path、パッケージ、エコシステム、修正済みのバージョン（無い場合はnull）、判定区分categoryを持つ。categoryはマニフェストがGitHub APIの`default_branch`で指定されたbranchに実在しなければinaccurate（誤検知）、実在すればmanifest_presentとする。Dependabotアラート機能が無効なリポジトリはstatus=disabled、権限不足の403はstatus=unauthorizedと応答本文のmessageを出力し、いずれも件数0で終了コード0とする。その他の取得失敗、応答の不正とpagination未終了は非0で終了する。記録と対象リポジトリは変更しない。\n前提: `--repo`へ`<owner>/<repo>`形式のリポジトリを指定し、gh認証が有効であること。\n復元・後始末: 読み取りだけを行うため不要。",
        "epilog": "実行例:\n\n  atk review-audit pending --repo=ak110/dotfiles\n\nDependabotの却下（誤検知・是正済みと判定したアラート）:\n\n  gh api --method PATCH 'repos/<owner>/<repo>/dependabot/alerts/<番号>' -f state=dismissed -f dismissed_reason=inaccurate -F dismissed_comment=@<コメントのファイル>\n\n応答のnumberが番号と一致しstateがdismissedであることを確かめてから、`atk review-audit mark --repo=<owner>/<repo> --revision <dependabot.revision> dependabot:<番号>`で記録する。反映待ち・要修正はopenのまま同じ形でmarkする。",
    },
    "atk review-audit mark": {
        "summary": "判定済みの識別子を記録する",
        "description": "判定済みの識別子を記録する。\n\n目的: 分類を確定したreviewとDependabotアラートの識別子を記録し、次回以降の判定対象から除く。\n利用場面: 自動コードレビュー監査が、是正済みまたは根拠付き対応不要と分類したreview本文と、判定したDependabotアラートを記録するとき。\n対象と出力: 状態ディレクトリの`review-audit.json`を排他更新し、今回指定した識別子だけを重複なく、`atk review-audit list`と同じ順で標準出力へ書く。任意の--revisionへ確認した40桁16進SHAを指定すると、小文字へ正規化してDependabot判定をその確認SHAに記録する。同じ確認SHAでpendingから除外し、GitHub APIのdefault_branchが指すブランチの更新後は再判定する。無revision形式も受理するが確認SHAの無いDependabot記録はpending除外に使わず、確認SHA付きの記録を壊さない。Copilotの日時記録は維持する。Dependabotアラートは`dependabot:<番号>`で記録し、reviewの識別子と区別する。\n前提: `--repo`へ`<owner>/<repo>`形式のリポジトリを、位置引数へreviewの正の整数の識別子または`dependabot:<番号>`を1件以上指定する。\n復元・後始末: 記録の削除手段は設けない。`review-audit.json`を削除すると全記録が失われ、次回の監査が全件を再判定する。",
        "epilog": "実行例:\n\n  atk review-audit mark --repo=ak110/dotfiles --revision aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa 123456789 dependabot:48",
    },
}
