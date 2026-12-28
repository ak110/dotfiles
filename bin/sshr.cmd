@echo off
rem NOTE: 対応するLinux版 → bin/sshr
rem ssh自動再接続ラッパー。
rem - 引数はssh本体へ完全透過する
rem - exit 0で終了 → ループ脱出
rem - その他のexit code → 端末状態を初期化してからメッセージを表示し再実行
rem - -f → 接続後に端末へ戻り、libexec\sshr_background.pyが裏で再接続する
rem - Ctrl+Cはcmdの既定動作 (Terminate batch job? Y/N) に委ねる
rem - ssh.exeは出力コードページをUTF-8(65001)へ変更し復元しない(Win32-OpenSSH #2027)。
rem   起動時の値を保存し、ssh実行後に復元してから日本語メッセージを表示する
setlocal

rem 起動時(ssh実行前)の出力コードページ番号を保存する(chcp出力 "... : N" の数値部分)
for /f "tokens=2 delims=:" %%a in ('chcp') do set "origcp=%%a"
set "origcp=%origcp: =%"

rem -fらしい引数がある時だけ、値やリモートコマンドの中の文字かどうかを含めて判定させる
echo( %*| findstr /r /c:"-[^ ]*f" >nul
if errorlevel 1 goto loop
if not exist "%USERPROFILE%\.local\bin\uv.exe" (
    echo [sshr] uvが見つからないため、-f の再接続を使えません。update-dotfiles を実行してください。 1>&2
    goto loop
)
rem uvは、継承したUV_FROZEN・UV_LOCKEDでロックファイルのないスクリプトの起動を拒否する
setlocal
set "UV_FROZEN="
set "UV_LOCKED="
"%USERPROFILE%\.local\bin\uv.exe" run --quiet --no-project --script "%~dp0..\libexec\sshr_background.py" %*
endlocal & set "ec=%ERRORLEVEL%"
chcp %origcp% >nul
rem 200は-fの指定がなかったことを表す
if not "%ec%"=="200" exit /b %ec%

:loop
ssh %*
set ec=%ERRORLEVEL%
rem ssh.exeが変更したコードページを起動時の値へ復元する
chcp %origcp% >nul
if "%ec%"=="0" exit /b 0
powershell -NoProfile -Command "$e=[char]27; @('[?1000l','[?1002l','[?1003l','[?1004l','[?1006l','[?1015l','[?2004l','[?1049l','[0m','[?25h') | %% { [Console]::Error.Write($e+$_) }"
echo [sshr] 切断されました (exit=%ec%)。再接続します... (Ctrl+C で終了) 1>&2
goto loop
