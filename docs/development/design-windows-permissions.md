# Windowsの昇格と状態ディレクトリの権限の設計記録

[設計記録の索引](design.md)

## 所有者だけが使うディレクトリの作成

状態ディレクトリとmanaged-tempは、Windowsでは親（ユーザーprofile配下）から継承するACLで作る。
Windowsの`os.mkdir`と`tempfile.mkdtemp`は0o700のとき`D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;OW)`の保護付きDACLを付ける。
OWNER RIGHTSは対象の所有者を指し、昇格したプロセスが作ったファイルの所有者は`BUILTIN\Administrators`になるため、同じユーザーの非昇格のプロセスが読めなかった（2026年11月19日、管理サービスの世代索引で発生）。
ユーザーprofile配下の継承するACLはユーザー・SYSTEM・Administratorsに限られるため、継承に任せても他のユーザーへは公開しない。
作成後に保護付きDACLを継承へ付け替える案は、作成のたびにACLの操作と失敗の分岐が加わるため採らない。

## 読めない状態ファイルの修復

2026年11月19日、sthenoには、所有者がユーザーでSYSTEMとAdministratorsだけを許す保護付きのACL（`O:<ユーザー>D:P(A;;FA;;;SY)(A;;FA;;;BA)`）の項目と、その形のディレクトリから継承した子が4,985件残った。
非昇格の管理サービスは世代索引を読めずに起動できなかった。
従来の実装が設定したACEを明示したディレクトリだけを対象にした判定は、この形を直さなかった。
そのため`update-dotfiles`の更新後処理で、同じユーザーの通常のプロセスが読めない項目も継承へ戻す。

外部の仕様と観測は次のとおりである。

- OWNER RIGHTSのACEがなければ、所有者は暗黙にREAD_CONTROLとWRITE_DACを持つ（Microsoftの資料「Owner of a New Object」と、MS-DTYPのOWNER_RIGHTSの定義）。
  所有者がユーザーの項目を非昇格の実行で戻せることは、Administratorsを拒否専用にしたtokenを使うWindowsのCIで確かめた。
- `CreateFileW`は要求にSYNCHRONIZEを加え（`FILE_FLAG_OVERLAPPED`を付けても同じ）、所有者の暗黙の権限だけでは開けなかった。
  そのため`NtOpenFile`でREAD_CONTROL・WRITE_DAC・FILE_READ_ATTRIBUTESだけを求めて開く。
  FILE_READ_ATTRIBUTESは、ACLが許可しなくても親ディレクトリを列挙できる呼び出し元に許可された（2026年11月19日、WindowsのCI）。
- 非昇格のtokenで親の保護を外すと、OSは書けない配下を更新しないまま成功を返す。
  全項目を走査するため、残った配下も同じ走査で見つかる。
- `icacls /reset /T`はjunctionの先までたどりうるため案内しない。
- 継承したOWNER RIGHTSのACEも対象にした実装は、WindowsのCIで更新検証のhomeが`tempfile.mkdtemp`の配下にあり、戻した後も全配下を対象と誤認して2823件の配下ごとに走査と再計算を繰り返し、93.7秒かかった。
  明示したACEだけを対象にした実装は5件を戻して5.7秒で終えた。
- 親が自動継承の印を持たないと、`GetFileSecurityW`が返すOSの記録では継承したACEにも`ID`が付かず、明示したACEと区別できない（2026年11月19日、sthenoで観測）。
  `GetNamedSecurityInfoW`は`ID`を補うが1項目あたりの所要が約2倍のため使わず、保護の有無で判定する。
- OSの継承の再計算がjunctionの先のACLを変えないことをCIで確かめた。
  WindowsのCIでは空のディレクトリ5051件の走査とACLの読み取りが0.62秒だったため、更新のたびに走査する。

変更する対象は、reparse pointをたどらずに開いたハンドルで判定し直し、同じハンドルで変更する。
昇格した実行の判定と変更の間に、非昇格のプロセスが対象をjunctionへ差し替えても、差し替え先のACLを変えないためである。
ディレクトリを戻した時のOSによる配下の継承の再計算が、ハードリンクを通じてroot外の実体のACLを変えうる点は対処していない（推論、未検証）。
修復を管理サービスの起動時に行う案は、起動の上限30秒の内側で配下全体を走査することになり、昇格した実行が書く前に戻す順序も保証できないため採らない。

## 昇格した更新での管理サービスの扱い

この版は管理サービスを起動しないため、昇格した実行が管理サービスを公開して非昇格の会話から使えなくなる問題は起きない。
UACの管理者承認モードのWindowsで、昇格したプロセスから`update-dotfiles`を実行した回は、更新の前から残る管理サービスの片付けを省き、次の非昇格の実行へ延ばす。
非昇格のプロセスが使う管理サービスを、昇格したプロセスからは接続して確かめられないためである。
判定にSSHのログオンのtokenの種類を使わないのは、それで通常のプロセスの昇格を判別できるかを確かめていないためである。

`update-dotfiles`自体は昇格した実行を拒否しない。
GitHub ActionsのWindows runnerは昇格したtokenで初回導入と旧コミットからの更新を検証し、SSHからの更新も昇格したtokenで動くためである。
状態ディレクトリは継承するACLで作るため、昇格した実行が書いたファイルも同じユーザーの非昇格のプロセスが読める。
SSHの昇格したtoken（High Mandatory Level）ではRedirectionGuardが有効になり、非昇格のユーザーが作ったjunctionをたどれず`WinError 448`になった（別の作業の調査）。
修復の工程はjunctionをたどらないため影響を受けないが、ほかの工程は昇格した実行で同じ形の失敗を起こしうる。

## SSHからの非昇格の実行

`ssh-unelevated`（`pytools/ssh_unelevated/`）は、予定タスク（`LogonType Interactive`、`RunLevel Limited`）を一時登録して、ログオン中のユーザーの対話セッションで実行する。
鍵認証のsshのセッションのtokenはネットワークのログオン（`NT AUTHORITY\NETWORK`）でHigh Mandatory Levelになる。
タスクのtokenは対話のログオン（`NT AUTHORITY\INTERACTIVE`、`CONSOLE LOGON`）でMedium Mandatory Levelになり、作ったファイルの所有者はユーザーだった（2026年11月19日、sthenoで観測）。
sshのセッションは既に管理者の権限を持つため、任意のスクリプトを非昇格で実行できても新しい権限は加わらない。

採らなかった案は次のとおりである。

- `runas /trustlevel`: sshのセッションのtokenから制限付きのtokenを作り、対話のログオンのtokenにはならない（呼び出し元のtokenを制限する仕組みからの推論。sshから試した起動では結果を回収できなかった）。
- sthenoに定義した更新・診断のジョブを名前で起動する案: 確認の内容が変わるたびにdotfilesの変更が要る。
- 起動部の`[Console]::In`のまま、本文の長さを先に送るか、改行までを読む方式: 読み始めた時点でパイプが空なら、`[Console]::In`と同じ待ちに入る。
- P/Invokeの`Add-Type`で標準入力のハンドルを得る案: 実行ごとにC#のコンパイルが要る。

### 起動部の標準入力の観測

2026年11月19日のsthenoで、Windows PowerShell 5.1の`[Console]::In`は次のとおり止まった。

- 手元が接続から3秒後に本文を送る条件で、`ReadToEnd`は5回中5回、`ReadLine`も5回中5回止まった。
  本文をすぐ送り3秒後に標準入力を閉じる条件でも、`ReadToEnd`は10回中10回止まった。
  FileStreamは同じ2条件の計20回すべてで、本文とEOFが届いた時点で読み終えた。
- `ssh-unelevated`を8件同時に実行し続けた条件では、修正前の起動部は200回のうち8回が手元の上限まで止まり、接続先のpowershellはsshの切断後も残った。
  同じ時間帯に交互に実行した修正後の起動部は200回中0回だった。
  同時実行のない150回と4件同時の150回では、どちらも止まらなかった。
  修正後は1回の実行の中央値も0.5〜1.9秒短くなった。

EOFは、本文が届いても届かないことがある。
2026年12月25日、`atk serve`の起動直後と同じように1本の接続で`ssh-unelevated`とほかのコマンドを同時に始めると、EOFまで読む起動部は15回中14回が60秒の上限に達し、終了125で失敗した。
FileStreamのまま、本文の末尾の改行で読み終える形に変えると、同じ条件の49回すべてが約6秒で成功した。
EOFが届かない理由は調べていない（接続先のsshdが同時に始めた別のコマンドへパイプの書き手側のハンドルを引き継いだため、という推測に留まる）。

### Microsoft Defenderの検出

起動部と予定タスクの起動の形を変える時は、Defenderの検出が増えないことを確かめる。
2026年11月19日のsthenoで次を観測した。

- 計測のために`Get-Process -Id $PID`と時刻の取得を足した試作の起動部は、`Trojan:PowerShell/Powdow.RRA!MTB`として遮断され、sshは`exec request failed on channel 0`で終わった。
  修正後の起動部は526回の実行で検出されなかった。
- `conhost.exe --headless powershell.exe ... -EncodedCommand <base64>`の予定タスクが、内容によって`Trojan:Win32/ConAtt.SE`として遮断された（Defender Operationalのイベント1116・1117）。
  タスクは結果を残さず`LastTaskResult=0x80070005`で終わった。
  同じスクリプトは`-File`の形では通ったため、`-EncodedCommand`へは戻さない。
- WMIからのプロセスの生成は、攻撃面の縮小のルール「Block process creations originating from PSExec and WMI commands」を有効にした環境では遮断される。
  sthenoではこのルールは未設定で、検証の前後で検出（イベント1116・1117、`Get-MpThreatDetection`）は増えなかった。

### 予定タスクのジョブからの切り離し

タスクスケジューラーは、ユーザーのセッションで動く予定タスクのプロセスを共通の1つのジョブへ入れる（2026年11月19日、sthenoで観測。PowerToysなど別のタスクのプロセスも同じジョブに属していた）。
そのジョブの制限のフラグは0で、`JOB_OBJECT_LIMIT_BREAKAWAY_OK`・`JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK`・`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`のどれも持たない。
Codexは`app-server daemon`を止める前に切り離した起動を試し（openai/codexの`codex-rs/app-server-daemon/src/backend/windows.rs`の`ensure_detached_launch`）。
それがアクセス拒否で失敗すると`this Windows launcher prevents background processes from outliving it`を返す。
そのため`update-dotfiles`の「Codex pluginのインストール」がdaemonを再起動できずに失敗した。
ユーザーが端末から起動したPowerShellと`explorer.exe`はどのジョブにも属していなかった。
WMIの`Win32_Process.Create`で切り離して起動し直したプロセスはどのジョブにも属さず、Medium Mandatory Levelで動き、切り離した起動も成功した。

採らなかった案は次のとおりである。

- 予定タスクの設定を変える案: 互換性の水準（`Compatibility`のV1、Vista、Win7、Win8）を変えても同じジョブに入った（同日、sthenoで観測）。
- `explorer.exe`に起動させる案（`ShellWindows`のCOMから`ShellExecute`）: 起動したプロセスのIDが得られず、待機と停止の判定を作り直す必要がある。
  遠隔操作の手口と同じ形のため、Defenderの検出も招きやすい（推論）。
- 親プロセスを指定して`explorer.exe`の子として起動する案（`PROC_THREAD_ATTRIBUTE_PARENT_PROCESS`）: 実行ごとにC#のコンパイルが要り、親の偽装は検出の対象になりやすい（推論）。
- sshのセッションから`explorer.exe`のtokenで`CreateProcessWithTokenW`を呼ぶ案: 予定タスクを使わない作りへの書き換えになり、他のプロセスのtokenの複製も検出の対象になりやすい（推論）。
- Codexのdaemonの再起動だけを避ける案: 切り離して起動する他の処理が同じ理由で失敗する。

### 後始末

上限に達した時は、タスクの停止に加えて、コマンド行に作業ディレクトリを含むプロセスとその子孫を終了させる。
タスクの停止だけではconhost.exeだけが終わり、スクリプトを実行するPowerShellとその子が残って作業ディレクトリを消せなかったためである（2026年11月19日、sthenoで観測）。
手元でsshを中断しても接続先の処理は続き、スクリプトの終了後に接続先が自身で後始末した（同日、sthenoで観測）。
別の実行がタスクの登録と削除を繰り返す間に名前の照会を繰り返した測定では、`Get-ScheduledTask`が456回中2回失敗し、COMの`GetTask`は352回中1回も失敗しなかった。
