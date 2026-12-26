"
"
"	sudo.vim:  A vim plugin by Rich Paul (vim@rich-paul.net)
"
"	This script eases use of vim with sudo by adding the ability to
"	edit one file with root privileges without running the whole
"	session that way.
"
"
"	Usage:  put it in the plugin directory, and
"			(command line): vim sudo:/etc/passwd
"			(within vim):   :e sudo:/etc/passwd
"
"		sudo will ask for your password if need be.
"	Requires:
"		sudo package installed
"		decent OS (sorry, no windows, unless cygwin has sudo now?)
"	Provides:
"		URL handler, sudo: scheme
"		2 autocommands
"
"	Commands:
"		SudoRead
"		SudoWrite
"	ToDo:
"		Allow one to sudo to users other than root.
"		Quote the file name better.
"


if exists("s:seen") && !exists("s:debug")
	finish
endif
let s:seen=1
"let s:debug=1
function! s:File(url) abort
	let file = a:url ==# '<afile>' ? expand(a:url) : a:url
	return substitute(file, '^sudo:', '', '')
endfunction
function! s:Run(command, errors) abort
	silent execute '!sudo '.a:command.' 2>'.shellescape(a:errors, 1)
	redraw!
	return v:shell_error
endfunction
function! s:Reason(errors) abort
	return filereadable(a:errors) ? ' '.join(readfile(a:errors), ' ') : ''
endfunction
function! SudoRead(url) abort
	let file = s:File(a:url)
	let content = tempname()
	let errors = tempname()
	let missing = 66
	silent %delete _
	let b:sudo_unread = file
	try
		let script = 'if [ -e "$1" ]; then exec cat -- "$1"; else exit '.missing.'; fi'
		let status = s:Run('sh -c '.shellescape(script, 1).' sh '.shellescape(file, 1).' >'.shellescape(content, 1), errors)
		if status && status != missing
			throw 'sudo.vim: 読み込みに失敗しました。:eで読み直すまで保存できません: '.file.s:Reason(errors)
		endif
		if !status && getfsize(content) > 0
			" Exモードの:readは空のバッファーの空行を消すため、目印の行を置いて、どのモードでも同じ1行を消す。
			call setline(1, 'sudo')
			execute 'silent keepalt 0read ++edit '.fnameescape(content)
			silent $delete _
			call cursor(1, 1)
		endif
		unlet b:sudo_unread
	finally
		call delete(content)
		call delete(errors)
		set nomodified
	endtry
	execute 'doautocmd <nomodeline>' status ? 'BufNewFile' : 'BufReadPost'
	filetype detect
	set nomodified
endfunction
function! SudoWrite(url) abort
	let file = s:File(a:url)
	if get(b:, 'sudo_unread', '') ==# file
		throw 'sudo.vim: 読み込みに失敗したファイルには保存できません。:eで読み直してください: '.file
	endif
	let content = tempname()
	let errors = tempname()
	try
		let v:errmsg = ''
		execute 'silent noautocmd keepalt write! '.fnameescape(content)
		if v:errmsg !=# '' || !filereadable(content)
			throw 'sudo.vim: 書き込む内容を用意できません。変更はバッファーに残しています: '.file.' '.v:errmsg
		endif
		if s:Run('tee -- '.shellescape(file, 1).' <'.shellescape(content, 1).' >/dev/null', errors)
			throw 'sudo.vim: 書き込みに失敗しました。変更はバッファーに残しています: '.file.s:Reason(errors)
		endif
	finally
		call delete(content)
		call delete(errors)
	endtry
	set nomodified
endfunction
command! -nargs=1 SudoRead call SudoRead(<f-args>)
command! -nargs=1 SudoWrite call SudoWrite(<f-args>)
augroup Sudo
	autocmd!
	au BufReadCmd	sudo:*,sudo:*/* SudoRead <afile>
	au FileReadCmd	sudo:*,sudo:*/* SudoRead <afile>
	au BufWriteCmd	sudo:*,sudo:*/* SudoWrite <afile>
	au FileWriteCmd	sudo:*,sudo:*/* SudoWrite <afile>
augroup END
