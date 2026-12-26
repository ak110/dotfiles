if exists('b:did_ftplugin')
  finish
endif
let b:did_ftplugin = 1

setlocal cindent noexpandtab tabstop=4

" } を押したら自動インデント
"imap } }<Esc>=%
