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
"		GNU coreutils, flock and Python 3 with libc renameat2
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
function! s:Fetch(file, content, missing) abort
	let errors = tempname()
	let script = 'if [ -e "$1" ]; then exec cat -- "$1"; else exit '.a:missing.'; fi'
	try
		let status = s:Run('sh -c '.shellescape(script, 1).' sh '.shellescape(a:file, 1).' >'.shellescape(a:content, 1), errors)
		if status && status != a:missing
			throw 'sudo.vim: 読み込みに失敗しました: '.a:file.s:Reason(errors)
		endif
	finally
		call delete(errors)
	endtry
	return status
endfunction
function! s:Save(content) abort
	let v:errmsg = ''
	execute 'silent noautocmd keepalt write! '.fnameescape(a:content)
	return v:errmsg ==# '' && filereadable(a:content)
endfunction
function! s:Digest(content) abort
	let digest = trim(system('sha256sum <'.shellescape(a:content)))
	if v:shell_error || digest !~# '^\x\{64}  -$'
		throw 'sudo.vim: 内容を照合できません。sha256sumを確認してください'
	endif
	return digest
endfunction
function! s:Restorable(content) abort
	let saved = tempname()
	try
		let before = readfile(a:content, 'b')
		if !empty(before) && before[-1] !=# ''
			if &fileformat !=# 'unix' && before[-1] !~# '\r$'
				let before[-1] .= "\r"
			endif
			if &fileformat !=# 'mac'
				call add(before, '')
			endif
		endif
		return s:Save(saved) && readfile(saved, 'b') ==# before
	finally
		call delete(saved)
	endtry
endfunction
function! SudoRead(url) abort
	let file = s:File(a:url)
	let content = tempname()
	silent %delete _
	let b:sudo_unread = file
	try
		let missing = s:Fetch(file, content, 66)
		let b:sudo_file = file
		let b:sudo_digest = missing ? 'missing' : s:Digest(content)
		if getfsize(content) > 0
			" Exモードの:readは空のバッファーの空行を消すため、目印の行を置いて、どのモードでも同じ1行を消す。
			call setline(1, 'sudo')
			execute 'silent keepalt 0read ++edit '.fnameescape(content)
			call deletebufline('%', line('$'))
			call cursor(1, 1)
		endif
		unlet b:sudo_unread
		" 元の名前で呼ぶと、gzipなどのプラグインが中身を展開し、保存の時に圧縮し直さない。
		execute 'doautocmd <nomodeline>' (missing ? 'BufNewFile' : 'BufReadPost') fnameescape(content)
		if !missing && !s:Restorable(content)
			setlocal readonly
			echomsg 'sudo.vim: 元の内容に戻せない文字があるため、読み取り専用で開きました: '.file
		endif
	finally
		call delete(content)
		set nomodified
	endtry
	filetype detect
	set nomodified
endfunction
function! s:Insert(url) abort
	let line = line("'[")
	let file = s:File(a:url)
	let content = tempname()
	try
		if s:Fetch(file, content, 66)
			throw 'sudo.vim: ファイルがありません: '.file
		endif
		execute 'silent keepalt '.line.'read '.fnameescape(content)
	finally
		call delete(content)
	endtry
endfunction
" 置換でファイルの実体が変わるため、sudo.vim同士は親ディレクトリをロックする。
let s:commit =<< trim END
	set -e;
	target=$(readlink -fn -- "$1" && printf .);
	target=${target%.};
	dir=${target%/*}/;
	stage=$(mktemp -d -- "$dir.sudo-vim.XXXXXXXX");
	tmp=$stage/content;
	trap 'rm -f -- "$tmp"; rmdir -- "$stage"' EXIT;
	tee -- "$tmp" >/dev/null;
	written=$(sha256sum <"$tmp");
	[ "$written" = "$3" ] || exit 1;
	exec 9<"$dir";
	flock -x 9;
	[ "$(readlink -fn -- "$1" && printf .)" = "$target." ] || exit 73;
	if [ -e "$target" ]; then
		[ "$2" != missing ] || exit 73;
		[ -f "$target" ] && [ "$(stat -c %h -- "$target")" = 1 ] || exit 74;
		cp --attributes-only --preserve=mode,ownership,xattr -- "$target" "$tmp";
		current=$(sha256sum <"$target");
		[ "$2" = other ] || [ "$current" = "$2" ] || exit 73;
		exchange() {
			python3 -IS -c 'import ctypes, os, sys;
			rename = ctypes.CDLL(None, use_errno=True).renameat2;
			rc = rename(-100, os.fsencode(sys.argv[1]), -100, os.fsencode(sys.argv[2]), 2);
			rc and sys.exit(os.strerror(ctypes.get_errno()))' "$tmp" "$target";
		};
		trap 'echo "退避先: $tmp" >&2' EXIT;
		if ! exchange; then
			if [ "$(sha256sum <"$tmp")" = "$written" ]; then trap - EXIT; rm -f -- "$tmp"; rmdir -- "$stage"; fi;
			exit 1;
		fi;
		if [ "$2" != other ] && { [ ! -f "$tmp" ] || [ -L "$tmp" ] || [ "$(sha256sum <"$tmp")" != "$2" ]; }; then
			[ "$(sha256sum <"$target")" = "$written" ] || exit 1;
			exchange;
			[ "$(sha256sum <"$tmp")" = "$written" ] || exit 1;
			trap - EXIT;
			rm -f -- "$tmp"; rmdir -- "$stage"; exit 73;
		fi;
		trap - EXIT;
		rm -f -- "$tmp"; rmdir -- "$stage";
	else
		[ "$2" = missing ] || [ "$2" = other ] || exit 73;
		ln -T -- "$tmp" "$target";
	fi
END
function! SudoWrite(url) abort
	let file = s:File(a:url)
	if get(b:, 'sudo_unread', '') ==# file
		throw 'sudo.vim: 読み込みに失敗したファイルには保存できません。:eで読み直してください: '.file
	endif
	let content = tempname()
	let errors = tempname()
	try
		if !s:Save(content)
			throw 'sudo.vim: 書き込む内容を用意できません。変更はバッファーに残しています: '.file.' '.v:errmsg
		endif
		let digest = s:Digest(content)
		let same = get(b:, 'sudo_file', '') ==# file
		let expected = same ? b:sudo_digest : 'other'
		let command = 'sh -c '.shellescape(join(s:commit), 1).' sh '.shellescape(file, 1)
			\ .' '.shellescape(expected, 1).' '.shellescape(digest, 1).' <'.shellescape(content, 1)
		let status = s:Run(command, errors)
		if status == 73
			throw 'sudo.vim: 保存先が変わったため保存を中止しました。:w 別名で編集内容を退避してください: '.file
		elseif status == 74
			throw 'sudo.vim: 通常ファイル以外やハードリンクは置換できません。:w 別名で保存してください: '.file
		elseif status
			throw 'sudo.vim: 書き込みに失敗しました。変更はバッファーに残しています: '.file.s:Reason(errors)
		endif
		if same
			let b:sudo_digest = digest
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
	au FileReadCmd	sudo:*,sudo:*/* call s:Insert('<afile>')
	au BufWriteCmd	sudo:*,sudo:*/* SudoWrite <afile>
	au FileWriteCmd	sudo:*,sudo:*/* SudoWrite <afile>
augroup END
