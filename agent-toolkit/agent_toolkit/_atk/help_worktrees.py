REVIEWED_HEAD_RULE = "実行レビューの後の差が、統合先の変更への追随だけの競合の解消か、レビュー担当が`再レビュー: 不要`とした指摘の直しだけなら、レビューを取り直さず、検証した今の先端を渡す（統合先やレビューを受けた変更どうしの自動のマージと、コミットメッセージだけの訂正はコマンドが見分ける）。"

WORKTREES_HELP: dict[str, dict[str, str]] = {
    "atk lane list": {
        "summary": "全セッションのレーン登録と前回の回収結果を一覧表示する",
        "description": (
            "全セッションのレーン登録と前回の回収結果を一覧表示する（`atk lane delete --list`と同じ読み取り専用操作）。\n\n"
            "目的: 稼働中・残存中のレーン登録を安全に確認する。\n"
            "利用場面: レーンの割り当て状況や残存資源を確認するとき、上限が埋まった時に各割当の保持理由を確認するとき。\n"
            "対象と出力: 登録一覧をJSONで標準出力へ返す。"
            "削除は行わない。"
            "`--summary`を付けると割当ごとの状態と`atk lane delete`での扱い（保持理由など）を読み取りだけで1件1行のJSONで返す。\n"
            "`--repo`を付けると、その統合先の割当だけを返す（付けなければ全ての統合先の分）。"
            "`--summary`のない出力では、`--repo`で登録外の資源の候補（`orphan_candidates`）も返す。\n"
            "復元・後始末: 読み取り専用のため不要。"
        ),
        "epilog": (
            "実行例:\n\n  atk lane list\n  atk lane list --summary --repo /path/to/repo\n  atk lane list --repo /path/to/repo"
        ),
    },
    "atk lane": {
        "summary": "レーン資源の作成と回収を管理する",
        "description": (
            "レーン資源の作成と回収を管理する。\n\n"
            "目的: 専用worktree・ブランチを、リポジトリ・統合先ごとの固定の枠（lane-01〜上限）と、その枠を使うWIの割当で登録し、使い終えた資源を持ち主のセッションに依らず回収する。\n"
            "利用場面: process-wiとprocess-loopのレーンを準備し、仕上がりを渡し、回収するとき、残存資源を再回収するとき。\n"
            "対象と出力: createは準備済み資源とrecord_path、表示番号display_lane、deleteはremoved・retainedとresult_pathをJSONで返す。"
            "登録は状態ディレクトリのlanes/<リポジトリと統合先の識別子>/へ置き、回収結果は専用資源の外のmanaged-tempへ保存する。"
            "delete --listは登録を読み、削除しない（--repoを付けなければ全ての統合先の分）。"
            "delete --lane <割当識別子>は指定した割当だけを同じ条件で回収する。\n"
            "前提: ローカル資源への書き込む操作（create・delete --suspend/--discard/--force）は、割当のWIを同一ホストの別のセッションが所有していれば拒否する（--wiの縮小で外す場合は稼働がないことを確認して--forceを付ける。"
            "別ホストが所有するWIは通常の--wi縮小で外せる）。"
            "submitは別ホストを含む他のセッションが所有するWIがあれば拒否し、縮小手順を案内する。"
            "操作するセッションは環境から解決し、--session-idで指定もできる。\n"
            "復元・後始末: 利用が終わった割当をdeleteで回収する。"
            "保持した対象は結果の理由を解消してdeleteを再実行する。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk lane create --repo <リポジトリの絶対パス> --base-branch develop --lane lane-01 --wi <WI>\n"
            "  atk lane delete"
        ),
    },
    "atk trial-worktree": {
        "summary": "試行用worktreeを所有者と処分条件の登録付きで作成・回収する",
        "description": (
            "試行用worktreeを所有者と処分条件の登録付きで作成・回収する。\n\n"
            "目的: レビュー・検証・測定・評価のために一時的に作るworktreeと専用ブランチを、作成時に所有者と処分条件へ対応付け、使い終えたら回収する。\n"
            "利用場面: 対象worktreeを変えずに別のHEADで検証・測定するとき、レーン内の群に分けて実装するとき。"
            "レーン本体（atk lane create）、レーン外の隔離実装、ユーザーが任意に作るworktreeには使わない。\n"
            "対象と出力: createはmanaged-temp内に作成し、id・path・refをJSONで返す。"
            "finishは処分の可否を照合してGitで除去し、path・removed・reasonをJSONで返す。"
            "登録は状態ルートの.sweep/trial-worktrees/へ置く。\n"
            "前提: 所有者は祖先の対話CLI本体（取得できなければ--owner-pid）。"
            "無視対象のファイルは試行の生成物として捨て、追跡ファイルの変更・未追跡ファイル・合成コミットは--discardを指定したときだけ捨てる。\n"
            "復元・後始末: 所有者の終了や中断で残った試行は、managed-tempの日次掃引とatk lane deleteが同じ判定で再試行する。"
            "取り込み済みで、変更も、refからたどれなくなったコミットもない試行は、所有者と消費者の終了後に回収する。"
            "残る変更は--holdでも終了確認から7日後にrefs/atk-trial-archive/<id>に控えて回収する。"
            "控えは30日間、git show refs/atk-trial-archive/<id>:<ファイル>で読める。"
            "Gitのロック、稼働中の利用、記録後の変更、別のworktreeやrefからの参照がある試行は保持する。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk trial-worktree create <managed-temp内の絶対パス> --repo <元のworktree> --base <完全OID>\n"
            "  atk trial-worktree finish <id> --expected-path <作成先の絶対パス>\n"
            "  atk trial-worktree finish <id> --discard --expected-path <作成先の絶対パス>"
        ),
    },
    "atk trial-worktree create": {
        "summary": "試行用worktreeを作成して所有者と処分条件を登録する",
        "description": (
            "試行用worktreeを作成して所有者と処分条件を登録する。\n\n"
            "目的: Gitの共通ディレクトリ、作成先、初期OID、専用ref、所有者を、worktreeの作成前に登録する。\n"
            "利用場面: レビュー対象HEADや測定用の基点を、元のworktreeを変えずに取り出すとき。\n"
            "対象と出力: --branchを指定すると専用ローカルブランチrefs/heads/atk-trial/<id>を作り、省略するとdetachedで作る。"
            "--discardを指定すると、finishを経ずに残った場合も試行内の変更を捨てて回収してよいと登録する。"
            "id・path・refをJSONで返す。"
            "--commands-fileを指定すると、atk lane createと同じprepare手順を元のworktreeで実行し、{worktree}へ作成先を渡して、出力の保存先をprepareに加える。"
            "失敗すると試行を残して終了1を返す。"
            "準備を持つプロジェクトで実行しなかった時は、標準エラーで知らせる。\n"
            "前提: 作成先はmanaged-temp内の未存在のパスで、親ディレクトリが存在すること。"
            "別のworktreeや既存の試行と重ねない。\n"
            "復元・後始末: 使い終えたらfinishで回収する。"
            "作成の途中で中断した場合も、登録から作成した範囲だけを再試行で回収する。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk trial-worktree create <managed-temp内の絶対パス> --repo <元のworktree> --base <完全OID>\n"
            "  atk trial-worktree create <managed-temp内の絶対パス> --branch --hold\n"
            "  atk trial-worktree create <managed-temp内の絶対パス> --base <完全OID> --discard\n"
            "  atk trial-worktree create <managed-temp内の絶対パス> --commands-file <手順ファイルの絶対パス>"
        ),
    },
    "atk trial-worktree finish": {
        "summary": "試行用worktreeの使用を終え、処分条件を満たせば回収する",
        "description": (
            "試行用worktreeの使用を終え、処分条件を満たせば回収する。\n\n"
            "目的: 所有者の使用終了を記録し、Gitの登録・refと稼働中の利用を照合してから、Gitでworktreeを除去し専用refを削除する。\n"
            "利用場面: 試行の消費工程（検証、結果の受領、採点など）がすべて終わったとき。\n"
            "対象と出力: 位置引数にcreateが返した32桁の16進IDまたは登録済みの作成先パスを受け取り、回収結果をJSONで返す。"
            "--discardで変更・未追跡ファイル・未取り込みのコミットのある試行を回収した時は、30日間の控えのref・期限・復元のコマンドをarchiveで返す（無視対象のファイルとサブモジュール内の変更は控えに含めない）。"
            "HEADから外れてどのrefからもたどれないコミットも控えに含め、そのOIDをarchiveのcommitsで返す。\n"
            "前提: --discardは試行の中の追跡ファイルの変更・未追跡ファイル・未取り込みの合成コミットが要らないときだけ指定する。"
            "--discardで記録した状態から後で変わった内容は保持する。"
            "--holdで作った試行は--consumedが必要。\n"
            "復元・後始末: 誤って回収した内容は、archiveのrestoreのコマンドで取り出す。"
            "未コミットだった内容は控えのコミットの中身にあり、ステージ済みの内容が作業中と違えばその第2親にある。"
            "保持された試行は理由を解消して同じfinishを再実行するか、日次掃引の再試行に任せる。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk trial-worktree finish <id> --expected-path <作成先の絶対パス>\n"
            "  atk trial-worktree finish <作成先の絶対パス> --consumed --discard"
        ),
    },
    "atk worktree-stash": {
        "summary": "worktree固有refへ変更を退避する",
        "description": (
            "worktree固有refへ変更を退避する。\n\n"
            "目的: 複数のworktreeが共有する`refs/stash`を直接操作せず、退避物をworktree固有のrefへ記録して安全に扱う。\n"
            "利用場面: 並行して別のworktreeが動く環境で、承認された退避が必要になったとき。\n"
            "対象と出力: 現在のworktreeの未コミット変更と未追跡ファイルを`refs/worktree/<ラベル>`へ記録し、またはそのrefを削除する。"
            "共有する`refs/stash`は変更しない。\n"
            "前提: カレントディレクトリがGitの作業ツリーであること。"
            "private-notesの作業ツリーでは実行しない。\n"
            "復元・後始末: 復元は`git stash apply --index refs/worktree/<ラベル>`で行い、不要になったrefは`atk worktree-stash drop`で削除する。\n"
            "GC保護と回収: saveは退避を共有refでも保護する。"
            "復元後のdropは固有refと対応する共有保護を回収する。"
            "update-dotfilesはプル前に旧update-dotfiles退避を保護し、今回の退避だけ復元成功後に回収する。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk worktree-stash save --label <ラベル>\n"
            "  git stash apply --index refs/worktree/<ラベル>\n"
            "  atk worktree-stash drop refs/worktree/<ラベル>\n\n"
            "private-notesリポジトリの作業ツリーは本コマンドの対象にしない。"
            "private-notesの未コミットのキュー操作は`atk wi commit`で確定する。"
        ),
    },
    "atk worktree-stash save": {
        "summary": "現在worktreeの変更をworktree固有refへ退避する",
        "description": (
            "現在worktreeの変更をworktree固有refへ退避する。\n\n"
            "目的: 現在のworktreeの未コミット変更と未追跡ファイルを、worktree固有のref`refs/worktree/<ラベル>`へ記録し、作業ツリーから外す。"
            "共有する`refs/stash`は使わない。\n"
            "利用場面: 複数のworktreeが並行する環境で退避が必要なとき。"
            "通常の`git stash push`は全worktreeが共有する`refs/stash`を動かすため用いない。\n"
            "対象と出力: Git共通ディレクトリの固定ロックを取得し、退避をworktree固有refへ記録し終えてから、記録と同じ内容のファイルだけを作業ツリーから外す。"
            "退避の間に加わったファイルと編集は作業ツリーに残し、編集されたファイルを標準エラーへ示す。"
            "記録したref名を標準出力へ書く。"
            "退避の対象がない場合と同じ名前のrefが既にある場合は終了コード2を返す。\n"
            "前提: `--label`はrefとして有効な文字列で指定する。"
            "private-notesリポジトリの作業ツリーでは実行できない。\n"
            "復元・後始末: `git stash apply --index refs/worktree/<ラベル>`で復元し、不要になったら`atk worktree-stash drop refs/worktree/<ラベル>`で削除する。"
            "途中で失敗した場合は、外した変更を作業ツリーへ戻して退避を消す。"
            "戻せないファイルがあれば退避を残し、戻すコマンドを標準エラーへ書く。\n"
            "GC保護: 作成した退避はworktreeとラベルごとの共有refでも保護する。"
            "2つのrefを記録できなければ、作業ツリーを変えずに失敗する。"
        ),
        "epilog": "実行例:\n\n  atk worktree-stash save --label=before-rebase",
    },
    "atk worktree-stash drop": {
        "summary": "指定した退避を削除する",
        "description": (
            "指定した退避を削除する。\n\n"
            "目的: worktree固有refまたは共有stashの退避物を、固定ロック下で現在指しているOIDを解決してから削除する。\n"
            "利用場面: 復元済み、または不要と判断した退避物を取り除くとき。\n"
            "対象と出力: Git共通ディレクトリの固定ロックを取得し、指定した識別子が現在指すOIDを解決する。"
            "worktree固有refは解決したOIDを条件に削除し、その間に他の処理がrefを書き換えていた場合は削除せず失敗する。"
            "共有stashは`git stash drop`で削除する。"
            "削除した識別子を標準出力へ書く。"
            "識別子が存在しない場合は終了コード2を返す。\n"
            "前提: 識別子は`refs/worktree/<ラベル>`か`stash@{<番号>}`の形式で指定する。"
            "private-notesリポジトリの作業ツリーでは実行できない。\n"
            "復元・後始末: 削除した退避物は復元できない。"
            "復元が必要な内容は、削除の前に`git stash apply`で取り出す。\n"
            "共有保護の回収: 固有refを先に削除してから対応する共有保護を削除する。"
            "途中失敗で共有保護だけ残った場合も同じ識別子で再試行できる。"
            "他worktreeの同ラベル退避は変更しない。"
        ),
        "epilog": "実行例:\n\n  atk worktree-stash drop refs/worktree/before-rebase",
    },
    "atk lane submit": {
        "summary": "レーンの仕上がりを渡す（取り込むか、ブランチをプッシュして渡す）",
        "description": (
            "レーンの仕上がりを渡す。"
            "レーンの作業ツリーの中で、引数なしで実行する。\n\n"
            "目的: レビューを終えた変更を統合先へ取り込み、割り当てたWIの採否まで終える。\n"
            "すること: 割当のWIごとの扱いをコミットのWI:の行とWIの状態から決める。"
            "マージキューを使うリポジトリと、取り込みを別の場所が担当するリポジトリでは、ブランチをプッシュして検証の合格を待ち（45分ほどかかることがある）、マージ用AWIにして返す。"
            "ほかでは統合先を取り込み、レーンの準備コマンドがあれば実行し直してから検証し、統合先へ取り込んでWIの採否を記録する。\n"
            "扱いが実際と違うWIだけを--adopt・--reject・--return・--continue・--leaveで指定する。"
            "--check-onlyは、何も変えずに扱いを示し、渡す前に分かる誤りを確かめる。\n"
            "止まる時: 実行レビューの後に変更が変わった、WI:の行の付け忘れが疑われる、統合先と競合した、検証が要る時は、理由と次の操作を示して終える。"
            "直して同じコマンドを再実行すれば、終えた操作を繰り返さずに続く。\n"
            "出力: WIごとの扱い（treatments）、先端、ブランチ、結果のファイル（report）、次の操作のJSON。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk lane submit --check-only\n"
            "  atk lane submit\n"
            "  atk lane submit --reject '<WI1>=<理由>' --adopt <WI2>\n"
            "  atk lane submit --lane lane-01"
        ),
    },
    "atk lane queue": {
        "summary": "渡された変更を、取り込む順に並べて返す",
        "description": (
            "渡された変更を、取り込む順に並べて返す。\n\n"
            "目的: マージキュー担当が、次に取り込む変更を決める。\n"
            "`--target-branch`を省くと、対象リポジトリに登録した既定ブランチを使う。"
            "ブランチ登録がなければ、process-loopに登録した作業ツリーが追跡するoriginのブランチを使う。"
            "決められない時は`--target-branch`で指定する。\n"
            "利用場面: マージキューを使う設定のリポジトリで、候補を作る前と、入れるのを断られた後。\n"
            "対象と出力: 統合先（target_branch）とその先端（base）と、入れられる変更（entries。"
            "取り消し、high、古い順）、担当へ戻す変更（unfit）、割り当て中・保留・待ちのある変更（waiting）をJSONで返す。"
            "entriesのlandedは、統合先に入ったがWIの採用が残る変更を示し、landで終える。\n"
            "前提: originから取得できる。"
            "何も変えない。\n"
            "取り消しの渡し方: 公開済みの変更を取り消すコミットを専用のAWIで渡す時は、atk lane submitの--resultのファイルに`取り消すcommit: <完全OID>`を行頭から1行で書く。"
            "列の先頭に並び、revertがtrueになる。"
            "レビュー済みの先端（`先端: <完全OID>`の行）はsubmitが書く。"
        ),
        "epilog": "実行例:\n\n  atk lane queue --target-branch develop",
    },
    "atk lane land": {
        "summary": "検証に合格した候補だけを、統合先へ入れてWIを採用にする",
        "description": (
            "検証に合格した候補だけを、統合先へ入れてWIを採用にする。\n\n"
            "目的: 確かめていない変更が統合先へ入ることを防ぐ。\n"
            "利用場面: 作業ツリーのHEADに、最新の統合先へマージキューのブランチをマージした候補がある時。\n"
            "対象と出力: ブランチとWIの状態、マージが自動の結果と同じか、含まれるWIを確かめ、[tool.agent-toolkit.merge-queue]の検証コマンドを候補に対して実行する。"
            "合格すればoriginの統合先へプッシュし、入れたWIを採用にする。"
            "carryの設定があり、検証の間に統合先へ入ったものがリリースの採番の戻しなどだけなら、合格した候補と合わせて入れる。"
            "結果をJSONで返す。\n"
            "前提: 公開担当の場所で実行し、未コミットの変更がない候補の作業ツリーを--worktreeに指定する。"
            "条件を外す指定はない。\n"
            "復元・後始末: 途中で止まったら同じ引数で再実行する。"
            "プッシュまで済んでいれば、採用だけを続ける。"
        ),
        "epilog": "実行例:\n\n  atk lane land --worktree <候補の作業ツリー> --target-branch develop --base <base> --branch <ブランチ1> --branch <ブランチ2>",
    },
    "atk lane unqueue": {
        "summary": "取り込めない変更をマージキューから外し、理由を付けて担当へ戻す",
        "description": (
            "取り込めない変更をマージキューから外し、理由を付けて担当へ戻す。\n\n"
            "目的: 壊れた変更だけを外し、残りを進める。\n"
            "利用場面: 競合したブランチ、1本で検証に落ちたブランチ、マージキューがunfitとしたブランチ。\n"
            "対象と出力: ブランチのWI全件からmerge_branchを外し、ブランチの名前と理由を本文に書いて優先度をhighにする。"
            "戻した回数（returns）をJSONで返す。\n"
            "前提: 公開担当の場所で実行する。"
            "ブランチは消さないので、次のレーンが続きから直せる。"
        ),
        "epilog": "実行例:\n\n  atk lane unqueue --target-branch develop --branch <ブランチ> --reason-file <理由のファイル>",
    },
    "atk lane create": {
        "summary": "レーン専用資源を準備して割当を登録する",
        "description": (
            "レーン専用資源を準備して割当を登録する。\n\n"
            "目的: レーン専用の作業ツリーとブランチを作り、割り当てるWIを着手（processing）にして登録する。\n"
            "利用場面: レーン担当の起動前、作業中の割当変更、止まったレーンの再開。\n"
            "対象と出力: 作業ツリー・ブランチ・表示番号・所有登録（record_path）をJSONで返す。"
            "同じ割当識別子の登録があれば再利用する。"
            "再利用時に今回着手したWI（started_wis）があれば、稼働中のレーン担当（実行者を除く）へ自動で知らせ、"
            "notificationに到達結果と次の操作を示す。通知に失敗しても着手は有効で、再実行では再送しない。"
            "待ちがあって着手しなかったWIはnot_started_wis、別の担当が処理中で外したWIはdropped_wisに示す。\n"
            "前提: レーン数は上限（候補10件につき1本、最大は4か論理CPU数の半分の大きい方）までで、空きがなければ終了2で使用中の割当を示す。"
            "--commands-fileを省くと、統合先の基点にあるscripts/lane-commands.jsonの手順で準備し、使った手順をcommands_sourceに示す。\n"
            "復元・後始末: 失敗しても資源と登録は残るので、同じコマンドで続ける。"
            "使い終えたらatk lane deleteで回収する。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk lane create --integration-worktree <統合先の作業ツリー> --lane lane-<先頭のWIのID> --wi <WI1> --wi <WI2>\n"
            "  atk lane create --repo <リポジトリの絶対パス> --base-branch <統合先ブランチ> --lane lane-01 --wi <WI1> --wi <WI2>"
        ),
    },
    "atk lane delete": {
        "summary": "使い終えたレーン資源を割当ごとに判定して回収する",
        "description": (
            "使い終えたレーン資源を割当ごとに判定して回収する。\n\n"
            "使い終えたレーンの作業ツリー・ブランチ・登録を片付ける。"
            "利用中の資源、処理中のWIがある割当、統合先から辿れない成果は残し、理由を`retained`に示す。\n"
            "使う形: `--list --summary`で確かめ（削除しない）、`--lane <割当>`で1件を回収する。"
            "同じ名前が複数あれば`--repo`か`--record`で1件に限る。"
            "未回収があると終了1、入力不正は2。\n"
            "中断: `--suspend --lane <割当>`は、一部のWIを取り込んだ割当の作業ツリーだけを外して番号を空ける。"
            "ブランチと登録は残る。"
            "担当を止めて変更をコミットした後に使い、残りは同じ引数の`atk lane create`で再開する。\n"
            "登録外: `atk lane list --repo <統合先>`で確かめた作業ツリーかブランチを、`--repo <統合先> --orphan <対象>`で指定して回収する。\n"
            "失うもの: 通常の回収は、成果が統合先にあると確かめた後、Gitの無視対象のファイルを作業ツリーごと消す。"
            "未コミット・未追跡の変更と、中断中のGit操作があれば残す。"
            "`--discard`は不要と確定した割当の指定で、未取り込みの成果も捨て、未処置のWIをinboxへ戻す。"
            "戻せないので、先に成果が要らないことを確かめる。\n"
            "残るもの: 稼働中の担当、主・統合先の作業ツリー、upstreamのあるブランチはどの指定でも消さない。"
            "途中で失敗しても同じ操作で続けられる。"
        ),
        "epilog": (
            "実行例:\n\n"
            "  atk lane delete --lane lane-01\n"
            "  atk lane delete --lane lane-01 --repo <統合先worktreeの絶対パス> --discard\n"
            "  atk lane delete --repo <統合先worktreeの絶対パス> --orphan <worktreeの絶対パス>\n"
            "  atk lane delete --list\n"
            "  atk lane delete --list --summary --repo <統合先worktreeの絶対パス>"
        ),
    },
}
