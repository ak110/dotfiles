if exists('b:did_ftplugin')
  finish
endif
let b:did_ftplugin = 1

setlocal cindent expandtab tabstop=4
let b:undo_ftplugin = 'setlocal cindent< expandtab< tabstop< | silent! nunmap <buffer> ,l'

" } を押したら自動インデント
"imap } }<Esc>=%

" lint
nmap <buffer> ,l :call RubyLint()<CR>

" RubyLint
" @author halt feits <halt.feits at gmail.com>
function! RubyLint()
    let result = system( &ft . ' -c ' . bufname(""))
    echo result
endfunction
